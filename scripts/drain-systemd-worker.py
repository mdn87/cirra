"""Finish the current worker pass before systemd terminates its process group.

Install as a host-owned ExecStop helper, independent of application rollbacks.
The Glas launcher is the unit's main PID; only the verified Cirra child handles
SIGTERM by draining. Signalling the whole group also kills its observer.
"""

import argparse
import json
import os
import select
import signal
from pathlib import Path


def drain(state_dir, invocation_id, *, timeout=1200, proc=Path("/proc")):
    status = json.loads((state_dir / "worker-status.json").read_bytes())
    pid = status.get("pid")
    if (
        not invocation_id
        or status.get("invocation_id") != invocation_id
        or type(pid) is not int
        or pid <= 1
    ):
        raise ValueError("worker heartbeat does not identify this service invocation")
    try:
        descriptor = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        poller = select.poll()
        poller.register(descriptor, select.POLLIN)
        if poller.poll(0):
            return
        try:
            own_group = (proc / "self/cgroup").read_bytes()
            group = (proc / str(pid) / "cgroup").read_bytes()
            args = (proc / str(pid) / "cmdline").read_bytes().split(b"\0")
        except FileNotFoundError:
            if poller.poll(0):
                return
            raise
        if (
            not own_group.strip()
            or group != own_group
            or not any(
                args[i : i + 3] == [b"-m", b"cirra", b"worker"] for i in range(len(args) - 2)
            )
        ):
            raise ValueError("heartbeat PID is not this unit's Cirra worker")
        try:
            signal.pidfd_send_signal(descriptor, signal.SIGTERM)
        except ProcessLookupError:
            return
        if not poller.poll(int(timeout * 1000)):
            raise TimeoutError("worker did not drain within the stop deadline")
    finally:
        os.close(descriptor)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        drain(args.state_dir, os.environ.get("INVOCATION_ID"))
    except (OSError, ValueError, TypeError, AttributeError):
        print(
            "Cirra worker drain failed; systemd will perform its configured stop cleanup.",
            flush=True,
        )
        return 1
    print("Cirra worker drained before process-group cleanup.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
