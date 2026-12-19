"""Exercise private staging with simulated read-only state and the bundled validator."""

import io
import json
import runpy
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from audit_fixtures import audit_policy, build_report

from cirra import audits
from cirra.domain import CirraError, canonical, digest, utc_now
from cirra.store import Store

SCRIPT = Path(__file__).parents[1] / "scripts/session-audit-inbox.py"


@pytest.fixture
def world(tmp_path_factory, monkeypatch, policy_data):
    root = tmp_path_factory.mktemp("inbox")
    state = root / "current.restores" / ("a" * 64)
    state.mkdir(parents=True)
    selector = root / "current"
    try:
        selector.symlink_to(state, target_is_directory=True)
    except OSError:
        # Some Windows development machines cannot create directory links.
        resolve, is_link = Path.resolve, Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda p: p == selector or is_link(p))
        monkeypatch.setattr(
            Path, "resolve", lambda p, **kw: state if p == selector else resolve(p, **kw)
        )
    inbox = root / "private"
    inbox.mkdir(mode=0o700)
    policy = audit_policy(root, policy_data)
    identity = audits.audit_identity(
        policy.audit, "full", audits.select_repository(policy), "b" * 40
    )
    route = SimpleNamespace(**identity["repository"], name="repo", policy=policy)
    config = SimpleNamespace(routes={"repo": route}, max_jobs=10000)
    store = Store(state)
    row, _ = audits.begin(store, identity)
    attempt = row["attempt_id"]
    key = audits.repository_key(identity["repository"])
    job = dict(
        id="d" * 32,
        identity=identity,
        audit_id=row["audit_id"],
        tier="full",
        attempt_id=attempt,
        scope=row["scope"],
        state="awaiting_import",
        work_key=digest([key, row["scope"], "full"]),
        sequence=1,
        not_before=0,
        accepted_at=utc_now(),
        updated_at=utc_now(),
        context={"route": "repo"},
        reason="test",
        cancel_requested=False,
        superseded_by=None,
    )
    queue = state / "audit-queue"
    queue.mkdir()
    record = queue / (job["id"] + ".json")
    record.write_text(canonical(job))
    checkout = state / "audit-attempts" / attempt / "checkout"
    checkout.mkdir(parents=True)
    packet = audits.make_packet(None, row, root / "stale")
    source = Path(audits.export_packet(packet, state))
    report = build_report("full", row["head"], repo_path=packet["repository"]["path"])
    acceptance = dict(
        reviewer="fixture",
        verdict="accept",
        digest=digest(report),
        evidence="Compared the source against catalog coverage in this fixture.",
    )
    payload = dict(report=report, markdown="# Fixture\n", acceptance=acceptance)
    process = runpy.run_path(str(SCRIPT))["execute"]
    env = process.__globals__
    monkeypatch.setitem(env, "load_service", lambda _: config)
    monkeypatch.setitem(
        env,
        "Store",
        lambda directory, readonly: Store(directory, readonly=True) if readonly else pytest.fail(),
    )
    monkeypatch.setattr(
        audits, "resolve", lambda path, rev: row["head"] if path == checkout else pytest.fail()
    )
    monkeypatch.setattr(
        audits.validate_report,
        "_git",
        lambda path, *args: row["head"].encode() if path == checkout else pytest.fail(),
    )

    def run(command, expected=None, target=attempt):
        monkeypatch.setitem(
            env,
            "sys",
            SimpleNamespace(stdin=SimpleNamespace(buffer=io.BytesIO(canonical(payload).encode()))),
        )
        return process(
            SimpleNamespace(
                command=command,
                state_dir=selector,
                inbox=inbox,
                service_config=None,
                digest=expected,
                attempt=target,
            )
        )

    return SimpleNamespace(**locals())


@pytest.mark.parametrize("flags", [{"cancel_requested": True}, {"superseded_by": "e" * 32}])
def test_inactive_waiters_do_not_block_the_inbox_or_accept_commands(world, flags):
    w = world
    inactive = dict(w.job, id="f" * 32, attempt_id="9" * 32, **flags)
    path = w.queue / (inactive["id"] + ".json")
    path.write_text(canonical(inactive))
    assert [item["attempt_id"] for item in w.run("list")] == [w.attempt]
    assert w.run("stage") == w.run("verify", digest(w.report))
    for command in ("packet", "stage", "verify"):
        with pytest.raises(CirraError, match="expected one waiting attempt"):
            w.run(command, digest(w.report), target=inactive["attempt_id"])
    w.record.write_text(canonical(dict(w.job, **flags)))
    assert w.run("list") == []
    assert json.loads(path.read_text()) == inactive


