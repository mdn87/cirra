"""Correlate the private-backup supervisor and its synchronous systemd payload."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from cirra.domain import CirraError
from cirra.incident_state import save
from cirra.locking import change_lock

BACKUP_TIMEOUT = 26 * 60  # Allow the unit its full 25 minutes plus manager overhead.
CONTROL_TIMEOUT = 15
GENERATION = re.compile("seed|[0-9a-f]{64}")
INVOCATION = re.compile("[0-9a-f]{32}")
PRIVATE = Path("/run/cirra-backup-correlation")
PUBLIC = Path("/run/cirra-backup-observed")


class Observation:
    def __init__(self, private=PRIVATE, public=PUBLIC):
        self.private, self.public = private, public
        self.active = private / "active.json"
        self.summary = public / "summary.json"
        self.pending = private / "in-flight.json"

    def write(self, data):
        save(self.active, data)
        # Only these non-secret unit attributes are visible to the alert sandbox.
        save(self.summary, {k: data[k] for k in ("parent", "unit", "state", "child")})
        self.summary.chmod(0o644)

    def read(self):
        try:
            data = json.loads(self.active.read_bytes())
            if (
                isinstance(data, dict)
                and INVOCATION.fullmatch(data.get("parent", ""))
                and isinstance(data.get("state"), str)
                and isinstance(data.get("unit"), str)
                and (data.get("child") == "" or INVOCATION.fullmatch(data.get("child", "")))
            ):
                return data
        except (OSError, TypeError, ValueError):
            pass
        return {}

    def begin(self, parent):
        if not INVOCATION.fullmatch(parent):
            raise ValueError("invalid supervisor invocation")
        self.private.mkdir(mode=0o700, exist_ok=True)
        self.public.mkdir(mode=0o755, exist_ok=True)
        self.public.chmod(0o755)
        with change_lock(self.private, "record", 5):
            self.write({"parent": parent, "child": "", "unit": "", "state": "selecting"})

    def settled(self, run):
        # A timed-out systemctl client does not cancel the manager's job. Reconcile
        # the original unit even when the selector has since moved to another version.
        if not self.pending.exists():
            return True
        generation = json.loads(self.pending.read_bytes())["generation"]
        if not GENERATION.fullmatch(generation):
            raise ValueError("invalid pending backup generation")
        result = run(
            [
                "systemctl",
                "show",
                "--all",
                "-p",
                "LoadState,ActiveState,Job",
                f"cirra-private-backup@{generation}.service",
            ],
            timeout=CONTROL_TIMEOUT,
            capture_output=True,
            text=True,
            check=False,
        )
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        return (
            result.returncode == 0
            and fields.get("LoadState") == "loaded"
            and fields.get("ActiveState") in ("inactive", "failed")
            and fields.get("Job") in ("", "0")
        )

    def start(self, generation, parent, *, run=subprocess.run):
        if not GENERATION.fullmatch(generation):
            raise ValueError("invalid backup generation")
        unit = f"cirra-private-backup@{generation}.service"
        # Single-flight supervisor. Payload callbacks take only the short record lock.
        with change_lock(self.private, "supervisor", 0):
            try:
                if not self.settled(run):
                    print("Prior backup is still active or unconfirmed", file=sys.stderr)
                    return 1
                save(self.pending, {"generation": generation})
                try:
                    with change_lock(self.private, "record", 5):
                        record = self.read()
                        if (
                            not INVOCATION.fullmatch(parent)
                            or record.get("parent") != parent
                            or record.get("state") != "selecting"
                        ):
                            raise ValueError("no current supervisor")
                        self.write(dict(record, state="pending", unit=unit))
                except (OSError, ValueError, CirraError):
                    print("Running backup without matching recovery evidence", file=sys.stderr)
                child = run(["systemctl", "start", unit], check=False, timeout=BACKUP_TIMEOUT)
            except subprocess.TimeoutExpired:
                print("Backup outcome unconfirmed. Reconcile before retrying.", file=sys.stderr)
                return 1
            try:
                self.finish(parent, unit, child.returncode)
            except (OSError, ValueError, CirraError):
                print("Backup ended without matching payload evidence", file=sys.stderr)
            if not child.returncode:
                self.pending.unlink(missing_ok=True)
            return child.returncode

    def finish(self, parent, unit, returncode):
        with change_lock(self.private, "record", 5):
            record = self.read()
            if record.get("parent") != parent or record.get("unit") != unit:
                print("Missing matching Cirra backup evidence", file=sys.stderr)
                return
            if returncode:
                state = "failed"
            else:
                state = {"payload_succeeded": "verified", "skipped": "skipped"}.get(
                    record.get("state", ""), "unknown"
                )
            self.write(dict(record, state=state))
            if state == "unknown":
                print("Backup ended without matching payload evidence", file=sys.stderr)

    def child(self, phase, generation, invocation):
        if not (GENERATION.fullmatch(generation) and INVOCATION.fullmatch(invocation)):
            raise ValueError("invalid payload identity")
        if not self.private.is_dir():
            return
        with change_lock(self.private, "record", 5):
            record = self.read()
            if record.get("unit") != f"cirra-private-backup@{generation}.service":
                return
            if phase == "start" and record["state"] == "pending":
                self.write(dict(record, state="running", child=invocation))
            elif (
                phase == "success"
                and record["state"] == "running"
                and record["child"] == invocation
            ):
                self.write(dict(record, state="payload_succeeded"))
            elif phase == "exec-condition" and record["state"] == "pending":
                self.write(dict(record, state="skipped", child=invocation))
            elif (
                phase == "failed"
                and record["state"] in {"pending", "running"}
                and record["child"] in {"", invocation}
            ):
                self.write(dict(record, state="failed", child=invocation))

    def recovered(self, parent):
        record = self.read()
        return (
            bool(INVOCATION.fullmatch(parent))
            and record.get("parent") == parent
            and record.get("state") == "verified"
            and bool(INVOCATION.fullmatch(record.get("child", "")))
        )


def main(args):
    obs = Observation()
    invocation = os.environ.get("INVOCATION_ID", "")
    if args == ["begin"]:
        obs.begin(invocation)
    elif args == ["resolve"]:
        if obs.recovered(invocation):
            subprocess.run(
                ["systemctl", "start", "cirra-health-resolve@private-backup.service"],
                check=True,
                timeout=CONTROL_TIMEOUT,
            )
    elif len(args) == 2 and args[0] == "run":
        return obs.start(args[1], invocation)
    elif len(args) == 2 and args[0] in {"start", "success", "stop"}:
        phase = args[0]
        if phase == "stop":
            result = os.environ.get("SERVICE_RESULT", "")
            if result == "success":
                return 0
            phase = "exec-condition" if result == "exec-condition" else "failed"
        obs.child(phase, args[1], invocation)
    else:
        raise ValueError("unknown backup observation")
    return 0
