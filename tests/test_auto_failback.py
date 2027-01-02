import json
import threading
from types import SimpleNamespace

import pytest
from test_data_authority import Quorum, read, snapshot
from test_private_transfer import HOST, KEY, Repository, approved, fixture

from cirra import private_transfer as transfer
from cirra.data_authority import (
    AUTHORITY,
    FAILBACK_HANDOFF,
    FAILBACK_LAST,
    FAILBACK_MISSING_GRACE,
    FAILBACK_READY,
    DataAuthority,
)
from cirra.domain import CirraError, canonical, digest
from cirra.job_queue import AuditQueue
from cirra.quorum import QuorumConfig
from cirra.worker import (
    _archive_matches_authority,
    _FailbackAdvertiser,
    _needs_standby_epoch_sync,
)


def configured_host(
    cluster,
    root,
    name,
    *,
    auto_failback=True,
    soak=300,
    cooldown=1800,
    timeout=1800,
    recovery_archive=True,
):
    root.mkdir(exist_ok=True)
    quorum = SimpleNamespace(
        get=cluster.get,
        compare=cluster.compare,
        config=SimpleNamespace(
            node=name,
            preferred_node="linux",
            standby_node="mac",
            auto_failback=auto_failback,
            failback_soak_seconds=soak,
            failback_cooldown_seconds=cooldown,
            failback_handoff_timeout_seconds=timeout,
            recovery_archive=(root / "donor.zip") if recovery_archive else None,
        ),
    )
    return DataAuthority(
        SimpleNamespace(
            quorum=quorum, queue=SimpleNamespace(directory=root / "queue"), opaque=digest
        )
    )


