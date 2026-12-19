"""Admission checks must not hold up the worker draining a full queue."""

import json
import threading
from http.client import HTTPConnection
from types import SimpleNamespace

from cirra import coordination
from cirra.job_queue import Queue
from cirra.service_config import ServiceConfig
from cirra.shared_inbox import CONFIG, COUNT, SharedInbox
from cirra.webhook import WebhookServer


def probe(server, path):
    client = HTTPConnection(*server.server_address, timeout=3)
    try:
        client.request("GET", path)
        response = client.getresponse()
        return response.status, json.loads(response.read())
    finally:
        client.close()


def test_coordinated_readiness_checks_capacity_without_holding_up_draining(tmp_path, monkeypatch):
    policy = SimpleNamespace(
        routing_key_env="KEY", preferred_node="primary", standby_node="secondary", node="primary"
    )
    config = ServiceConfig({}, 1, 1, 2, 2, coordination=policy)
    state = {}
    inbox = SharedInbox(config, state, Queue(tmp_path, 2), lambda _: "a" * 32)
    state[CONFIG] = inbox.policy
    monkeypatch.setattr(coordination, "connect", lambda *_: inbox)
    with WebhookServer(("127.0.0.1", 0), config, tmp_path, lambda _: None) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            unavailable = (503, {"status": "admission unavailable"})
            assert probe(server, "/healthz") == unavailable
            for count in ("-1", "1.2", "01", "9" * 5000, "2", "3"):
                state[COUNT] = count
                assert probe(server, "/healthz") == unavailable
                assert probe(server, "/livez") == (200, {"status": "ok"})
                assert probe(server, "/startupz")[0] == (200 if count == "2" else 503)
                inbox.check()
                assert state == {CONFIG: inbox.policy, COUNT: count}
            state[COUNT] = "1"
            assert probe(server, "/healthz") == (200, {"status": "ok"})
            state[CONFIG] = "stale"
            assert probe(server, "/startupz") == unavailable
            assert probe(server, "/healthz") == unavailable
            assert probe(server, "/livez")[0] == 200
            assert probe(server, "/unknown")[0] == 404
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_liveness_does_not_require_local_capacity(tmp_path):
    config = ServiceConfig({}, 1, 1, 2, 1)
    with WebhookServer(("127.0.0.1", 0), config, tmp_path, lambda _: None) as server:
        server.queue.slots.record(1)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert probe(server, "/livez")[0] == 200
            assert probe(server, "/healthz")[0] == 503
        finally:
            server.shutdown()
            thread.join(timeout=3)
