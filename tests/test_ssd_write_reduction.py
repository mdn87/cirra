"""Regression tests for SSD write-reduction changes (keepalive, heartbeat, observer prune, sync)."""

import json
import os
import time
from types import SimpleNamespace

import pytest

from cirra import private_transfer, quorum
from cirra.job_queue import Queue
from cirra.worker import _HeartbeatPacer, prune_cold_observer_evidence


class KeepaliveQuorum:
    def __init__(self, *, ttl=15):
        self.config = SimpleNamespace(lease_seconds=15)
        self.ttl = ttl
        self.value = None
        self.leases = 0
        self.keepalives = []
        self.revokes = []
        self.compares = 0

    def get(self, key):
        return self.value

    def lease(self):
        self.leases += 1
        return f"{100 + self.leases}"

    def keepalive(self, lease):
        self.keepalives.append(lease)
        return self.ttl

    def revoke(self, lease):
        self.revokes.append(lease)

    def compare(self, checks, puts, *, leases=None, deletes=()):
        self.compares += 1
        if checks.get(quorum.OWNER_KEY) != self.value:
            return False
        self.value = puts.get(quorum.OWNER_KEY, self.value)
        if quorum.OWNER_KEY in deletes:
            self.value = None
        return True


def test_quorum_post_unwraps_keepalive_result_and_verifies_cluster_id():
    q = quorum.Quorum.__new__(quorum.Quorum)
    q.config = SimpleNamespace(cluster_id="123456789")

    class FakeReply:
        def __init__(self, payload):
            self.status = 200
            self._payload = json.dumps(payload).encode()

        def read(self, _limit):
            return self._payload

    class FakeConn:
        def __init__(self, payload):
            self._payload = payload

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            return FakeReply(self._payload)

    good = {
        "result": {
            "header": {"cluster_id": "123456789", "revision": "42"},
            "ID": "999",
            "TTL": "15",
        }
    }
    assert q._post(FakeConn(good), "lease/keepalive", {"ID": "999"}) == good["result"]

    bad = {
        "result": {
            "header": {"cluster_id": "999999999", "revision": "42"},
            "ID": "999",
            "TTL": "15",
        }
    }
    with pytest.raises(quorum.QuorumUnavailable):
        q._post(FakeConn(bad), "lease/keepalive", {"ID": "999"})


def test_owner_renew_uses_keepalive_without_raft_mutations(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(quorum.time, "monotonic", lambda: clock[0])
    voters = KeepaliveQuorum(ttl=15)
    owner = quorum.Owner(voters, lease_id="101")
    voters.value = owner.token

    clock[0] = 105.0
    owner.renew()
    assert voters.keepalives == ["101"]
    assert voters.leases == 0
    assert voters.compares == 0
    assert owner.deadline == 120.0

    # Zero TTL from keepalive means the lease expired on the server.
    voters.ttl = 0
    clock[0] = 110.0
    with pytest.raises(quorum.OwnershipLost):
        owner.renew()
    assert owner.lost.is_set()


def test_owner_maintaining_revokes_lease_on_clean_exit():
    voters = KeepaliveQuorum(ttl=15)
    owner = quorum.Owner(voters, lease_id="101")
    voters.value = owner.token
    with owner.maintaining():
        pass
    assert voters.revokes == ["101"]
    assert voters.value is None


def test_heartbeat_pacer_throttles_idle_writes(tmp_path, monkeypatch):
    clock = [50.0]
    monkeypatch.setattr("cirra.worker.time.monotonic", lambda: clock[0])
    queue = Queue(tmp_path)
    pacer = _HeartbeatPacer(interval=30)

    assert pacer.emit(queue) is True
    assert (tmp_path / "worker-status.json").is_file()
    clock[0] = 60.0
    assert pacer.emit(queue) is False
    # State transition writes immediately even inside interval.
    assert pacer.emit(queue, state="standby") is True
    clock[0] = 75.0
    assert pacer.emit(queue, state="standby") is False
    # Interval expiry writes again.
    clock[0] = 90.0
    assert pacer.emit(queue, state="standby") is True
    # Explicit invalidation (e.g. after job completion) forces next beat.
    clock[0] = 91.0
    pacer.invalidate()
    assert pacer.emit(queue, state="standby") is True


def test_prune_cold_observer_evidence_keeps_witnesses_and_recent_attempts(tmp_path):
    now = time.time()
    old = now - 9 * 86400
    fresh = now - 2 * 86400

    old_hash = "a" * 64
    fresh_hash = "b" * 64
    observer = tmp_path / "observer"
    old_attempt = observer / f"{old_hash}-{'1' * 32}"
    fresh_attempt = observer / f"{fresh_hash}-{'2' * 32}"
    witness_hist = observer / "history" / f"{old_hash}-witness"
    for directory in (
        old_attempt / "input",
        old_attempt / "git" / "objects" / "ab",
        fresh_attempt / "input",
        witness_hist,
    ):
        directory.mkdir(parents=True)

    receipt_old = observer / f"{old_hash}.json"
    receipt_fresh = observer / f"{fresh_hash}.json"
    receipt_old.write_text(json.dumps({"state": "published"}), encoding="utf-8")
    receipt_fresh.write_text(json.dumps({"state": "published"}), encoding="utf-8")
    old_tar = old_attempt / "source.tar"
    old_input_tar = old_attempt / "input" / "source.tar"
    old_obj = old_attempt / "git" / "objects" / "ab" / ("c" * 38)
    old_log = old_attempt / "container.log"
    witness_file = witness_hist / f"{'d' * 64}.json"
    fresh_tar = fresh_attempt / "source.tar"

    for path in (old_tar, old_input_tar, old_obj, old_log, witness_file):
        path.write_bytes(b"data")
        os.utime(path, (old, old))
    os.utime(receipt_old, (old, old))
    fresh_tar.write_bytes(b"fresh")
    os.utime(fresh_tar, (fresh, fresh))
    os.utime(receipt_fresh, (fresh, fresh))

    removed = prune_cold_observer_evidence(tmp_path, days=7, now=now)
    assert removed == 3
    assert not old_tar.exists()
    assert not old_input_tar.exists()
    assert not old_obj.exists()
    assert old_log.exists()
    assert receipt_old.exists()
    assert witness_file.exists()
    assert fresh_tar.exists()


def test_restore_into_defaults_to_sync_true(monkeypatch, tmp_path):
    calls = []

    def fake_restore(archive, destination, key, *, expected_snapshot=None, sync=True):
        calls.append(sync)
        return {"snapshot_id": "ok"}

    archive = tmp_path / "a.tar"
    archive.write_bytes(b"tar")
    key = b"k" * 32
    monkeypatch.setattr(private_transfer, "_restore", fake_restore)
    private_transfer.restore_into(archive, tmp_path / "dst", key)
    private_transfer.restore_into(archive, tmp_path / "dst", key, sync=False)
    assert calls == [True, False]
