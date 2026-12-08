"""Factory PostgreSQL clients must not send the database password to an unverified peer.

These tests fail while action handlers, workers, seed commands, and the schema
deploy script still open PostgreSQL with libpq's default sslmode (prefer) or
with the deploy script's explicit prefer default. prefer encrypts only when the
peer cooperates, skips server-certificate checks, and falls back to plaintext.

A fixed client refuses a plaintext fallback, a certificate that PGSSLROOTCERT
does not anchor, and a certificate whose name does not match the host, and it
does so before the password message is written. A certificate signed by
PGSSLROOTCERT and issued to the connected host still completes the handshake.
"""

from __future__ import annotations

import hmac
import os
import socket
import ssl
import struct
import subprocess
import threading
from pathlib import Path
from typing import Callable

import pytest

from goliath_factory.actions.handlers import handle_work_order_release
from goliath_factory.db import connect
from goliath_factory.offline.permissions import user_has_permission
from goliath_factory.seed.nav_tree import _connect as connect_nav_tree
from goliath_factory.seed.semantic_catalog import _connect as connect_semantic_catalog
from goliath_factory.workers.cmm_import import handle_cmm_import_file
from goliath_factory.workers.machine_ingest import handle_machine_ingest_observation
from goliath_factory.workers.pm_due_scan import handle_pm_due_scan
from goliath_factory.workers.spc_summarize import handle_spc_summarize

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_SCRIPT = REPO_ROOT / "scripts" / "apply_domain_schema.sh"

# libpq protocol codes from PostgreSQL src/include/libpq/pqcomm.h
# PG_PROTOCOL(m, n) == (m << 16) | n
_SSL_REQUEST = (1234 << 16) | 5679
_GSS_REQUEST = (1234 << 16) | 5680
_AUTH_CLEARTEXT = 3

_CLEARED_ENV = (
    "PGSSLMODE",
    "PGSSLROOTCERT",
    "PGSSLCERT",
    "PGSSLKEY",
    "PGSSLCERTMODE",
    "PGSSLCRL",
    "PGSSLCRLDIR",
    "PGSSLNEGOTIATION",
    "PGSSLSNI",
    "PGSSLCOMPRESSION",
    "PGSSLMINPROTOCOLVERSION",
    "PGSSLMAXPROTOCOLVERSION",
    "PGGSSENCMODE",
    "PGCHANNELBINDING",
    "PGREQUIREAUTH",
    "PGSERVICE",
    "PGSERVICEFILE",
    "PGPASSFILE",
    "PGOPTIONS",
)


def _pg_protocol(major: int, minor: int) -> int:
    return (major << 16) | minor


assert _SSL_REQUEST == _pg_protocol(1234, 5679)


def _recv_exact(sock: socket.socket, count: int) -> bytes | None:
    chunks = []
    remaining = count
    while remaining:
        try:
            piece = sock.recv(remaining)
        except socket.timeout:
            return None
        except ssl.SSLError:
            return None
        if not piece:
            return None
        chunks.append(piece)
        remaining -= len(piece)
    return b"".join(chunks)


def _read_untagged(sock: socket.socket) -> bytes | None:
    header = _recv_exact(sock, 4)
    if header is None:
        return None
    length = struct.unpack("!I", header)[0]
    if length < 4 or length > 1_000_000:
        return None
    body = _recv_exact(sock, length - 4)
    if body is None:
        return None
    return header + body


def _read_tagged(sock: socket.socket) -> tuple[bytes, bytes] | None:
    tag = _recv_exact(sock, 1)
    if tag is None:
        return None
    header = _recv_exact(sock, 4)
    if header is None:
        return None
    length = struct.unpack("!I", header)[0]
    if length < 4 or length > 1_000_000:
        return None
    body = _recv_exact(sock, length - 4)
    if body is None:
        return None
    return tag, body


def _auth_cleartext_packet() -> bytes:
    return b"R" + struct.pack("!II", 8, _AUTH_CLEARTEXT)


