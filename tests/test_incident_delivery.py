"""Managed incidents retain in-order state across blocked or interrupted deliveries."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from cirra import incidents as inc


def record(root, mode="alert", send=None):
    return inc.transition(root, mode, "health", send=send)


def snapshot(root):
    return json.loads((root / "health.json").read_bytes())


def test_producer_records_during_send_and_stale_ack_cannot_advance_queue(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(inc.time, "time", lambda: clock[0])
    started, release = Event(), Event()
    sent = []

    def held(event):
        started.set()
        assert release.wait(5)

    record(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(record, tmp_path, "deliver", held)
        try:
            assert started.wait(2)
            pool.submit(record, tmp_path, "resolve").result(timeout=2)
            assert len(snapshot(tmp_path)["queue"]) == 2
            record(tmp_path, "deliver", sent.append)
            assert not sent
            clock[0] += 90
            record(tmp_path, "deliver", sent.append)
            record(tmp_path)
            remaining = snapshot(tmp_path)
        finally:
            release.set()
        pending.result()
    assert [event["type"].split(".")[-1] for event in sent] == ["requested", "resolved"]
    assert snapshot(tmp_path) == remaining


def test_retries_are_paced_then_quarantine_until_explicit_replay(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(inc.time, "time", lambda: now[0])
    attempts, delays = [], []

    def failure(event):
        attempts.append(event["id"])
        raise OSError("transport failed")

    record(tmp_path)
    record(tmp_path, "resolve")
    for _ in range(inc.MAX_ATTEMPTS - 1):
        with pytest.raises(OSError):
            record(tmp_path, "deliver", failure)
        delay = record(tmp_path, "deliver", failure)
        delays.append(delay)
        now[0] += delay + 1
    assert all(0 < a < b <= 120 for a, b in zip(delays, delays[1:], strict=False))
    with pytest.raises(inc.Quarantined):
        record(tmp_path, "deliver", failure)
    with pytest.raises(inc.Quarantined):
        record(tmp_path, "deliver", failure)
    assert len(attempts) == inc.MAX_ATTEMPTS and len(set(attempts)) == 1
    assert len(snapshot(tmp_path)["queue"]) == 2
    record(tmp_path, "replay")
    delivered = []
    record(tmp_path, "deliver", delivered.append)
    assert delivered[0]["id"] == attempts[0]
    assert delivered[1]["type"] == "operator_attention.resolved"


def test_permanent_failure_quarantines_immediately_and_keeps_bounded_order(tmp_path, monkeypatch):
    monkeypatch.setattr(inc, "MAX_QUEUE", 4)
    monkeypatch.setattr(inc.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 78))
    with pytest.raises(inc.Quarantined):
        record(tmp_path, send=inc.post_through_glas)
    record(tmp_path, "resolve")
    record(tmp_path)
    record(tmp_path, "resolve")
    before = snapshot(tmp_path)
    assert len(before["queue"]) == 4
    with pytest.raises(inc.BacklogFull):
        record(tmp_path)
    assert snapshot(tmp_path) == before


def test_versionless_incident_is_preserved_but_unknown_version_is_refused(tmp_path):
    event = inc.make_event("health", "alert", "diagnostic")
    path = tmp_path / "health.json"
    path.write_text(json.dumps({"open": True, "queue": [event], "failures": 1, "id": event["id"]}))
    record(tmp_path, "resolve")
    upgraded = snapshot(tmp_path)
    assert upgraded["schema_version"] == 1
    assert upgraded["queue"][0] == event
    upgraded["schema_version"] = 42
    path.write_text(json.dumps(upgraded))
    with pytest.raises(ValueError):
        record(tmp_path, "deliver", pytest.fail)
    assert snapshot(tmp_path) == upgraded


def test_operator_status_and_replay_never_contact_transport(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(inc, "ROOT", tmp_path)
    monkeypatch.setattr(inc, "post_through_glas", pytest.fail)

    def reject(event):
        raise inc.Quarantined

    with pytest.raises(inc.Quarantined):
        record(tmp_path, send=reject)
    original = snapshot(tmp_path)
    for action, code in (("status", 78), ("replay", 0), ("status", 0)):
        monkeypatch.setattr(inc.sys, "argv", ["incident.pyz", action, "health"])
        assert inc.main() == code
        if action == "status":
            result = json.loads(capsys.readouterr().out)
            assert result["queued"] == 1 and bool(result["quarantined"]) == bool(code)
            assert "body" not in result and "token" not in result
    assert snapshot(tmp_path)["queue"] == original["queue"]


def test_crashed_senders_consume_the_same_retry_budget(tmp_path, monkeypatch):
    now = [10.0]
    monkeypatch.setattr(inc.time, "time", lambda: now[0])
    record(tmp_path)

    def crash(event):
        raise SystemExit(1)

    for _ in range(inc.MAX_ATTEMPTS):
        with pytest.raises(SystemExit):
            record(tmp_path, "deliver", crash)
        now[0] += inc.CLAIM_SECONDS + 1
    with pytest.raises(inc.Quarantined):
        record(tmp_path, "deliver", pytest.fail)
    assert snapshot(tmp_path)["delivery"]["quarantined"] == "unconfirmed"


def test_expired_ack_without_takeover_requests_a_restart(tmp_path, monkeypatch):
    now = [10.0]
    monkeypatch.setattr(inc.time, "time", lambda: now[0])

    def expire(event):
        now[0] += inc.CLAIM_SECONDS

    with pytest.raises(TimeoutError):
        record(tmp_path, send=expire)
    before = snapshot(tmp_path)
    delivered = []
    record(tmp_path, "deliver", delivered.append)
    assert delivered == before["queue"]
