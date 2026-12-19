"""Exercise private staging with simulated read-only state and the bundled validator."""

import io
import json
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest
from audit_fixtures import audit_policy, build_report

from cirra import audits
from cirra.domain import CirraError, canonical, digest, utc_now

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
    attempt = "c" * 32
    key = audits.repository_key(identity["repository"])
    row = dict(
        attempt_id=attempt,
        audit_id=digest(identity),
        head=identity["head"],
        tier="full",
        scope="repository",
        state="prepared",
        repository_key=key,
        identity_json=canonical(identity),
    )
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
    (state / "cirra.sqlite3").touch()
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
        env, "Store", lambda directory, readonly: directory if readonly else pytest.fail()
    )
    monkeypatch.setattr(
        audits, "get", lambda store, a: row if store == state and a == attempt else pytest.fail()
    )
    monkeypatch.setattr(
        audits, "resolve", lambda path, rev: row["head"] if path == checkout else pytest.fail()
    )
    monkeypatch.setattr(
        audits.validate_report,
        "_git",
        lambda path, *args: row["head"].encode() if path == checkout else pytest.fail(),
    )

    def run(command, expected=None):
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
                attempt=attempt,
            )
        )

    return SimpleNamespace(**locals())


def test_stage_verify_and_list_without_mutating_queue(world):
    w = world
    (item,) = w.run("list")
    assert item["job_id"] == w.job["id"] and item["state"] == "prepared"
    assert w.run("packet") == w.packet
    result = w.run("stage")
    path = Path(result["path"])
    assert path.parent == w.inbox / w.attempt / digest(w.report)
    assert w.run("verify", digest(w.report)) == result == w.run("stage")
    assert json.loads(w.record.read_text()) == w.job
    w.row.update(state="complete", report_digest=digest(w.report))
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
        w.row["scope"] = "other"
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
