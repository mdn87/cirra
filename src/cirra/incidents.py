"""Own each managed Linux recovery incident until its producer proves recovery."""

import json
import os
import random
import re
import subprocess
import sys
import time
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


MAX_QUEUE = 32
MAX_ATTEMPTS = 5
SEND_TIMEOUT = 30
CLAIM_SECONDS = SEND_TIMEOUT + 15
QUARANTINE_EXIT = 78


class Quarantined(Exception):
    """Keep this event and its successors until explicit operator replay."""


class BacklogFull(Exception):
    """Do not evict an admitted event to make room for a new incident."""


def _load(path):
    state = json.loads(path.read_bytes())
    # The original worker wrote unversioned open/failures/queue records.
    version = state.get("schema_version", 1)
    if (
        type(version) is not int
        or version != 1
        or type(state.get("open")) is not bool
        or type(state.get("failures")) is not int
        or not isinstance(state.get("queue"), list)
    ):
        raise ValueError("unsupported incident record")
    state["schema_version"] = 1
    return state


def _record(path, legacy, mode, source, detail):
    if path.exists():
        state = _load(path)
    else:
        state = {
            "schema_version": 1,
            "open": bool(legacy and legacy.exists()),
            "failures": 0,
            "queue": [],
        }
    now = datetime.now(UTC).isoformat()
    if mode == "replay":
        if not state.get("delivery", {}).get("quarantined"):
            raise ValueError("no quarantined incident")
        del state["delivery"]
    elif mode == "alert":
        if not state["open"]:
            # Reserve a slot for this incident's eventual resolution, even during outages.
            if len(state["queue"]) + 2 > MAX_QUEUE:
                raise BacklogFull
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


def _claim(path, legacy):
    if not path.exists():
        return None
    state = _load(path)
    if not state["queue"]:
        if not state["open"]:
            if legacy:
                legacy.unlink(missing_ok=True)
            path.unlink()
        return None
    delivery = state.setdefault("delivery", {})
    if delivery.get("quarantined"):
        raise Quarantined
    now = time.time()
    remaining = delivery.get("until", 0) - now
    if remaining > 0:
        return remaining
    # Count before sending so even a process crash consumes an attempt.
    if delivery.get("attempts", 0) >= MAX_ATTEMPTS:
        delivery.update(quarantined="unconfirmed")
        save(path, state)
        raise Quarantined
    token = uuid.uuid4().hex
    delivery.update(
        token=token, attempts=delivery.get("attempts", 0) + 1, until=now + CLAIM_SECONDS
    )
    save(path, state)
    return token, state["queue"][0]


def _finish(path, token, error):
    if not path.exists():
        return False
    state = _load(path)
    delivery = state.get("delivery", {})
    if delivery.get("token") != token:
        return False  # A replacement now owns delivery.
    if time.time() >= delivery["until"]:
        raise TimeoutError("incident delivery claim expired")
    if error is None:
        state["queue"].pop(0)
        del state["delivery"]
    else:
        del delivery["token"]
        if isinstance(error, Quarantined) or delivery["attempts"] >= MAX_ATTEMPTS:
            delivery["quarantined"] = "permanent" if isinstance(error, Quarantined) else "exhausted"
            save(path, state)
            raise Quarantined from error
        delay = min(120, 10 * 2 ** (delivery["attempts"] - 1))
        delivery["until"] = time.time() + random.uniform(delay * 0.75, delay)
    save(path, state)
    return True


def transition(root, mode, source, *, detail="", send):
    if source not in UNITS or mode not in {"alert", "resolve", "deliver", "replay"}:
        raise ValueError("unknown incident or transition")
    path = root / (source + ".json")
    legacy = root / "health-alert.pending" if source == "health" else None
    locks = root / "locks"
    with change_lock(locks, source, 5):
        if mode == "resolve" and not path.exists() and not (legacy and legacy.exists()):
            return
        if mode != "deliver":
            _record(path, legacy, mode, source, detail)
    if send is None:
        return
    while True:
        with change_lock(locks, source, 5):
            claim = _claim(path, legacy)
        if not isinstance(claim, tuple):
            return claim  # Empty queue or positive delay before the next attempt.
        token, event = claim
        try:
            send(event)
        except Exception as exc:
            with change_lock(locks, source, 5):
                _finish(path, token, exc)
            raise
        with change_lock(locks, source, 5):
            if not _finish(path, token, None):
                return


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
        timeout=SEND_TIMEOUT,
        check=False,
    )
    if proc.returncode == QUARANTINE_EXIT:
        raise Quarantined
    if proc.returncode:
        raise OSError("incident delivery failed; transition retained")


def main():
    args = sys.argv[1:]
    if (
        len(args) != 2
        or args[1] not in UNITS
        or args[0] not in {"resolve", "alert", "deliver", "replay", "status"}
    ):
        return 2
    mode, source = args
    try:
        if mode == "status":
            path = ROOT / (source + ".json")
            state = _load(path) if path.exists() else {}
            delivery = state.get("delivery", {})
            result = {
                "source": source,
                "open": state.get("open", False),
                "queued": len(state.get("queue", [])),
                "attempts": delivery.get("attempts", 0),
                "quarantined": delivery.get("quarantined"),
            }
            print(json.dumps(result, sort_keys=True))
            return QUARANTINE_EXIT if result["quarantined"] else 0
        if mode == "alert" and os.environ.get("MONITOR_SERVICE_RESULT") == "exec-condition":
            return 0
        detail = failure_detail(source, os.environ) if mode == "alert" else ""
        if mode == "deliver":
            while wait := transition(ROOT, mode, source, send=post_through_glas):
                time.sleep(min(wait, 120))
        else:
            transition(ROOT, mode, source, detail=detail, send=None)
    except (Quarantined, BacklogFull) as exc:
        print(
            json.dumps(
                {
                    "level": "error",
                    "source": source,
                    "operation": mode,
                    "reason": type(exc).__name__,
                    "action": "inspect incident queue",
                }
            ),
            file=sys.stderr,
        )
        return QUARANTINE_EXIT
    except Exception:
        print("Cirra incident could not be recorded or delivered", file=sys.stderr)
        return 1
    return 0
