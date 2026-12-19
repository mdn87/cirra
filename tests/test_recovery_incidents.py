import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from cirra import incidents


def events(outbox):
    return [(e["type"].split(".")[-1], e["dedupe_key"]) for e in outbox]


def test_refresh_needs_its_own_success(tmp_path):
    outbox = []

    def run(mode, source):
        incidents.transition(
            tmp_path, mode, source, detail="credential setup timed out", send=outbox.append
        )

    run("alert", "standby-refresh")
    run("resolve", "health")
    run("alert", "standby-refresh")
    state = json.loads((tmp_path / "standby-refresh.json").read_bytes())
    assert state["failures"] == 2 and state["first_seen"] <= state["last_seen"]
    run("resolve", "standby-refresh")
    run("resolve", "standby-refresh")
    key = "cirra-standby-refresh-lugos-host"
    assert events(outbox) == [("requested", key), ("resolved", key)]
    assert "standby refresh" in outbox[0]["title"].lower()


def test_failed_transport_preserves_order_and_id(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(incidents.time, "time", lambda: now[0])
    attempts = []

    def broken(event):
        attempts.append(event.copy())
        raise OSError("lost acknowledgement")

    with pytest.raises(OSError):
        incidents.transition(tmp_path, "alert", "private-backup", send=broken)
    now[0] += 15  # The first retry is deliberately deferred.
    incidents.transition(tmp_path, "resolve", "private-backup", send=attempts.append)
    assert [v["type"].split(".")[-1] for v in attempts] == ["requested", "requested", "resolved"]
    assert attempts[0]["id"] == attempts[1]["id"]
    incidents.transition(tmp_path, "resolve", "private-backup", send=attempts.append)
    assert len(attempts) == 3


def test_legacy_marker_is_health_only_and_unknown_source_is_inert(tmp_path):
    marker = tmp_path / "health-alert.pending"
    marker.write_text("attn-" + "a" * 32 + "\n")
    outbox = []
    before = list(tmp_path.iterdir())
    with pytest.raises(ValueError):
        incidents.transition(tmp_path, "alert", "../../../bad", send=outbox.append)
    assert list(tmp_path.iterdir()) == before
    incidents.transition(tmp_path, "resolve", "private-backup", send=outbox.append)
    assert marker.exists() and not outbox
    incidents.transition(tmp_path, "resolve", "health", send=outbox.append)
    assert not marker.exists()
    assert events(outbox) == [("resolved", "cirra-health-lugos-host")]


def test_concurrent_failures_are_independent(tmp_path):
    outbox = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(
            pool.map(
                lambda source: incidents.transition(tmp_path, "alert", source, send=outbox.append),
                ["health", "private-backup", "health"] * 3,
            )
        )
    assert sorted(e["dedupe_key"] for e in outbox) == [
        "cirra-health-lugos-host",
        "cirra-private-backup-lugos-host",
    ]
