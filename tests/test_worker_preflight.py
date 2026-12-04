import json
import sqlite3
from subprocess import CompletedProcess

import pytest

from cirra import release_readiness as ready


def test_native_probe_cannot_run_a_changed_worker_command(tmp_path):
    def reject(*_args, **_kwargs):
        pytest.fail("modified command reached systemd")

    assert ready.native_probe(read=lambda _: b'{"command":["worker","--loop"]}', run=reject) == (
        "check-error/config"
    )


@pytest.mark.parametrize(
    ("count", "routing", "expected"),
    [(5, True, ready.BINDINGS_OK), (4, True, "blocked/bindings"), (5, False, "blocked/routing")],
)
def test_native_probe_observes_only_fixed_worker_bindings(tmp_path, count, routing, expected):
    cfg = {
        "command": [
            f"{ready.BASE}/ha-current/.venv/bin/python",
            "-I",
            "-B",
            f"{ready.BASE}/ha-launch/run-candidate.py",
            "worker",
            "--check",
        ],
        "manifest": f"{ready.BASE}/ha-launch/worker.manifest.json",
    }
    state = tmp_path / "live"
    state.write_bytes(b"authoritative state")

    def run(argv, **kwargs):
        if argv[0] == "systemctl":
            return CompletedProcess(argv, 0, b"not-found\n", b"")
        assert argv == ready.native_command()
        assert all("dispatch" not in a for a in argv)
        payload = {
            "role": "worker",
            "archived_python": True,
            "bootstrap_absent": True,
            "role_binding_count": count,
            "routing_ready": routing,
            "unused": "secret fixture",
        }
        return CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")

    assert ready.native_probe(read=lambda _: json.dumps(cfg), run=run) == expected
    assert state.read_bytes() == b"authoritative state"


def test_schedule_binding_requires_real_automation_row(tmp_path):
    db = tmp_path / "codex.db"
    with sqlite3.connect(db) as conn:
        conn.execute("create table automation_runs(thread_id, automation_id, source_cwd)")
        conn.executemany(
            "insert into automation_runs values(?,?,?)",
            [
                ("target", ready.SCHEDULE, str(tmp_path)),
                ("other", "another-automation", str(tmp_path)),
            ],
        )
    assert ready.schedule_workspace("target", db) == tmp_path
    assert ready.schedule_workspace("other", db) is None
    assert ready.schedule_workspace("interactive", db) is None


def test_native_role_failure_keeps_the_deployed_diagnosis_bounded():
    cfg = {
        "command": [
            f"{ready.BASE}/ha-current/.venv/bin/python",
            "-I",
            "-B",
            f"{ready.BASE}/ha-launch/run-candidate.py",
            "worker",
            "--check",
        ],
        "manifest": f"{ready.BASE}/ha-launch/worker.manifest.json",
    }

    def run(cmd, **kwargs):
        if cmd[0] == "systemctl":
            return CompletedProcess(cmd, 0, b"not-found", b"")
        return CompletedProcess(
            cmd,
            1,
            b"",
            b"private context\nCirra candidate could not load its role or routing credential.",
        )

    assert ready.native_probe(read=lambda _: json.dumps(cfg), run=run) == "blocked/role-or-routing"


def test_code_and_work_are_safely_normalized(tmp_path):
    def error():
        return "bad diagnostic with private details"

    got = ready.evaluate(tmp_path / "status", error)
    assert got["current"] == "check-error/output"
    with pytest.raises(ValueError):
        ready.evaluate(tmp_path / "status", error, "unbounded human report")