@pytest.mark.parametrize(
    "flags",
    [
        {"superseded_by": ""},
        {"superseded_by": "bad"},
        {"attempt_id": None},
        {"attempt_id": "7" * 32},
        {"cancel_requested": 1},
    ],
)
def test_malformed_or_unbound_waiter_is_refused(world, flags):
    world.record.write_text(canonical(dict(world.job, **flags)))
    with pytest.raises(CirraError):
        world.run("list")


def test_list_batches_only_metadata_and_preserves_legacy_queue_shape(world, monkeypatch):
    w = world
    w.job.pop("superseded_by")
    w.record.write_text(canonical(w.job))
    expected = {w.attempt}
    for i in (97, 98):
        scope = f"change:{i}"
        identity = dict(w.identity, head=f"{i:040x}")
        row, _ = audits.begin(w.store, identity, scope)
        job = dict(
            w.job,
            id=f"{i:032x}",
            attempt_id=row["attempt_id"],
            identity=identity,
            audit_id=row["audit_id"],
            scope=scope,
            work_key=digest([w.key, scope, "full"]),
        )
        expected.add(row["attempt_id"])
        (w.queue / (job["id"] + ".json")).write_text(canonical(job))
    monkeypatch.setitem(w.env, "ATTEMPT_BATCH", 2)
    original = sqlite3.connect
    calls = []

    def traced(*args, **kwargs):
        connection = original(*args, **kwargs)
        statements = []
        calls.append(statements)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced)
    assert {item["attempt_id"] for item in w.run("list")} == expected
    queries = [[s for s in statements if "FROM audits" in s] for statements in calls]
    [batch] = [statements for statements in queries if statements]
    assert len(batch) == 2
    assert all(
        "attempt_id IN" in sql and "report_json" not in sql and "*" not in sql for sql in batch
    )


def test_summary_counts_waits_and_recent_errors_without_exposing_identities(world):
    w = world
    result = w.run("summary")
    assert result["active"] == {"awaiting_import": 1}
    assert result["oldest_active"] == w.job["accepted_at"]
    assert w.attempt not in json.dumps(result)
    for state in ("deferred", "failed", "attention"):
        w.record.write_text(canonical(dict(w.job, state=state)))
        result = w.run("summary")
        group = "active" if state == "deferred" else "recent_errors"
        assert result[group] == {state: 1}


def test_stage_verify_and_list_without_mutating_queue(world):
    w = world
    (item,) = w.run("list")
    assert item["job_id"] == w.job["id"] and item["state"] == "prepared"
    assert item["staged_digests"] == []
    assert w.run("packet") == w.packet
    result = w.run("stage")
    path = Path(result["path"])
    assert path.parent == w.inbox / w.attempt / digest(w.report)
    assert w.run("verify", digest(w.report)) == result == w.run("stage")
    assert w.run("list")[0]["staged_digests"] == [digest(w.report)]
    assert json.loads(w.record.read_text()) == w.job
    with w.store.transaction() as db:
        db.execute("UPDATE audits SET state='complete', report_digest=?", (digest(w.report),))
    assert w.run("list")[0]["state"] == "complete"
    assert w.run("verify", digest(w.report)) == result
    path.with_suffix(".md").write_text("altered")
    with pytest.raises(CirraError):
        w.run("verify", digest(w.report))


@pytest.mark.parametrize(
    "fault",
    [
        "acceptance",
        "packet",
        "catalog",
        "invalid",
        "scope",
        "queue",
        "changed",
        "checkout",
        "oversize",
    ],
)
def test_inbox_refuses_bad_binding_before_saving(world, fault):
    w = world
    if fault == "acceptance":
        w.acceptance["verdict"] = "revise"
    elif fault == "packet":
        w.source.write_text(canonical(dict(w.packet, instructions="changed")))
    elif fault == "scope":
        with w.store.transaction() as db:
            db.execute("UPDATE audits SET scope='other'")
    elif fault == "oversize":
        w.payload["markdown"] = "x" * (w.env["MAX_MD"] + 1)
    elif fault == "changed":
        w.config.routes.clear()
    elif fault == "checkout":
        w.monkeypatch.setattr(audits, "resolve", lambda *args: "a" * 40)
    elif fault == "queue":
        w.record.write_text("{}")
    else:
        w.report.update({"catalog_digest": "mismatch"} if fault == "catalog" else {"coverage": []})
        w.acceptance["digest"] = digest(w.report)
    with pytest.raises(CirraError):
        w.run("stage")
    assert not list(w.inbox.iterdir())


@pytest.mark.parametrize("changed", ["report", "acceptance"])
def test_verify_refuses_edited_private_files(world, changed):
    path = Path(world.run("stage")["path"])
    if changed == "acceptance":
        path = next(path.parent.glob("acceptance-*.json"))
    data = json.loads(path.read_text())
    if changed == "report":
        data["notes"] = ["edit"]
    else:
        data["acceptance"]["reviewer"] = "another"
    path.write_text(canonical(data))
    with pytest.raises(CirraError):
        world.run("verify", digest(world.report))
