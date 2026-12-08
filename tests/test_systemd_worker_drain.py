"""A native stop must let an observer finish and refuse unrelated worker PIDs."""

import json
import os
import runpy
import signal
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="systemd uses Linux pidfds")
SCRIPT = Path(__file__).resolve().parents[1] / "scripts/drain-systemd-worker.py"
DRAIN = runpy.run_path(str(SCRIPT))["drain"]


@pytest.fixture
def worker(tmp_path):
    child = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-c",
            "import signal, subprocess, sys, time\n"
            "stopped = False\n"
            "def stop(*_):\n"
            "    global stopped\n"
            "    stopped = True\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "observer = subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(0.3); print(42)'])\n"
            "print('ready', flush=True)\n"
            "observer.wait()\n"
            "while not stopped: time.sleep(0.01)\n"
            "print('completed', flush=True)\n",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdout.readline().strip() == "ready"
    state = tmp_path / "state"
    state.mkdir()
    (state / "worker-status.json").write_text(
        json.dumps({"pid": child.pid, "invocation_id": "current"})
    )
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self/cgroup").write_bytes(b"0::/system.slice/cirra-ha-worker.service\n")
    (proc / str(child.pid)).mkdir()
    (proc / str(child.pid) / "cgroup").write_bytes((proc / "self/cgroup").read_bytes())
    (proc / str(child.pid) / "cmdline").write_bytes(b"python\0-m\0cirra\0worker\0")
    try:
        yield child, state, proc
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=3)
        child.stdout.close()


def test_stop_waits_for_current_observer_and_worker_completion(worker):
    child, state, proc = worker
    DRAIN(state, "current", proc=proc, timeout=3)
    assert child.wait(timeout=1) == 0
    assert child.stdout.read().splitlines() == ["42", "completed"]


@pytest.mark.parametrize("mismatch", ["invocation", "cgroup", "command"])
def test_stop_refuses_a_pid_outside_the_current_worker(worker, mismatch):
    child, state, proc = worker
    invocation = "old" if mismatch == "invocation" else "current"
    if mismatch == "cgroup":
        (proc / str(child.pid) / "cgroup").write_bytes(b"0::/system.slice/another.service\n")
    if mismatch == "command":
        (proc / str(child.pid) / "cmdline").write_bytes(b"python\0-m\0cirra\0serve-webhooks\0")
    with pytest.raises(ValueError):
        DRAIN(state, invocation, proc=proc, timeout=1)
    assert child.poll() is None


def test_already_exited_worker_needs_no_signal(worker):
    child, state, proc = worker
    child.kill()
    child.wait(timeout=3)
    DRAIN(state, "current", proc=proc, timeout=1)


def test_drain_deadline_does_not_itself_kill_an_unfinished_worker(worker):
    child, state, proc = worker
    os.kill(child.pid, signal.SIGSTOP)
    try:
        with pytest.raises(TimeoutError):
            DRAIN(state, "current", proc=proc, timeout=0.02)
        assert child.poll() is None
    finally:
        os.kill(child.pid, signal.SIGCONT)