def test_auto_failback_soak_handoff_cooldown_and_opacity(tmp_path, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr("cirra.data_authority._stamp", lambda: now)
    cluster = Quorum()
    primary = configured_host(cluster, tmp_path / "primary", "linux")
    mac = configured_host(cluster, tmp_path / "mac", "mac")
    primary.initialize(cluster)
    snapshot(primary.root, mac.root, now)
    mac.activate(cluster)

    mac_epoch = read(mac.root, "data-authority.json")["epoch"]
    assert primary.failback_target_epoch() == mac_epoch
    assert mac.failback_target_epoch() is None
    assert not mac.should_begin_failback()

    # Advertise primary readiness and enforce stability soak before handoff.
    ready = {"host": primary.primary, "epoch": mac_epoch, "ready_since": now}
    cluster.values[FAILBACK_READY] = canonical(ready)
    now += 299
    assert not mac.should_begin_failback()
    now += 1
    assert mac.should_begin_failback()

    # Begin atomic frozen handoff; verify opacity (no raw hostnames in quorum).
    handoff = mac.begin_failback_handoff(cluster)
    assert handoff["target"] == primary.primary
    assert handoff["backup_ready"] is False
    assert not mac.handoff_backup_complete()
    for key in (AUTHORITY, FAILBACK_HANDOFF, FAILBACK_READY):
        assert "linux" not in cluster.values[key] and "mac" not in cluster.values[key]

    # Exact frozen tip backup satisfies handoff completion.
    snapshot(mac.root, mac.root, now, backup=True)
    assert mac.handoff_backup_complete()
    updated = mac.mark_failback_backup_ready(cluster)
    assert updated["backup_ready"] is True

    # Preferred primary restores exact frozen tip and promotes atomically.
    recovered = configured_host(cluster, tmp_path / "recovered-primary", "linux")
    snapshot(mac.root, recovered.root, now)
    assert recovered.eligible()
    recovered.activate(cluster)
    assert recovered.eligible() and not mac.eligible()
    assert FAILBACK_HANDOFF not in cluster.values
    last = json.loads(cluster.values[FAILBACK_LAST])
    assert last["at"] == now and last["from_epoch"] == mac_epoch

    # Second failover back to mac hits anti-flapping cooldown until 1800s elapse.
    mac2 = configured_host(cluster, tmp_path / "mac2", "mac")
    snapshot(recovered.root, mac2.root, now)
    mac2.activate(cluster)
    assert recovered.failback_target_epoch() is None
    now += 1799
    assert recovered.failback_target_epoch() is None
    now += 1
    assert recovered.failback_target_epoch() == read(mac2.root, "data-authority.json")["epoch"]


def test_auto_failback_disabled_keeps_symmetric_refresh_without_preemption(tmp_path, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr("cirra.data_authority._stamp", lambda: now)
    cluster = Quorum()
    primary = configured_host(cluster, tmp_path / "primary", "linux", auto_failback=False)
    mac = configured_host(cluster, tmp_path / "mac", "mac", auto_failback=False)
    primary.initialize(cluster)
    snapshot(primary.root, mac.root, now)
    mac.activate(cluster)
    assert primary.expected_donor() == mac.host
    assert primary.failback_target_epoch() is None
    mac_epoch = read(mac.root, "data-authority.json")["epoch"]
    cluster.values[FAILBACK_READY] = canonical(
        {"host": primary.primary, "epoch": mac_epoch, "ready_since": now - 600}
    )
    assert not mac.should_begin_failback()


def test_auto_failback_aborts_and_unfreezes_without_touching_manual_freeze(tmp_path, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr("cirra.data_authority._stamp", lambda: now)
    cluster = Quorum()
    primary = configured_host(cluster, tmp_path / "primary", "linux", timeout=600)
    mac = configured_host(cluster, tmp_path / "mac", "mac", timeout=600)
    primary.initialize(cluster)
    snapshot(primary.root, mac.root, now)
    mac.activate(cluster)

    mac_epoch = read(mac.root, "data-authority.json")["epoch"]
    cluster.values[FAILBACK_READY] = canonical(
        {"host": primary.primary, "epoch": mac_epoch, "ready_since": now - 300}
    )
    handoff = mac.begin_failback_handoff(cluster)
    assert not mac.handoff_timed_out_or_target_gone(handoff)
    assert not mac.should_abort_stale_handoff()

    # If preferred primary vanishes mid-handoff, secondary aborts after grace window.
    cluster.values.pop(FAILBACK_READY)
    now += FAILBACK_MISSING_GRACE - 1
    assert not mac.should_abort_stale_handoff()
    now += 1
    assert mac.should_abort_stale_handoff()
    unfrozen = mac.abort_failback_handoff(cluster)
    assert unfrozen["target"] is None and FAILBACK_HANDOFF not in cluster.values
    assert mac.eligible()
    # Abort records cooldown backoff so persistent backup faults do not immediately re-freeze.
    cluster.values[FAILBACK_READY] = canonical(
        {"host": primary.primary, "epoch": mac_epoch, "ready_since": now - 600}
    )
    assert not mac.should_begin_failback()
    assert primary.failback_target_epoch() is None
    now += 1800
    assert mac.should_begin_failback()

    # Manual freeze (no FAILBACK_HANDOFF key) is never auto-aborted.
    mac.freeze(cluster, "linux")
    now += 10_000
    assert not mac.should_abort_stale_handoff()


def test_preferred_host_without_recovery_archive_or_symlink_never_advertises_failback(
    tmp_path, monkeypatch
):
    now = 1_800_000_000
    monkeypatch.setattr("cirra.data_authority._stamp", lambda: now)
    cluster = Quorum()
    cluster.lease = lambda ttl=None: pytest.fail("should not grant lease without automatic restore")
    primary_no_archive = configured_host(
        cluster, tmp_path / "primary", "linux", recovery_archive=False
    )
    mac = configured_host(cluster, tmp_path / "mac", "mac")
    primary_no_archive.initialize(cluster)
    snapshot(primary_no_archive.root, mac.root, now)
    mac.activate(cluster)

    assert primary_no_archive.failback_target_epoch() is None
    adv = _FailbackAdvertiser(cluster)
    assert adv.tick(primary_no_archive, primary_no_archive.root) is False
    # Even with recovery_archive configured, a non-symlink directory refuses readiness.
    primary_with_archive = configured_host(
        cluster, tmp_path / "primary2", "linux", recovery_archive=True
    )
    assert (
        adv.tick(primary_with_archive, primary_with_archive.root, selector=tmp_path / "primary2")
        is False
    )


def test_failback_advertiser_renews_lease_during_blocking_install(tmp_path, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr("cirra.data_authority._stamp", lambda: now)
    cluster = Quorum()
    keepalives = threading.Event()
    calls = []
    cluster.lease = lambda ttl=None: "77"

    def keepalive(lease_id):
        calls.append(lease_id)
        keepalives.set()
        return 60

    cluster.keepalive = keepalive
    cluster.revoke = lambda lease_id: None
    primary = configured_host(cluster, tmp_path / "primary", "linux")
    mac = configured_host(cluster, tmp_path / "mac", "mac")
    primary.initialize(cluster)
    snapshot(primary.root, mac.root, now)
    mac.activate(cluster)

    adv = _FailbackAdvertiser(cluster)
    assert adv.tick(primary, primary.root) is True
    with adv.keeping_alive(interval=0.02):
        assert keepalives.wait(timeout=1.0)
    assert "77" in calls


def test_failback_advertiser_renews_via_keepalive_and_revokes_on_clear(tmp_path, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr("cirra.data_authority._stamp", lambda: now)
    cluster = Quorum()
    events = []
    cluster.lease = lambda ttl=None: (events.append(("lease", ttl)), "99")[1]
    cluster.keepalive = lambda lease_id: (events.append(("keepalive", lease_id)), 60)[1]
    cluster.revoke = lambda lease_id: events.append(("revoke", lease_id))

    primary = configured_host(cluster, tmp_path / "primary", "linux")
    mac = configured_host(cluster, tmp_path / "mac", "mac")
    primary.initialize(cluster)
    snapshot(primary.root, mac.root, now)
    mac.activate(cluster)

    adv = _FailbackAdvertiser(cluster)
    assert adv.sleep_seconds(60) == 60
    assert adv.tick(primary, primary.root) is True
    assert adv.sleep_seconds(60) <= 20.5
    assert FAILBACK_READY in cluster.values
    assert events == [("lease", 60)]
    # Second tick inside keepalive window performs zero quorum mutations.
    assert adv.tick(primary, primary.root) is True
    assert events == [("lease", 60)]
    # Keepalive fires once interval passes.
    adv.next_keepalive = 0.0
    assert adv.tick(primary, primary.root) is True
    assert events == [("lease", 60), ("keepalive", "99")]
    adv.clear()
    assert events[-1] == ("revoke", "99")


def test_scheduled_backup_captures_frozen_handoff_tip_and_skips_manual_freeze(
    tmp_path, monkeypatch
):
    approved(monkeypatch)
    state, owner = fixture(tmp_path)
    repo = Repository()
    monkeypatch.setattr(transfer, "_restic", repo.command)

    # Manual freeze without handoff marker keeps existing standby response.
    marker = json.loads((state / "data-authority.json").read_bytes())
    marker["target"] = digest("other-host")
    (state / "data-authority.json").write_text(canonical(marker))
    owner.raw = canonical(marker)
    assert transfer.scheduled_backup(state, HOST, KEY, wait_seconds=0)["status"] == "standby"

    # Automatic failback handoff marker enables exact frozen-tip capture and verification.
    transfer.mark_handoff_backup_needed(state, marker)
    worker_done = threading.Event()
    errors = []

    def run_worker_capture():
        try:
            while not worker_done.is_set():
                res = transfer.capture_requested(state, owner, lambda: KEY, allow_frozen=True)
                if res is not None and (state / "data-backup.json").exists():
                    return
                worker_done.wait(0.05)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    thread = threading.Thread(target=run_worker_capture, daemon=True)
    thread.start()
    try:
        result = transfer.scheduled_backup(state, HOST, KEY, wait_seconds=10)
    finally:
        worker_done.set()
        thread.join(timeout=5)
    assert not errors
    assert result["status"] == "verified"
    assert result["tip"] == marker["tip"]
    backup = json.loads((state / "data-backup.json").read_bytes())
    assert backup["tip"] == marker["tip"] and backup["host"] == HOST


def test_archive_matches_authority_gates_frozen_tip_and_epoch(tmp_path):
    archive = tmp_path / "donor.zip"
    archive.write_bytes(b"zip")
    receipt = tmp_path / "donor.zip.receipt.json"
    host_a = "a" * 64
    epoch_1 = "1" * 64
    tip_old = "2" * 64
    tip_new = "3" * 64
    receipt.write_text(json.dumps({"host": host_a, "epoch": epoch_1, "tip": tip_old}))
    assert _archive_matches_authority(
        archive, {"host": host_a, "epoch": epoch_1, "tip": tip_new, "target": None}
    )
    assert not _archive_matches_authority(
        archive, {"host": host_a, "epoch": epoch_1, "tip": tip_new, "target": "b" * 64}
    )
    receipt.write_text(json.dumps({"host": host_a, "epoch": epoch_1, "tip": tip_new}))
    assert _archive_matches_authority(
        archive, {"host": host_a, "epoch": epoch_1, "tip": tip_new, "target": "b" * 64}
    )


def test_standby_epoch_sync_triggers_once_per_new_active_epoch(tmp_path):
    host_a, host_b = "a" * 64, "b" * 64
    epoch_1, epoch_2 = "1" * 64, "2" * 64
    tip_1 = "3" * 64
    state = tmp_path / "state"
    state.mkdir()
    (state / "data-authority.json").write_text(
        json.dumps({"host": host_b, "epoch": epoch_1, "tip": tip_1, "target": None})
    )
    # Different host/epoch while active host is unfrozen requires one-time standby resync.
    assert _needs_standby_epoch_sync(
        state, {"host": host_a, "epoch": epoch_2, "tip": tip_1, "target": None}
    )
    # Never resync during a frozen handoff.
    assert not _needs_standby_epoch_sync(
        state, {"host": host_a, "epoch": epoch_2, "tip": tip_1, "target": host_b}
    )
    # Once local state matches the active host and epoch, steady-state sync is a no-op.
    (state / "data-authority.json").write_text(
        json.dumps({"host": host_a, "epoch": epoch_2, "tip": tip_1, "target": None})
    )
    assert not _needs_standby_epoch_sync(
        state, {"host": host_a, "epoch": epoch_2, "tip": tip_1, "target": None}
    )


def test_quorum_config_loads_optional_failback_knobs(tmp_path):
    for name in ("ca.crt", "client.crt", "client.key"):
        (tmp_path / name).write_text("pem")
    base = {
        "endpoints": [
            "https://10.0.1.33:2379",
            "https://10.0.1.11:2379",
            "https://10.0.1.2:2379",
        ],
        "namespace": "cirra-test",
        "cluster_id": "12345",
        "ca": "ca.crt",
        "certificate": "client.crt",
        "private_key": "client.key",
        "routing_key_env": "CIRRA_ROUTING_KEY",
        "node": "lugos-host",
        "preferred_node": "lugos-host",
        "standby_node": "intelmac",
    }
    default_cfg = QuorumConfig.load(tmp_path, base)
    assert default_cfg.auto_failback is True
    assert default_cfg.failback_soak_seconds == 300
    assert default_cfg.failback_cooldown_seconds == 1800
    assert default_cfg.failback_handoff_timeout_seconds == 1800

    custom_cfg = QuorumConfig.load(
        tmp_path,
        {
            **base,
            "auto_failback": False,
            "failback_soak_seconds": 60,
            "failback_cooldown_seconds": 600,
            "failback_handoff_timeout_seconds": 900,
        },
    )
    assert custom_cfg.auto_failback is False
    assert custom_cfg.failback_soak_seconds == 60
    with pytest.raises(CirraError, match="boolean"):
        QuorumConfig.load(tmp_path, {**base, "auto_failback": "yes"})


def test_scheduled_audit_attaches_to_existing_attention_job_instead_of_spamming(tmp_path):
    queue = AuditQueue(tmp_path)
    identity = {
        "base": None,
        "catalog_digest": "a" * 64,
        "head": "b" * 40,
        "policy_digest": "c" * 64,
        "repository": {
            "instance": "https://github.com",
            "provider": "github",
            "repository_id": "1",
        },
        "skill_version": "1.1.0",
        "tier": "full",
    }
    first = queue.request(identity, "repository", reason="schedule", fresh=True)
    assert first["attached"] is False
    queue.update(first["job_id"], state="attention", error="reconcile the uncertain audit")
    second = queue.request(identity, "repository", reason="schedule", fresh=True)
    assert second == {"job_id": first["job_id"], "attached": True}
    # Explicit manual operator request still creates a new job if requested.
    manual = queue.request(identity, "repository", reason="manual", fresh=True)
    assert manual["attached"] is False and manual["job_id"] != first["job_id"]
