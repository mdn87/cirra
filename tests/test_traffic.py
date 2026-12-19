"""Test clock boundaries, aggregation and scheduled alerts without external services."""

import json
import runpy
import threading
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

import pytest

from cirra import coordination, traffic, webhook
from cirra.audit_reads import AuditReadServer
from cirra.domain import CirraError
from cirra.service_config import ServiceConfig
from cirra.store import Store
from cirra.traffic import DAY, HOUR, STEP

ROUTE = "b" * 16
END = DAY * 20000
NOW = END * STEP + 61
REPORTER = str(Path(__file__).parents[1] / "scripts/report-health.py")


class Voters(dict):
    def compare(self, checks, puts):
        assert all(self.get(k) == old for k, old in checks.items())
        self.update(puts)
        return True

    def scan(self, prefix, limit):
        assert prefix == traffic.PREFIX and len(self) <= limit
        return list(self.items()), False


def sample(number, *, ok=1, ms=2250):
    return [f"{number:032x}", ROUTE, ok, ms]


def captured(samples, start=END - DAY, stop=END):
    voters = Voters()
    for slot in range(start, stop):
        for origin in range(2):
            traffic.publish(voters, origin, slot, samples.get((origin, slot), []))
    return voters


def test_equal_utc_windows_deduplicate_request_ids_and_refuse_partial_rates():
    records = {
        (0, END - DAY): [sample(1), sample(2, ok=0)],
        (1, END - 1): [sample(1), sample(3)],
        (0, END): [sample(4)],
    }
    voters = captured(records, stop=END + 1)
    out = traffic.summarize(voters.items(), NOW + STEP)
    day = out["previous_day"]
    assert (day["observed"], day["accepted"], day["percent"]) == (3, 2, 66.67)
    assert day["end"] == out["today"]["start"]
    assert out["today"]["observed"] == 1
    voters.pop(traffic.bucket(1, END // HOUR - 1))
    partial = traffic.summarize(voters.items(), NOW)["previous_day"]
    assert partial["percent"] is None and partial["missing_intervals"] == [0, HOUR]


def test_conflicting_identity_cannot_hide_refusal():
    voters = captured({(0, END - 1): [sample(1)], (1, END - 1): [sample(1, ok=0)]})
    with pytest.raises(ValueError, match="conflicting"):
        traffic.summarize(voters.items(), NOW)


def test_bounded_rotation_and_overflow_do_not_report_a_quiet_hour():
    rows = [sample(i) for i in range(traffic.MAX_ROWS)]
    voters = captured({(0, END - 2): rows, (0, END - 1): [sample(500)]}, start=END - 2 * DAY)
    assert len(voters) == 96
    assert traffic.summarize(voters.items(), NOW)["previous_day"]["missing_intervals"] == [1, 0]
    traffic.publish(voters, 0, END, [])
    assert len(voters) == 96
    with pytest.raises(ValueError, match="clock"):
        traffic.publish(voters, 0, END - 2 * DAY, [])


@pytest.mark.parametrize("count,slow", [(99, False), (100, True)])
def test_p99_requires_two_closed_well_sampled_hours_at_the_same_route(count, slow):
    voters = captured(
        {
            (0, END - HOUR - 1): [sample(i) for i in range(100)],
            (1, END - 1): [sample(200 + i) for i in range(count)],
        },
        start=END - 2 * HOUR,
    )
    assert bool(traffic.summarize(voters.items(), NOW)["slow_routes"]) is slow
    assert not traffic.summarize(voters.items(), NOW - 2)["slow_routes"]
    voters.pop(traffic.bucket(1, END // HOUR - 2))
    assert not traffic.summarize(voters.items(), NOW)["slow_routes"]
    assert traffic.percentiles([("a", 5)] * 99 + [("a", 9000)])["a"]["p99_ms"] == 5


def test_reporter_alerts_for_active_worker_and_keeps_telemetry_failures_separate():
    reporter = runpy.run_path(REPORTER)
    env = reporter["run"].__globals__
    policy = SimpleNamespace(node="first", preferred_node="first")
    config = SimpleNamespace(routes={}, coordination=policy)
    voters = captured(
        {
            (0, END - HOUR - 1): [sample(i) for i in range(100)],
            (1, END - 1): [sample(200 + i) for i in range(100)],
        }
    )
    args = SimpleNamespace(
        service_config="service.yaml",
        state_dir="state",
        max_heartbeat_age=5,
        host_heartbeat_file="host",
        active_heartbeat_file="worker",
        timeout=1,
    )
    state = {"worker_state": "running"}

    def health(*args, **kwargs):
        return dict(
            healthy=True,
            problems=[],
            warnings=[],
            recovery_metrics=state,
            storage_metrics={"total_bytes": 120},
        )

    pushed = []
    env.update(
        Quorum=lambda _: voters,
        time=SimpleNamespace(time=lambda: NOW),
        reader_latency=lambda: "ok",
        check=health,
        load_service=lambda _: config,
        read_push_url=str,
        push=lambda name, ok, _, trust: pushed.append((name, ok, trust)),
    )
    assert reporter["run"](args)["problems"] == ["webhook_p99"]
    assert pushed == [("host", False, None), ("worker", False, None)]
    state["worker_state"] = "standby"
    assert reporter["run"](args)["healthy"]
    env.update(reader_latency=lambda: "slow")
    assert reporter["run"](args)["problems"] == ["audit_read_p99"]
    voters[next(iter(voters))] = "malformed-private-data"
    env.update(reader_latency=lambda: "unavailable")
    result = reporter["run"](args)
    assert result["healthy"] and pushed[-1] == ("host", True, None)
    assert result["storage_metrics"] == {"total_bytes": 120}
    assert "webhook_metrics_unavailable" in result["warnings"]
    assert "malformed-private-data" not in json.dumps(result)


@pytest.mark.parametrize("refuse", [False, True])
def test_receiver_flushes_only_opaque_completed_requests(tmp_path, monkeypatch, refuse, capsys):
    now = [0]
    monkeypatch.setattr(traffic, "time", SimpleNamespace(time=lambda: now[0]))
    voters = Voters()
    inbox = SimpleNamespace(quorum=voters, route_id=lambda route: ROUTE)
    policy = SimpleNamespace(node="first", standby_node="second")
    route = SimpleNamespace(name="private-route", secret_env="KEY")
    config = ServiceConfig({route.name: route}, 1, 1, 2, 2, coordination=policy)
    monkeypatch.setattr(coordination, "connect", lambda *_: inbox)

    def accept(route, raw, headers, secret, queue, on_eligible):
        on_eligible()
        if refuse:
            raise CirraError("full")
        return {"job_id": "private-job", "duplicate": True}

    monkeypatch.setattr(webhook, "accept", accept)
    with webhook.WebhookServer(("127.0.0.1", 0), config, tmp_path, lambda _: "a" * 32) as server:
        server.slots = threading.BoundedSemaphore(1)
        now[0] = STEP
        server.service_actions()
        assert not voters
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        client = HTTPConnection(*server.server_address, timeout=3)
        client.request("POST", "/hooks/private-route", b"{}", {"Content-Type": "application/json"})
        assert client.getresponse().status == (503 if refuse else 202)
        client.close()
        thread.join(3)
        # Wait for finish() on this single connection before rolling the clock.
        assert server.slots.acquire(timeout=2)
        server.slots.release()
        now[0] = 2 * STEP
        server.service_actions()
        server.flush.join(2)
        assert "private" not in json.dumps(voters)
        record = json.loads(capsys.readouterr().err)
        assert record["route_id"] == ROUTE
        row = traffic.decode(voters.items())[0, 1][0]
        assert row[:3] == [record["request_id"], ROUTE, int(not refuse)]


def test_local_reader_exposes_only_latency_state_and_recovers(tmp_path, monkeypatch):
    now = [0]
    monkeypatch.setattr(traffic, "time", SimpleNamespace(time=lambda: now[0]))
    Store(tmp_path)
    with AuditReadServer(("127.0.0.1", 0), tmp_path, token="a" * 40) as server:
        for hour in range(1, 4):
            now[0] = hour * 3600
            server.service_actions()
            for _ in range(100):
                server.durations.record(("audits", 1200 if hour < 3 else 100))
        assert server.latency == "slow"
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        client = HTTPConnection(*server.server_address, timeout=3)
        client.request("GET", "/healthz")
        response = client.getresponse()
        assert response.status == 200 and response.getheader("X-Cirra-Latency") == "slow"
        assert b"slow" not in response.read()
        client.close()
        thread.join(3)
        reader_latency = runpy.run_path(REPORTER)["reader_latency"]
        reader_latency.__globals__["DEFAULT_PORT"] = server.server_port
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        assert reader_latency() == "slow"
        thread.join(3)
        now[0] = 4 * 3600
        server.service_actions()
        assert server.latency == "ok"
        now[0] = 7 * 3600
        server.service_actions()
        assert server.latency == "warming"
