import json
from subprocess import CompletedProcess

import pytest

from cirra import backup_observation as backup
from cirra import incidents

PARENT = "1" * 32
CHILD = "2" * 32
GEN = "a" * 64


def context(tmp_path):
    return backup.Observation(tmp_path / "private", tmp_path / "public")


@pytest.mark.parametrize("result", ["success", "skip", "missing", "failed"])
def test_parent_requires_its_payload(tmp_path, result):
    obs = context(tmp_path)
    obs.begin(PARENT)

    def start(argv, **kwargs):
        assert argv == ["systemctl", "start", f"cirra-private-backup@{GEN}.service"]
        if result in {"success", "failed"}:
            obs.child("start", GEN, CHILD)
        if result == "success":
            obs.child("success", GEN, CHILD)
        if result == "skip":
            obs.child("exec-condition", GEN, CHILD)
        return CompletedProcess(argv, int(result == "failed"))

    assert obs.start(GEN, PARENT, run=start) == int(result == "failed")
    assert obs.recovered(PARENT) == (result == "success")
    state = json.loads(obs.active.read_bytes())
    assert (
        state["state"]
        == {"success": "verified", "skip": "skipped", "missing": "unknown", "failed": "failed"}[
            result
        ]
    )


def test_old_child_cannot_clear_retry(tmp_path):
    obs = context(tmp_path)
    obs.begin(PARENT)

    def previous(argv, **kwargs):
        obs.child("start", GEN, CHILD)
        obs.child("success", GEN, CHILD)
        return CompletedProcess(argv, 0)

    obs.start(GEN, PARENT, run=previous)
    other = "3" * 32
    obs.begin(other)

    def skipped(argv, **kwargs):
        obs.child("success", GEN, CHILD)
        return CompletedProcess(argv, 0)

    obs.start(GEN, other, run=skipped)
    assert not obs.recovered(PARENT) and not obs.recovered(other)


@pytest.mark.parametrize("parent_first", [True, False])
def test_backup_failures_use_payload_in_either_order(tmp_path, parent_first):
    obs = context(tmp_path)
    obs.begin(PARENT)

    def failing_payload(argv, **kwargs):
        obs.child("start", GEN, CHILD)
        return CompletedProcess(argv, 1)

    obs.start(GEN, PARENT, run=failing_payload)
    unit = f"cirra-private-backup@{GEN}.service"
    sources = [("cirra-private-backup.service", PARENT), (unit, CHILD)]
    if not parent_first:
        sources.reverse()
    outbox = []
    for name, invocation in sources:

        def journal(argv, **kw):
            assert "_SYSTEMD_UNIT=" + unit in argv
            assert "_SYSTEMD_INVOCATION_ID=" + CHILD in argv
            return CompletedProcess(argv, 0, "TOKEN=do-not-show\ncredential setup timed out")

        detail = incidents.failure_detail(
            "private-backup",
            {"MONITOR_UNIT": name, "MONITOR_INVOCATION_ID": invocation},
            run=journal,
            backup_path=obs.summary,
        )
        incidents.transition(tmp_path, "alert", "private-backup", detail=detail, send=outbox.append)
    assert len(outbox) == 1 and GEN[:12] in outbox[0]["body"]
    assert "credential setup timed out" in outbox[0]["body"]
    assert "do-not-show" not in outbox[0]["body"] and GEN not in outbox[0]["body"]


def test_skipped_child_and_absent_monitor_leave_safe_detail(tmp_path):
    obs = context(tmp_path)
    assert not obs.recovered(PARENT)
    env = {"MONITOR_UNIT": "other.service", "MONITOR_INVOCATION_ID": "user supplied data"}

    def journal(argv, **kwargs):
        assert "_SYSTEMD_UNIT=cirra-standby-refresh.service" in argv
        assert not any("INVOCATION" in arg for arg in argv)
        return CompletedProcess(argv, 0, "long secret " * 400)

    assert incidents.failure_detail("standby-refresh", env, run=journal) == (
        "cirra-standby-refresh.service failed"
    )


def test_missing_correlation_never_prevents_a_real_backup(tmp_path):
    obs = context(tmp_path)
    obs.begin(PARENT)
    obs.active.write_text('{"parent":null}')
    calls = []

    def payload(argv, **kwargs):
        calls.append(argv)
        return CompletedProcess(argv, 0)

    assert obs.start(GEN, PARENT, run=payload) == 0
    assert len(calls) == 1 and not obs.recovered(PARENT)


def test_missing_invocation_never_reuses_a_previous_timeout():
    def stale_journal(*args, **kwargs):
        pytest.fail("read an earlier invocation")

    env = {
        "MONITOR_UNIT": "cirra-standby-refresh.service",
        "MONITOR_SERVICE_RESULT": "exit-code",
        "MONITOR_EXIT_CODE": "exited",
        "MONITOR_EXIT_STATUS": "243",
    }
    got = incidents.failure_detail("standby-refresh", env, run=stale_journal)
    assert "could not load service credentials" in got and "timeout" not in got


def test_invalid_public_correlation_falls_back_to_the_observed_failure(tmp_path):
    path = tmp_path / "summary"
    path.write_text(
        json.dumps(
            {
                "parent": PARENT,
                "unit": f"cirra-private-backup@{GEN}.service",
                "child": None,
                "state": "failed",
            }
        )
    )
    diagnostic = incidents.failure_detail(
        "private-backup",
        {"MONITOR_UNIT": "cirra-private-backup.service"},
        backup_path=path,
        run=lambda cmd, **kw: CompletedProcess(cmd, 0, ""),
    )
    assert diagnostic == "cirra-private-backup.service failed"


def test_supervisor_timeout_requires_settled_unit_before_next_start(tmp_path):
    import subprocess

    obs = context(tmp_path)
    obs.begin(PARENT)
    starts = []
    states = iter([("activating", ""), ("inactive", "44"), ("inactive", "")])

    def manager(cmd, **kwargs):
        if cmd[1] == "start":
            starts.append(cmd[2])
            assert 1500 < kwargs["timeout"] <= 1620
            if len(starts) == 1:
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return CompletedProcess(cmd, 0)
        assert cmd[1] == "show" and kwargs["timeout"] <= 30
        assert cmd[-1] == f"cirra-private-backup@{GEN}.service"
        active, job = next(states)
        return CompletedProcess(cmd, 0, f"LoadState=loaded\nActiveState={active}\nJob={job}\n")

    assert obs.start(GEN, PARENT, run=manager) != 0
    assert not obs.recovered(PARENT)
    for digit, expected in [("3", 1), ("4", 1), ("5", 2)]:
        invocation = digit * 32
        obs.begin(invocation)
        obs.start("b" * 64, invocation, run=manager)
        assert len(starts) == expected


def test_backup_resolution_has_its_own_short_deadline(monkeypatch):
    calls = []
    monkeypatch.setattr(backup.Observation, "recovered", lambda self, invocation: True)
    monkeypatch.setattr(backup.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    assert backup.main(["resolve"]) == 0
    [(cmd, kwargs)] = calls
    assert cmd == ["systemctl", "start", "cirra-health-resolve@private-backup.service"]
    assert 0 < kwargs["timeout"] <= 30 and kwargs["check"]
