"""Synthetic relay tests. No key material or live monitor requests."""

import hashlib
import importlib.util
import ssl
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location("kuma_relay", ROOT / "scripts/kuma-relay.py")
relay = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(relay)
TOKEN = b"abc_def-" * 4
DIGEST = hashlib.sha256(TOKEN).hexdigest().encode()
PUSH = b"/api/push/" + TOKEN + b"?status=up&msg=Cirra+health"


def exchange(raw):
    client = MagicMock()
    client.recv.side_effect = [raw, b""]
    context = Mock()
    context.wrap_socket.return_value = client
    client.__enter__.return_value = client
    slots = threading.BoundedSemaphore(1)
    assert slots.acquire(False)
    relay.serve(client, context, {DIGEST}, slots)
    assert slots.acquire(False)
    context.wrap_socket.assert_called_once_with(client, server_side=True)
    return client.sendall.call_args.args[0]


def get(path):
    return exchange(b"GET " + path + b" HTTP/1.1\r\nHost: relay\r\nConnection: close\r\n\r\n")


@pytest.fixture
def upstream(monkeypatch):
    factory = MagicMock()
    monkeypatch.setattr(relay.http.client, "HTTPConnection", factory)
    response = MagicMock()
    factory.return_value.getresponse.return_value.__enter__.return_value = response
    response.status = 200
    response.read.return_value = b'{"ok":true, "note":"private"}'
    return factory, response


@pytest.mark.parametrize("path", [PUSH, PUSH.replace(b"=up", b"=down")], ids=["up", "down"])
def test_exact_request_to_loopback_only(path, upstream, capsys):
    factory, response = upstream
    result = get(path)
    assert result.startswith(b"HTTP/1.1 200 ") and result.endswith(b'{"ok":true}')
    assert TOKEN not in result and b"private" not in result
    factory.assert_called_once_with("127.0.0.1", 3001, timeout=relay.TIMEOUT)
    factory.return_value.request.assert_called_once_with(
        "GET", path.decode(), headers={"Connection": "close"}
    )
    response.read.assert_called_once_with(4097)
    assert capsys.readouterr() == ("", "")


def test_health_and_rejected_requests_never_reach_kuma(upstream):
    assert get(b"/healthz").endswith(b'{"ok":true}')
    for path in (
        b"/healthz?debug=1",
        PUSH.replace(TOKEN, b"x" * 32),
        PUSH.replace(TOKEN, TOKEN[:-1]),
        PUSH.replace(b"Cirra+", b"cirra+"),
        PUSH.replace(b"up", b"unknown"),
        PUSH + b"&extra=1",
        b"//other" + PUSH,
    ):
        assert get(path).startswith(b"HTTP/1.1 404 ")
    for raw in (
        b"POST " + PUSH + b" HTTP/1.1\r\n\r\n",
        b"GET " + PUSH + b" HTTP/1.1\r\nContent-Length: 5\r\n\r\n",
        b"GET " + PUSH + b" HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"GET " + PUSH + b" HTTP/1.1\r\n\r\nbody",
        b"GET " + PUSH + b" HTTP/1.1\r\nX: " + b"a" * 4096,
    ):
        assert exchange(raw).startswith(b"HTTP/1.1 404 ")
    upstream[0].assert_not_called()


@pytest.mark.parametrize(
    "code,body",
    [(302, b'{"ok":true}'), (200, b"private"), (200, b'{"ok":1}'), (200, b" " * 4097)],
)
def test_no_redirect_or_raw_error(code, body, upstream, capsys):
    factory, response = upstream
    response.status = code
    response.read.return_value = body
    result = get(PUSH)
    assert result.startswith(b"HTTP/1.1 502 ") and result.endswith(b'{"ok":false}')
    assert b"private" not in result and TOKEN not in result
    factory.return_value.request.assert_called_once()
    factory.return_value.connect.side_effect = TimeoutError(PUSH)
    assert get(PUSH) == result
    assert capsys.readouterr() == ("", "")


def test_tls_and_strict_hash_credentials(tmp_path, monkeypatch):
    factory = Mock()
    monkeypatch.setattr(relay.ssl, "SSLContext", factory)
    allowed = tmp_path / "allowed"
    for invalid in (b"", TOKEN, b"x" * 64, DIGEST + b"\n\n", (DIGEST + b"\n") * 100):
        allowed.write_bytes(invalid)
        with pytest.raises(ValueError):
            relay.credentials(tmp_path)
    allowed.write_bytes(DIGEST.upper() + b"\n" + b"a" * 64 + b"\n")
    context, hashes = relay.credentials(tmp_path)
    factory.assert_called_once_with(ssl.PROTOCOL_TLS_SERVER)
    assert hashes == {DIGEST, b"a" * 64}
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    context.load_cert_chain.assert_called_once_with(
        tmp_path / "server.crt", tmp_path / "server.key", password=b""
    )


def test_source_filter_and_limit_precede_handshake(monkeypatch, tmp_path):
    bind, linux, mac = "192.0.2.1", "192.0.2.2", "192.0.2.3"
    argv = ["relay", "--bind", bind, "--allow", linux, "--allow", mac]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(relay, "credentials", lambda _: (Mock(), {DIGEST}))
    factory, thread = MagicMock(), Mock()
    monkeypatch.setattr(relay.socket, "create_server", factory)
    monkeypatch.setattr(relay.threading, "Thread", thread)
    unknown, overflow = Mock(), Mock()
    factory.return_value.__enter__.return_value.accept.side_effect = [
        (unknown, ("127.0.0.1", 1)),
        *((Mock(), (ip, 2)) for ip in [linux, mac] * (relay.CONNECTIONS // 2)),
        (overflow, (mac, 3)),
    ]
    with pytest.raises(StopIteration):
        relay.main()
    assert factory.call_args.args == ((bind, 18443),)
    unknown.close.assert_called_once()
    overflow.close.assert_called_once()
    assert thread.call_count == relay.CONNECTIONS
    argv[-1] = linux
    with pytest.raises(ValueError):
        relay.main()


def test_private_unit_contract():
    unit = (ROOT / "examples/systemd/ha/cirra-kuma-relay.service").read_text()
    assert "DynamicUser=yes" in unit and "NoNewPrivileges=yes" in unit
    assert "IPAddressDeny=any" in unit and "IPAddressAllow=127.0.0.1 __LINUX__ __MAC__" in unit
    assert "--bind __BIND__ --allow __LINUX__ --allow __MAC__" in unit
    for name in ("allowed", "server.key", "server.crt"):
        assert f"LoadCredential={name}:/etc/cirra-monitoring/relay/{name}" in unit
