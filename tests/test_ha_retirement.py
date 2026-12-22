"""Retire the adapter without authorizing a new enrollment or weakening the old one."""

import json
import runpy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from test_intake_upgrade import policy_pair as intake_pair  # noqa: F401
from test_shared_inbox import MemoryQuorum, hint

from cirra import pins, retirement
from cirra.data_authority import AUTHORITY
from cirra.domain import CirraError, digest
from cirra.job_queue import Queue
from cirra.quorum import OWNER_KEY, Owner, QuorumUnavailable
from cirra.service_config import load_service
from cirra.shared_inbox import CONFIG, COUNT, PENDING, SharedInbox

DEPLOY = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/deploy-ha.py"))


@pytest.fixture
def projection(request, monkeypatch):
    path, _, _ = request.getfixturevalue("intake_pair")
    doc = yaml.safe_load(path.read_bytes())
    doc["routes"][0].update(name="cirra-github", repository="mdn87/cirra")
    doc["coordination"] = dict(
        endpoints=["https://a", "https://b", "https://c"],
        namespace="test",
        cluster_id="12",
        ca="a",
        certificate="b",
        private_key="c",
        routing_key_env="ROUTING",
        preferred_node="lugos-host",
        standby_node="intelmac",
        node="lugos-host",
        recovery_archive="recovery.zip",
    )
    path.write_text(yaml.safe_dump(doc))
    active = load_service(path)
    old = SimpleNamespace(
        name="cirra-gitlab", provider="gitlab", repository_id="2", intake_digest="c" * 64
    )
    previous = replace(active, routes={**active.routes, old.name: old})
    doc["routes"].append(
        dict(
            doc["routes"][0],
            name=old.name,
            provider=old.provider,
            repository_id=old.repository_id,
            repository="mdn87/cirra-sandbox",
        )
    )
    path.write_text(yaml.safe_dump(doc))
    identity = vars(old).copy()
    identity.pop("provider")
    monkeypatch.setattr(pins, "load_observer", lambda _: {"definition_digest": "d" * 64})
    before = path.read_bytes()
    with pytest.raises(CirraError):
        pins.upgrade_files(path)
    with pytest.raises(CirraError):
        pins.upgrade_files(path, retirement={**identity, "repository_id": "3"})
    updates = pins.upgrade_files(path, retirement=identity)
    assert path.read_bytes() == before
    for target, data in updates.items():
        target.write_bytes(data)
    return previous, load_service(path), path


def test_original_enrollment_counters_and_delivery_ids_survive(projection, tmp_path):
    previous, current, path = projection
    assert list(current.routes) == ["cirra-github"] and pins.check_pins(path)[0]["ok"]
    voters = MemoryQuorum()
    owner = Owner(voters)
    voters.state[OWNER_KEY] = owner.token

    def inbox(config):
        return SharedInbox(config, voters, Queue(tmp_path / "work"), lambda _: "r" * 32)

    old = inbox(previous)
    old.initialize(owner)
    voters.state["budget/day"] = "7"
    snapshot = dict(voters.state)
    live = inbox(current)
    live.check_startup()
    assert live.policy == old.policy and len(live.by_id) == 1
    with pytest.raises(CirraError, match="existing enrollment"):
        live.initialize(owner)
    with pytest.raises(CirraError, match="not active"):
        live.admit(previous.routes["cirra-gitlab"], hint("old"))
    with pytest.raises(QuorumUnavailable):
        inbox(replace(current, max_jobs_per_day=current.max_jobs_per_day + 1)).check()
    with pytest.raises(QuorumUnavailable):
        inbox(replace(current, retired_gitlab=(*current.retired_gitlab[:3], "f" * 64))).check()
    assert voters.state == snapshot
    old.admit(previous.routes["cirra-github"], hint("one"))
    assert live.admit(current.routes["cirra-github"], hint("one"))["duplicate"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("name", "cirra-github"),
        ("intake_digest", "abc"),
        ("repository_id", "-2"),
        ("reader_token_env", "REF"),
    ],
)
def test_retired_metadata_is_inert_and_ha_only(projection, field, value):
    _, _, path = projection
    doc = yaml.safe_load(path.read_bytes())
    path.write_text(yaml.safe_dump({k: v for k, v in doc.items() if k != "coordination"}))
    with pytest.raises(CirraError):
        load_service(path)
    doc["retired_gitlab"][field] = value
    path.write_text(yaml.safe_dump(doc))
    with pytest.raises(CirraError):
        load_service(path)


