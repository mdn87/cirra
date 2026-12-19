"""TLS endpoint for two Cirra reporters and a fixed, local Kuma receiver."""

import argparse
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from pathlib import Path

PORT = 18443
LIMIT = 4096
TIMEOUT = 2
CONNECTIONS = 8
PUSH = re.compile(rb"/api/push/([A-Za-z0-9_-]{32})\?status=(?:up|down)&msg=Cirra\+health")


def credentials(directory):
    with (directory / "allowed").open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    lines = raw.splitlines()
    if len(raw) > LIMIT or not lines or any(not re.fullmatch(b"[a-fA-F0-9]{64}", x) for x in lines):
        raise ValueError
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(directory / "server.crt", directory / "server.key", password=b"")
    return context, {line.lower() for line in lines}


def target(client):
    """Accept one bodyless request within a total header deadline."""
    deadline = time.monotonic() + TIMEOUT
    data = bytearray()
    while b"\r\n\r\n" not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or len(data) >= LIMIT:
            return None
        client.settimeout(remaining)
        chunk = client.recv(LIMIT - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    header, _, body = bytes(data).partition(b"\r\n\r\n")
    line, *fields = header.split(b"\r\n")
    request = re.fullmatch(rb"GET (\S+) HTTP/1\.[01]", line)
    if body or not request:
        return None
    for field in fields:
        if not re.fullmatch(rb"[A-Za-z0-9-]+:[ -~]*", field):
            return None
        name, _, value = field.lower().partition(b":")
        if name in (b"transfer-encoding", b"expect") or (
            name == b"content-length" and value.strip() != b"0"
        ):
            return None
    return request[1]


def expire(transport):
    try:
        transport.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def forward(path):
    upstream = http.client.HTTPConnection("127.0.0.1", 3001, timeout=TIMEOUT)
    try:
        upstream.connect()
        # A peer sending a trickle of bytes must not occupy a slot indefinitely.
        timer = threading.Timer(TIMEOUT, expire, args=(upstream.sock,))
        timer.daemon = True
        timer.start()
        try:
            upstream.request("GET", path.decode("ascii"), headers={"Connection": "close"})
            with upstream.getresponse() as response:
                body = response.read(LIMIT + 1)
                return (
                    response.status == 200
                    and len(body) <= LIMIT
                    and json.loads(body).get("ok") is True
                )
        finally:
            timer.cancel()
    finally:
        upstream.close()


def status(path, allowed):
    if path == b"/healthz":
        return b"200 OK"
    match = PUSH.fullmatch(path or b"")
    if not match or hashlib.sha256(match[1]).hexdigest().encode() not in allowed:
        return b"404 Not Found"
    try:
        if forward(path):
            return b"200 OK"
    except (OSError, http.client.HTTPException, ValueError, AttributeError, RecursionError):
        pass
    return b"502 Bad Gateway"


def serve(client, context, allowed, slots):
    try:
        with client, context.wrap_socket(client, server_side=True) as tls:
            code = status(target(tls), allowed)
            body = b'{"ok":true}' if code == b"200 OK" else b'{"ok":false}'
            tls.settimeout(TIMEOUT)
            tls.sendall(
                b"HTTP/1.1 " + code + b"\r\nConnection: close\r\nContent-Type: application/json\r\n"
                b"Cache-Control: no-store\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
    except Exception:
        # The request contains a bearer credential. Never log handler exceptions.
        pass
    finally:
        slots.release()


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError


def main():
    parser = Arguments(allow_abbrev=False)
    parser.add_argument("--bind", required=True, type=ipaddress.ip_address)
    parser.add_argument("--allow", required=True, type=ipaddress.ip_address, action="append")
    args = parser.parse_args()
    if args.bind.is_unspecified or len(args.allow) != 2 or len(set(args.allow)) != 2:
        raise ValueError
    if any(ip.version != args.bind.version or ip.is_unspecified for ip in args.allow):
        raise ValueError
    context, allowed = credentials(Path(os.environ["CREDENTIALS_DIRECTORY"]))
    slots = threading.BoundedSemaphore(CONNECTIONS)
    family = socket.AF_INET if args.bind.version == 4 else socket.AF_INET6
    with socket.create_server((str(args.bind), PORT), family=family, backlog=CONNECTIONS) as server:
        while True:
            client, peer = server.accept()
            if ipaddress.ip_address(peer[0]) not in args.allow or not slots.acquire(False):
                client.close()
                continue
            client.settimeout(TIMEOUT)
            threading.Thread(
                target=serve, args=(client, context, allowed, slots), daemon=True
            ).start()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit(1) from None