def _auth_ok_packet() -> bytes:
    return b"R" + struct.pack("!II", 8, 0)


def _ready_packet() -> bytes:
    return b"Z" + struct.pack("!I", 5) + b"I"


def _error_response() -> bytes:
    body = b"SFATAL\x00C28P01\x00Mauthentication rejected\x00\x00"
    return b"E" + struct.pack("!I", 4 + len(body)) + body


class _Impostor:
    """Peer that can refuse TLS or present a certificate the client did not pin.

    Records whether the client wrote a password message on plaintext or on TLS.
    The password value is compared in process and never stored.
    """

    def __init__(
        self,
        mode: str,
        certfile: Path | None,
        keyfile: Path | None,
        token: bytes,
        *,
        complete: bool = False,
    ):
        if mode not in ("plaintext", "tls"):
            raise ValueError(mode)
        self.mode = mode
        self.token = token
        self.complete = complete
        self.events: list[str] = []
        self.plaintext_disclosure = False
        self.tls_disclosure = False
        self._ctx: ssl.SSLContext | None = None
        if mode == "tls":
            assert certfile is not None and keyfile is not None
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(certfile=str(certfile), keyfile=str(keyfile))
            self._ctx = ctx
        self._listen = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listen.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listen.bind(("127.0.0.1", 0))
        self._listen.listen(8)
        self._listen.settimeout(0.2)
        self.port = self._listen.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="pg-impostor", daemon=True)

    def __enter__(self) -> _Impostor:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=3)
        self._listen.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._listen.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(3)
            try:
                self._handle(conn)
            except Exception as exc:
                self.events.append(f"server-error:{type(exc).__name__}")
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _mark_password(self, body: bytes, *, encrypted: bool) -> None:
        secret = body.split(b"\x00", 1)[0]
        if len(secret) == len(self.token) and hmac.compare_digest(secret, self.token):
            if encrypted:
                self.tls_disclosure = True
                self.events.append("password-on-tls")
            else:
                self.plaintext_disclosure = True
                self.events.append("password-on-plaintext")
        else:
            self.events.append("nonmatching-password-message")

    def _challenge(self, sock: socket.socket, *, encrypted: bool) -> None:
        packet = _read_untagged(sock)
        if packet is None:
            self.events.append("startup-missing")
            return
        self.events.append("startup")
        try:
            sock.sendall(_auth_cleartext_packet())
        except OSError:
            self.events.append("auth-send-failed")
            return
        tagged = _read_tagged(sock)
        if tagged is None:
            self.events.append("no-client-auth")
            return
        tag, body = tagged
        if tag == b"p":
            self._mark_password(body, encrypted=encrypted)
        else:
            self.events.append(f"client-tag-{tag!r}")
        self._finish(sock)

    def _handle(self, sock: socket.socket) -> None:
        while True:
            packet = _read_untagged(sock)
            if packet is None:
                self.events.append("closed")
                return
            length = struct.unpack("!I", packet[:4])[0]
            if length == 8 and len(packet) == 8:
                code = struct.unpack("!I", packet[4:])[0]
                if code == _GSS_REQUEST:
                    self.events.append("gss-request")
                    sock.sendall(b"N")
                    continue
                if code == _SSL_REQUEST:
                    self.events.append("ssl-request")
                    if self.mode != "tls" or self._ctx is None:
                        sock.sendall(b"N")
                        self.events.append("ssl-refused")
                        continue
                    sock.sendall(b"S")
                    try:
                        tls = self._ctx.wrap_socket(sock, server_side=True)
                    except ssl.SSLError:
                        self.events.append("tls-rejected-by-client")
                        return
                    tls.settimeout(3)
                    self.events.append("tls-up")
                    try:
                        self._challenge(tls, encrypted=True)
                    finally:
                        try:
                            tls.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                    return
            # Startup packet (no TLS), including a prefer-mode fallback connection.
            self.events.append("plaintext-startup")
            try:
                sock.sendall(_auth_cleartext_packet())
            except OSError:
                self.events.append("auth-send-failed")
                return
            tagged = _read_tagged(sock)
            if tagged is None:
                self.events.append("no-client-auth")
                return
            tag, body = tagged
            if tag == b"p":
                self._mark_password(body, encrypted=False)
            else:
                self.events.append(f"client-tag-{tag!r}")
            self._finish(sock)
            return

    def _finish(self, sock: socket.socket) -> None:
        try:
            if not self.complete:
                sock.sendall(_error_response())
                return
            sock.sendall(_auth_ok_packet() + _ready_packet())
            while True:
                tagged = _read_tagged(sock)
                if tagged is None:
                    return
                tag, _body = tagged
                if tag == b"Q":
                    sock.sendall(_error_response() + _ready_packet())
                    continue
                if tag == b"X":
                    return
                self.events.append(f"post-auth-{tag!r}")
        except OSError:
            self.events.append("finish-failed")


