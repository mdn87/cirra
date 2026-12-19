"""Operator ordering, private report binding and fail-safe restarts."""

import json
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cirra import audits
from cirra.domain import canonical, digest, utc_now
from cirra.job_queue import AuditQueue
from cirra.store import Store

CLIENT = Path(__file__).resolve().parents[1] / "scripts/audit-sessions.py"
ATTEMPT = "1" * 32
DIGEST = "a" * 64


@pytest.fixture
def driver():
    return runpy.run_path(str(CLIENT))["settle"].__globals__


def test_operator_payloads_compile(driver):
    for name in ("PREFLIGHT", "IMPORT", "READBACK", "HEARTBEAT"):
        compile(driver[name], name, "exec")


def test_summary_is_read_only_passthrough(driver, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["audit-sessions.py", "summary"])
    driver.update(inbox=lambda command: {"command": command, "waiting": 0})
    driver["main"]()
    assert json.loads(capsys.readouterr().out) == {"command": "summary", "waiting": 0}


def test_mismatched_digest_never_pauses_workers(driver):
    def inbox(cmd, *args):
        if cmd == "list":
            return [{"attempt_id": ATTEMPT}]
        return {"digest": "0" * 64}

    driver.update(inbox=inbox, worker=lambda *_: pytest.fail("must not pause"))
    with pytest.raises(RuntimeError, match="Acceptance"):
        driver["settle"](ATTEMPT, DIGEST)


@pytest.mark.parametrize("failure", ["pause", "import", "restart", "heartbeat", None])
def test_standby_resumes_last_even_on_failure(driver, failure):
    log = []

    def worker(host, action):
        if action == "probe":
            return
        log.append((host, action))
        error = {"worker-start": "restart", "worker-stop": "pause"}[action]
        if host == driver["LINUX"] and failure == error:
            raise RuntimeError(error)

    def checkpoint(attempt, digest):
        assert (attempt, digest) == (ATTEMPT, DIGEST)
        if failure == "import":
            raise RuntimeError(failure)

    def inbox(cmd, *args):
        if cmd == "list":
            return [{"attempt_id": ATTEMPT, "job_id": "job"}]
        return {"attempt_id": ATTEMPT, "digest": DIGEST}

    def remote(argv, data):
        if data == driver["PREFLIGHT"].encode():
            return True
        assert data == driver["READBACK"].encode() and argv[-3:] == [ATTEMPT, DIGEST, "job"]
        return {"state": "done"}

    def run(command, data, timeout):
        assert data == driver["HEARTBEAT"].encode() and timeout == 120
        host = command[-2]
        if host == driver["MAC"]:
            assert '"$HOME/.local/share/cirra-standby/ha-current/.venv/bin/python"' in command[-1]
        elif failure == "heartbeat":
            raise RuntimeError(failure)
        log.append((host, "heartbeat"))
        return True

    driver.update(worker=worker, inbox=inbox, checkpoint=checkpoint, remote=remote, run=run)
    if failure:
        with pytest.raises(RuntimeError, match=failure):
            driver["settle"](ATTEMPT, DIGEST)
    else:
        assert driver["settle"](ATTEMPT, DIGEST)["state"] == "done"
    assert log == [
        ("intelmac", "worker-stop"),
        ("lugos-host", "worker-stop"),
        ("lugos-host", "worker-start"),
        *([] if failure in ("heartbeat", "restart") else [("lugos-host", "heartbeat")]),
        ("intelmac", "worker-start"),
        ("intelmac", "heartbeat"),
    ]


def test_only_replay_the_same_checkpoint(driver, monkeypatch):
    seen = []

    def remote(command, data):
        assert data == driver["IMPORT"].encode()
        seen.append(command)
        confirmed = len(seen) > 1
        return {
            "attempt_id": ATTEMPT,
            "report_digest": DIGEST,
            "state": "complete" if confirmed else "committed_unconfirmed",
            "authority_checkpointed": confirmed,
        }

    driver["remote"] = remote
    monkeypatch.setattr(driver["time"], "sleep", lambda _: None)
    assert driver["checkpoint"](ATTEMPT, DIGEST)["authority_checkpointed"]
    assert seen[0] == seen[1] and seen[0][-2:] == [ATTEMPT, DIGEST]


