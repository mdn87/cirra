"""Own each managed Linux recovery incident until its producer proves recovery."""

import json
import os
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

from cirra.incident_state import save, write_atomic
from cirra.locking import change_lock

ROOT = Path("/srv/lugos/state/glas/cirra-health")
BACKUP_DETAIL = Path("/run/cirra-backup-observed/summary.json")
UNITS = {
    "health": ("cirra-health.service", "Cirra health check"),
    "standby-refresh": ("cirra-standby-refresh.service", "Cirra standby refresh"),
    "private-backup": ("cirra-private-backup.service", "Cirra private backup"),
}
PAYLOAD = re.compile(r"cirra-private-backup@(seed|[0-9a-f]{64})\.service")
INVOCATION = re.compile("[0-9a-f]{32}")
RESULTS = {
    "timeout",
    "exit-code",
    "signal",
    "core-dump",
    "watchdog",
    "resources",
    "protocol",
    "oom-kill",
    "start-limit-hit",
}
GLAS = "/srv/lugos/runtimes/glas"


def allowed_unit(source, unit):
    return unit == UNITS[source][0] or (source == "private-backup" and PAYLOAD.fullmatch(unit))


def safe_unit(unit):
    match = PAYLOAD.fullmatch(unit)
    if match and len(match[1]) > 12:
        return f"cirra-private-backup@{match[1][:12]}….service"
    return unit


def failure_detail(source, environ, *, run=subprocess.run, backup_path=BACKUP_DETAIL):
    unit = environ.get("MONITOR_UNIT", "")
    inv = environ.get("MONITOR_INVOCATION_ID", "")
    result = environ.get("MONITOR_SERVICE_RESULT", "")
    if not allowed_unit(source, unit):
        unit, inv, result = UNITS[source][0], "", ""
    if source == "private-backup" and not PAYLOAD.fullmatch(unit):
        try:
            summary = json.loads(backup_path.read_bytes())
            if (
                PAYLOAD.fullmatch(summary["unit"])
                and INVOCATION.fullmatch(summary["parent"])
                and (summary["child"] == "" or INVOCATION.fullmatch(summary["child"]))
                and summary["state"] in {"pending", "failed"}
                and (not inv or summary["parent"] == inv)
            ):
                unit, inv = summary["unit"], summary["child"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
    labels = journal_labels(unit, inv, run)
    if result in RESULTS:
        labels.append(result)
    if (
        unit == environ.get("MONITOR_UNIT")
        and environ.get("MONITOR_EXIT_CODE") == "exited"
        and environ.get("MONITOR_EXIT_STATUS") in {"243", "CREDENTIALS"}
    ):
        labels.append("systemd could not load service credentials")
    return f"{safe_unit(unit)} failed" + (" (" + ", ".join(labels) + ")" if labels else "")


def journal_labels(unit, invocation, run):
    if not INVOCATION.fullmatch(invocation):
        return []
    filters = ["_SYSTEMD_UNIT=" + unit, "_SYSTEMD_INVOCATION_ID=" + invocation]
    # Raw service output may contain environment values. Only these fixed diagnoses leave the host.
    labels = []
    try:
        output = run(
            ["journalctl", *filters, "-n", "8", "-o", "cat", "--no-pager"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=3,
            check=False,
        )
        if output.returncode == 0:
            raw = output.stdout[-8192:].lower()
            if "credential" in raw and ("timed out" in raw or "timeout" in raw):
                labels.append("credential setup timed out")
            elif "credential" in raw and "fail" in raw:
                labels.append("credential setup failed")
            if "witness" in raw and ("timeout" in raw or "timed out" in raw):
                labels.append("witness timed out")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return labels


def make_event(source, mode, detail):
    event = {
        "schema": "lugos-operator-attention/v1",
        "source": "cirra-health",
        "dedupe_key": f"cirra-{source}-lugos-host",
    }
    if mode == "resolve":
        return dict(event, type="operator_attention.resolved", reason="run_succeeded")
    return dict(
        event,
        type="operator_attention.requested",
        id="attn-" + uuid.uuid4().hex,
        host="lugos-host",
        title=UNITS[source][1] + " failed",
        urgency="high",
        body=detail or UNITS[source][0] + " failed",
    )


def transition(root, mode, source, *, detail="", send):
    if source not in UNITS or mode not in {"alert", "resolve", "deliver"}:
        raise ValueError("unknown incident or transition")
    path = root / (source + ".json")
    legacy = root / "health-alert.pending" if source == "health" else None
    if mode != "alert" and not path.exists() and not (legacy and legacy.exists()):
        return
    with change_lock(root / "locks", source, 45):
        if path.exists():
            state = json.loads(path.read_bytes())
        else:
            state = {"open": bool(legacy and legacy.exists()), "failures": 0, "queue": []}
        now = datetime.now(UTC).isoformat()
        if mode == "alert":
            if not state["open"]:
                event = make_event(source, mode, detail)
                state.update(open=True, first_seen=now, failures=0, id=event["id"])
                state["queue"].append(event)
            state.update(last_seen=now, failures=state["failures"] + 1)
        elif mode == "resolve" and state["open"]:
            state["queue"].append(make_event(source, mode, ""))
            state["open"] = False
        save(path, state)
        if legacy and state["open"] and not legacy.exists() and state.get("id"):
            write_atomic(legacy, state["id"] + "\n")
        if send is None:
            return
        while state["queue"]:
            send(state["queue"][0])
            state["queue"].pop(0)
            save(path, state)
        if not state["open"]:
            if legacy:
                legacy.unlink(missing_ok=True)
            path.unlink(missing_ok=True)


def post_through_glas(event):
    mode = "alert" if event["type"] == "operator_attention.requested" else "resolve"
    # Both config files reuse their original Glas home, manifest and same-host route.
    proc = subprocess.run(
        [
            "/usr/bin/python3",
            "-I",
            "-B",
            f"{GLAS}/host-runtime.py",
            f"{GLAS}/config/cirra-incident-{mode}.json",
        ],
        input=json.dumps(event),
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    if proc.returncode:
        raise OSError("incident delivery failed; transition retained")


def main():
    args = sys.argv[1:]
    if len(args) != 2 or args[1] not in UNITS or args[0] not in {"resolve", "alert", "deliver"}:
        return 2
    mode, source = args
    try:
        if mode == "alert" and os.environ.get("MONITOR_SERVICE_RESULT") == "exec-condition":
            return 0
        detail = failure_detail(source, os.environ) if mode == "alert" else ""
        transition(
            ROOT, mode, source, detail=detail, send=post_through_glas if mode == "deliver" else None
        )
    except Exception:
        print("Cirra incident could not be recorded or delivered", file=sys.stderr)
        return 1
    return 0