def _openssl(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["openssl", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture(scope="module")
def certs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    directory = tmp_path_factory.mktemp("pg-certs")
    _openssl(
        [
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            "ca.key",
            "-out",
            "ca.crt",
            "-days",
            "2",
            "-subj",
            "/CN=GoliathFactoryTestCA",
        ],
        directory,
    )
    _openssl(
        [
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            "good.key",
            "-out",
            "good.csr",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        directory,
    )
    _openssl(
        [
            "x509",
            "-req",
            "-in",
            "good.csr",
            "-CA",
            "ca.crt",
            "-CAkey",
            "ca.key",
            "-CAcreateserial",
            "-out",
            "good.crt",
            "-days",
            "2",
            "-copy_extensions",
            "copy",
        ],
        directory,
    )
    _openssl(
        [
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            "wrong.key",
            "-out",
            "wrong.csr",
            "-subj",
            "/CN=attacker.invalid",
            "-addext",
            "subjectAltName=DNS:attacker.invalid",
        ],
        directory,
    )
    _openssl(
        [
            "x509",
            "-req",
            "-in",
            "wrong.csr",
            "-CA",
            "ca.crt",
            "-CAkey",
            "ca.key",
            "-CAcreateserial",
            "-out",
            "wrong.crt",
            "-days",
            "2",
            "-copy_extensions",
            "copy",
        ],
        directory,
    )
    _openssl(
        [
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            "evil.key",
            "-out",
            "evil.crt",
            "-days",
            "2",
            "-subj",
            "/CN=untrusted",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        directory,
    )
    return {
        "ca": directory / "ca.crt",
        "good_crt": directory / "good.crt",
        "good_key": directory / "good.key",
        "wrong_crt": directory / "wrong.crt",
        "wrong_key": directory / "wrong.key",
        "evil_crt": directory / "evil.crt",
        "evil_key": directory / "evil.key",
    }


def _client_env(monkeypatch: pytest.MonkeyPatch, port: int, ca: Path, token: str) -> None:
    for name in _CLEARED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PGHOST", "127.0.0.1")
    monkeypatch.setenv("PGPORT", str(port))
    monkeypatch.setenv("PGDATABASE", "goliath_factory")
    monkeypatch.setenv("PGUSER", "factory")
    monkeypatch.setenv("PGPASSWORD", token)
    monkeypatch.setenv("PGSSLROOTCERT", str(ca))
    monkeypatch.setenv("PGCONNECT_TIMEOUT", "5")


def _assert_withheld(server: _Impostor) -> None:
    assert server.plaintext_disclosure is False, server.events
    assert server.tls_disclosure is False, server.events


def _run_client(fn: Callable[[], object]) -> None:
    try:
        fn()
    except Exception:
        return


def _open_db() -> None:
    with connect():
        return


def _open_semantic() -> None:
    conn = connect_semantic_catalog()
    conn.close()


def _open_nav() -> None:
    conn = connect_nav_tree()
    conn.close()


def _release_work_order() -> None:
    handle_work_order_release({"work_order_id": 1}, context={"user_id": 1})


def _check_permission() -> None:
    user_has_permission(1, "mfg.quality.inspect")


def _scan_pm() -> None:
    handle_pm_due_scan({"site_id": 1})


def _summarize_spc() -> None:
    handle_spc_summarize({"characteristic_id": 1})


def _import_cmm() -> None:
    handle_cmm_import_file({"batch_id": 1, "site_id": 1})


def _ingest_machine() -> None:
    handle_machine_ingest_observation(
        {"site_id": 1, "asset_id": 1, "source_protocol": "opcua", "opcua_payload": {}},
        context={"user_id": 1},
    )


_PYTHON_CLIENTS = (
    "db.connect",
    "seed.semantic_catalog",
    "seed.nav_tree",
    "handle_work_order_release",
    "user_has_permission",
    "handle_pm_due_scan",
    "handle_spc_summarize",
    "handle_cmm_import_file",
    "handle_machine_ingest_observation",
)

_CLIENTS: dict[str, Callable[[], object]] = {
    "db.connect": _open_db,
    "seed.semantic_catalog": _open_semantic,
    "seed.nav_tree": _open_nav,
    "handle_work_order_release": _release_work_order,
    "user_has_permission": _check_permission,
    "handle_pm_due_scan": _scan_pm,
    "handle_spc_summarize": _summarize_spc,
    "handle_cmm_import_file": _import_cmm,
    "handle_machine_ingest_observation": _ingest_machine,
}


def _exercise(
    monkeypatch: pytest.MonkeyPatch,
    certs: dict[str, Path],
    mode: str,
    cert_key: str,
    client: Callable[[], object],
    *,
    sslmode: str | None,
    trust_anchor: bool = True,
    complete: bool = False,
) -> _Impostor:
    token = os.urandom(16).hex()
    material = {
        "good": (certs["good_crt"], certs["good_key"]),
        "wrong": (certs["wrong_crt"], certs["wrong_key"]),
        "evil": (certs["evil_crt"], certs["evil_key"]),
    }[cert_key]
    server = _Impostor(mode, material[0], material[1], token.encode(), complete=complete)
    with server:
        _client_env(monkeypatch, server.port, certs["ca"], token)
        if not trust_anchor:
            monkeypatch.delenv("PGSSLROOTCERT", raising=False)
        if sslmode is None:
            monkeypatch.delenv("PGSSLMODE", raising=False)
        else:
            monkeypatch.setenv("PGSSLMODE", sslmode)
        _run_client(client)
    return server


@pytest.mark.parametrize("name", _PYTHON_CLIENTS)
def test_plaintext_peer_does_not_receive_password(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    certs: dict[str, Path],
) -> None:
    server = _exercise(
        monkeypatch,
        certs,
        "plaintext",
        "evil",
        _CLIENTS[name],
        sslmode=None,
    )
    _assert_withheld(server)


@pytest.mark.parametrize("name", ("db.connect", "seed.semantic_catalog", "seed.nav_tree"))
def test_untrusted_certificate_does_not_receive_password(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    certs: dict[str, Path],
) -> None:
    server = _exercise(
        monkeypatch,
        certs,
        "tls",
        "evil",
        _CLIENTS[name],
        sslmode=None,
    )
    _assert_withheld(server)


@pytest.mark.parametrize("name", ("db.connect", "seed.semantic_catalog", "seed.nav_tree"))
def test_mismatched_certificate_name_does_not_receive_password(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    certs: dict[str, Path],
) -> None:
    server = _exercise(
        monkeypatch,
        certs,
        "tls",
        "wrong",
        _CLIENTS[name],
        sslmode=None,
    )
    _assert_withheld(server)


def test_prefer_environment_does_not_receive_password(
    monkeypatch: pytest.MonkeyPatch,
    certs: dict[str, Path],
) -> None:
    """PGSSLMODE=prefer is the libpq default and the schema script's default."""
    server = _exercise(
        monkeypatch,
        certs,
        "plaintext",
        "evil",
        _open_db,
        sslmode="prefer",
    )
    _assert_withheld(server)


@pytest.mark.parametrize("name", ("db.connect", "seed.semantic_catalog", "seed.nav_tree"))
def test_untrusted_certificate_without_trust_anchor_does_not_receive_password(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    certs: dict[str, Path],
) -> None:
    """Shipped default: sslrootcert is unset, so prefer does not check the peer."""
    server = _exercise(
        monkeypatch,
        certs,
        "tls",
        "evil",
        _CLIENTS[name],
        sslmode=None,
        trust_anchor=False,
    )
    _assert_withheld(server)


def test_verified_certificate_still_receives_password(
    monkeypatch: pytest.MonkeyPatch,
    certs: dict[str, Path],
) -> None:
    server = _exercise(
        monkeypatch,
        certs,
        "tls",
        "good",
        _open_db,
        sslmode=None,
        complete=True,
    )
    assert server.tls_disclosure is True, server.events
    assert server.plaintext_disclosure is False, server.events


def _run_schema_script(env: dict[str, str]) -> None:
    subprocess.run(
        [str(SCHEMA_SCRIPT)],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        timeout=20,
    )


def _script_env(
    port: int,
    ca: Path | None,
    token: str,
    inherited: dict[str, str],
) -> dict[str, str]:
    env = inherited.copy()
    for name in _CLEARED_ENV:
        env.pop(name, None)
    env.update(
        {
            "PGHOST": "127.0.0.1",
            "PGPORT": str(port),
            "PGDATABASE": "goliath_factory",
            "PGUSER": "factory",
            "PGPASSWORD": token,
            "PGCONNECT_TIMEOUT": "5",
            "PATH": os.environ.get("PATH", ""),
        }
    )
    if ca is not None:
        env["PGSSLROOTCERT"] = str(ca)
    return env


def test_schema_script_plaintext_peer_does_not_receive_password(
    certs: dict[str, Path],
) -> None:
    token = os.urandom(16).hex()
    server = _Impostor("plaintext", None, None, token.encode())
    with server:
        _run_schema_script(_script_env(server.port, certs["ca"], token, os.environ))
    _assert_withheld(server)


def test_schema_script_untrusted_certificate_does_not_receive_password(
    certs: dict[str, Path],
) -> None:
    token = os.urandom(16).hex()
    server = _Impostor("tls", certs["evil_crt"], certs["evil_key"], token.encode())
    with server:
        _run_schema_script(_script_env(server.port, certs["ca"], token, os.environ))
    _assert_withheld(server)


def test_schema_script_mismatched_name_does_not_receive_password(
    certs: dict[str, Path],
) -> None:
    token = os.urandom(16).hex()
    server = _Impostor("tls", certs["wrong_crt"], certs["wrong_key"], token.encode())
    with server:
        _run_schema_script(_script_env(server.port, certs["ca"], token, os.environ))
    _assert_withheld(server)


def test_schema_script_untrusted_certificate_without_trust_anchor_does_not_receive_password(
    certs: dict[str, Path],
) -> None:
    token = os.urandom(16).hex()
    server = _Impostor("tls", certs["evil_crt"], certs["evil_key"], token.encode())
    with server:
        _run_schema_script(_script_env(server.port, None, token, os.environ))
    _assert_withheld(server)


def test_schema_script_verified_certificate_still_receives_password(
    certs: dict[str, Path],
) -> None:
    token = os.urandom(16).hex()
    server = _Impostor(
        "tls",
        certs["good_crt"],
        certs["good_key"],
        token.encode(),
        complete=True,
    )
    with server:
        _run_schema_script(_script_env(server.port, certs["ca"], token, os.environ))
    assert server.tls_disclosure is True, server.events
    assert server.plaintext_disclosure is False, server.events