@pytest.mark.parametrize("linux", [True, False])
def test_wait_for_current_worker_heartbeat(driver, tmp_path, monkeypatch, capsys, linux):
    monkeypatch.setattr(sys, "argv", ["-", str(tmp_path)] if linux else ["-"])
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(os, "kill", lambda *_: None)
    properties = "ActiveState=active\nInvocationID=current\n"
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: properties)
    status = dict(pid=321, state="running" if linux else "standby", invocation_id="old")
    state = tmp_path if linux else tmp_path / ".local/share/cirra-standby/state/current"
    stamps = [utc_now() if linux else "2000-01-01T00:00:00+00:00"]

    def heartbeat(path):
        assert path == state / "worker-status.json"
        return canonical(dict(status, heartbeat_at=stamps[-1])).encode()

    def retry(_):
        assert len(stamps) == 1
        status["invocation_id"] = "current"
        stamps.append(utc_now())

    monkeypatch.setattr(Path, "read_bytes", heartbeat)
    monkeypatch.setattr(time, "sleep", retry)
    exec(driver["HEARTBEAT"], {})
    assert len(stamps) == 2 and json.loads(capsys.readouterr().out) is True


@pytest.mark.parametrize("archived", [True, False])
def test_lost_reply_reuses_exact_stored_result_without_checkout_or_pause(
    driver, tmp_path, monkeypatch, capsys, archived
):
    state = tmp_path / "current"
    state.mkdir()
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == state)
    store = Store(state)
    identity = dict(
        repository=dict(provider="github", instance="https://github.com", repository_id="42"),
        tier="pr",
        head="b" * 40,
        base="c" * 40,
        skill_version="1",
        catalog_digest="test",
        policy_digest="test",
    )
    attempt, _ = audits.begin(store, identity, "change:97")
    target = attempt["attempt_id"]
    report = {"tier": "pr", "head": identity["head"]}
    expected = digest(report)
    with store.transaction() as db:
        db.execute(
            "UPDATE audits SET state='complete', report_json=?, report_digest=?",
            (canonical(report), expected),
        )
    queue = AuditQueue(state)
    receipt = dict(
        state="published",
        attempt_id=target,
        audit_id=attempt["audit_id"],
        native_id="42",
        conclusion="neutral",
    )
    job = dict(
        id="a" * 32,
        attempt_id=target,
        audit_id=attempt["audit_id"],
        identity=identity,
        work_key="e" * 64,
        sequence=1,
        tier="pr",
        scope="change:97",
        state="done",
        not_before=0,
        accepted_at=utc_now(),
        context={},
        reason="test",
        cancel_requested=False,
        superseded_by=None,
        result={"publication": receipt},
    )
    queue.save(job)
    if archived:
        queue.archive([job], time.time() + 10 * 86400)
    path = state / "audit-publication" / (attempt["audit_id"] + ".json")
    path.parent.mkdir()
    path.write_text(canonical(receipt))

    def remote(argv, data):
        assert data == driver["READBACK"].encode()
        monkeypatch.setattr(sys, "argv", ["-", str(state), *argv[-3:]])
        exec(driver["READBACK"], {})
        return json.loads(capsys.readouterr().out)

    driver.update(inbox=lambda cmd: [], worker=lambda *_: pytest.fail("no pause"), remote=remote)
    result = driver["settle"](target, expected)
    assert result["state"] == "done" and result["native_id"] == "42"
    assert result == driver["status"](target, expected)
    with pytest.raises(SystemExit):
        driver["status"](target, "0" * 64)
    path.write_text(canonical(dict(receipt, native_id="other")))
    with pytest.raises(SystemExit):
        driver["settle"](target, expected)