@pytest.mark.parametrize("mac", [True, False])
def test_role_updates_require_matching_direct_bindings(tmp_path, mac):
    roles = {k: v | {"GITHUB_" + k.upper()} for k, v in retirement.BINDINGS.items()}
    wrapper = tmp_path / "launcher.py"
    source = f"ROLE_SECRETS = {roles!r}\nassert ROLE_SECRETS\n".encode()
    for role, refs in roles.items():
        path = tmp_path / (("cirra-" if mac else "") + role + ".manifest.json")
        path.write_text(json.dumps({"secrets": [{"env": k, "secret_id": "opaque"} for k in refs]}))
    updates = retirement.binding_updates(wrapper, source, mac)
    assert len(updates) == 3 and all(b"GITLAB" not in data for data in updates.values())
    assert updates[wrapper].endswith(b"assert ROLE_SECRETS\n")
    assert len(json.loads(updates[path])["secrets"]) == 1
    assert b"GITLAB" in path.read_bytes()
    path.write_bytes(updates[path])
    with pytest.raises(CirraError):
        retirement.binding_updates(wrapper, source, mac)


@pytest.mark.parametrize(
    "fault", ["pending", "stale", "lease", "authority", "review", "audit", "publication"]
)
def test_transition_requires_recoverable_quiescent_linux(projection, monkeypatch, tmp_path, fault):
    _, config, _ = projection
    q = MemoryQuorum()
    monkeypatch.setattr(retirement, "Quorum", lambda _: q)
    authority = dict(
        host="1" * 64,
        epoch="2" * 64,
        tip="3" * 64,
        session=digest(["private-session", "owner"]),
        floor=1,
        target=None,
    )
    q.state.update({CONFIG: "policy", COUNT: "0", AUTHORITY: json.dumps(authority)})

    def write(file, data):
        path = tmp_path / file
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(data))

    write("data-authority.json", authority)
    backup = {**authority, "captured_at": datetime.now(UTC).isoformat(), "snapshot_id": "4" * 64}
    write("data-backup.json", backup)
    write(
        "audit-queue/1.json",
        dict(state="awaiting_import", identity={"repository": {"provider": "github"}}),
    )

    def check():
        return retirement.check_transition(config, tmp_path, "lugos-host", paused=True)

    proof = check()
    config.coordination.recovery_archive.write_bytes(b"archive")
    write(
        "recovery.zip.receipt.json",
        {
            **backup,
            "archive_digest": retirement.archive_digest(config.coordination.recovery_archive),
        },
    )
    mac = replace(config, coordination=replace(config.coordination, node="intelmac"))
    assert retirement.check_transition(mac, tmp_path, "intelmac", paused=True) == proof
    if fault == "pending":
        q.state[PENDING + "1"] = "pending"
    elif fault == "stale":
        write(
            "data-backup.json",
            {**backup, "captured_at": (datetime.now(UTC) - timedelta(days=2)).isoformat()},
        )
    elif fault == "lease":
        q.state[OWNER_KEY] = "owner"
        assert retirement.check_transition(config, tmp_path, "lugos-host", paused=False) == proof
    elif fault == "authority":
        write("data-authority.json", {**authority, "tip": "different"})
    elif fault == "review":
        write("queue/1.json", dict(state="retry"))
    elif fault == "audit":
        write(
            "audit-queue/1.json",
            dict(state="awaiting_import", identity={"repository": {"provider": "gitlab"}}),
        )
    else:
        write("publication/1.json", dict(state="uncertain"))
    with pytest.raises(CirraError):
        check()


@pytest.mark.parametrize("failure", ["mismatch", "peer", "second", "after", None])
def test_pair_previews_both_and_rolls_back_on_failure(monkeypatch, failure):
    writes = []

    def dispatch(req):
        action, host = req["action"], req["host"]
        if action == "probe":
            return {"healthy": True, "worker_active": failure == "peer", "ingress": None}
        if action == "retirement-switch":
            assert req["peer_healthy"] and req["expected"]["previous"] == "before"
            if host == "lugos-host" and failure == "second":
                raise RuntimeError("second activation failed")
            writes.append(host)
            return {"transaction": host}
        if action == "rollback":
            assert req["transaction"] == host
            writes.append("undo " + host)
            return
        if action == "retirement-check" and failure == "after":
            raise RuntimeError("late delivery")
        return {"enrollment": host if failure == "mismatch" else "enrolled", "previous": "before"}

    pair = DEPLOY["retire_pair"]
    monkeypatch.setitem(pair.__globals__, "dispatch", dispatch)
    if failure:
        with pytest.raises((ValueError, RuntimeError)):
            pair("a" * 40, preview=False)
    else:
        pair("a" * 40, preview=True)
        assert not writes
        pair("a" * 40, preview=False)
    assert (
        writes
        == {
            "mismatch": [],
            "peer": [],
            "second": ["intelmac", "undo intelmac"],
            "after": ["intelmac", "lugos-host", "undo lugos-host", "undo intelmac"],
            None: ["intelmac", "lugos-host"],
        }[failure]
    )


def test_mac_stop_checks_heartbeat_and_rechecks_child_identity(monkeypatch):
    monkeypatch.setattr("os.getuid", lambda: 501, raising=False)
    control = DEPLOY["Controller"](SimpleNamespace(mac=True))
    calls = []
    monkeypatch.setitem(control.unload_mac.__globals__, "run", lambda args: calls.append(args[1]))
    monkeypatch.setattr("os.kill", lambda pid, signal: calls.append(pid))
    monkeypatch.setattr(control, "mac_children", lambda role: {42: "current"})
    with pytest.raises(ValueError):
        control.unload_mac("worker", 41)
    assert not calls
    observations = iter([{42: "current"}, {42: "current"}, {}, {42: "old"}, {42: "other"}, {}])
    monkeypatch.setattr(control, "mac_children", lambda role: next(observations))
    control.unload_mac("worker", 42)
    control.unload_mac("webhook")
    assert calls == ["bootout", 42, "bootout"]


def test_single_host_retirement_is_not_an_operator_action(monkeypatch):
    monkeypatch.setattr(
        "sys.argv", ["deploy-ha.py", "retire-gitlab", "--host", "intelmac", "--sha", "a" * 40]
    )
    with pytest.raises(SystemExit) as error:
        DEPLOY["main"]()
    assert error.value.code == 2


@pytest.mark.parametrize("fault", [None, "ids", "mapping", "launcher", "collision", "consumer"])
def test_mac_preserves_grant_and_launches_only_the_exact_subset(tmp_path, fault):
    import plistlib

    profile = SimpleNamespace(wrapper=tmp_path / "run.py", units=tmp_path)
    files = {}
    saved = {}
    for role, names in {
        "webhook": ["GITHUB_WEBHOOK", "CIRRA_GITLAB_WEBHOOK_SECRET"],
        "worker": [
            "GITHUB_READER",
            "GITLAB_TOKEN",
            "GITLAB_PUBLISHER_TOKEN",
            "GITHUB_APP",
            "WITNESS",
        ],
        "witness": ["WITNESS"],
    }.items():
        original = tmp_path / f"cirra-{role}.manifest.json"
        doc = {
            "consumer": {"host": "intelmac", "project": "cirra"},
            "secrets": [{"env": name, "secret_id": name} for name in names],
        }
        if fault == "ids" and role == "witness":
            doc["secrets"][0]["secret_id"] = "unexpected"
        if fault == "consumer" and role == "worker":
            doc["consumer"]["host"] = "other"
        saved[original] = json.dumps(doc).encode()
        original.write_bytes(saved[original])
        if role == "witness":
            continue
        launcher = "unrecognized" if fault == "launcher" else "glas-noninteractive"
        env = dict(GLAS_MANIFEST=str(original), GLAS_PYTHON=str(tmp_path / launcher))
        (tmp_path / f"foo.newman.cirra-ha-{role}.plist").write_bytes(
            plistlib.dumps({"EnvironmentVariables": env})
        )
        doc["secrets"] = [row for row in doc["secrets"] if "GITLAB" not in row["env"]]
        if fault == "mapping":
            doc["secrets"][0]["secret_id"] = "other"
        files[original] = json.dumps(doc).encode()
    if fault == "collision":
        (tmp_path / "cirra-worker.runtime.manifest.json").write_bytes(b"unknown")
    plan = DEPLOY["mac_runtime_manifests"]
    if fault:
        with pytest.raises(ValueError):
            plan(profile, files, installed=False)
        return
    plan(profile, files, installed=False)
    assert len(files) == 4 and not set(files).intersection(saved)
    for path, raw in files.items():
        assert b"GITLAB" not in raw
        path.write_bytes(raw)
    assert all(path.read_bytes() == raw for path, raw in saved.items())
    plan(profile, {}, installed=True)
    (tmp_path / "cirra-webhook.runtime.manifest.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="exact active"):
        plan(profile, {}, installed=True)
