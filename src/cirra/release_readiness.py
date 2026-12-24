"""Read-only readiness evidence for the Continue Cirra remaining work schedule."""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

from cirra.incident_state import save
from cirra.locking import change_lock

SCHEDULE = "continue-cirra-s-remaining-work-run-whats-left-go-in-the-cirra-project-checkou"
BINDINGS_OK = "bindings-ok/dispatch-unverified"
LEGACY = "blocked/runtime-credential"
UNIT = "cirra-ha-check-worker.service"
BASE = "/srv/lugos/services/cirra"
CONFIG = f"{BASE}/ha-launch/worker.check.json"
WORKER_MANIFEST = f"{BASE}/ha-launch/worker.manifest.json"
WORKER_BINDINGS = {
    "CIRRA_GITHUB_READER_TOKEN",
    "CIRRA_GITHUB_APP_PRIVATE_KEY_PEM",
    "CIRRA_WITNESS_KEY",
}
DB = Path.home() / ".codex" / "sqlite" / "codex.db"
QUIET = "Cirra scheduled check unchanged."
WORK = re.compile(r"(?:completed|decision|blocked)/[A-Za-z0-9._@-]{1,100}")
CODES = {
    BINDINGS_OK,
    LEGACY,
    "blocked/bindings",
    "blocked/routing",
    "blocked/role-or-routing",
    "check-error/transport",
    "check-error/config",
    "check-error/busy",
    "check-error/runtime",
    "check-error/output",
}


def native_command():
    props = [
        "User=cirra-ha",
        "Group=cirra-ha",
        f"WorkingDirectory={BASE}/ha-current",
        f"Environment=HOME={BASE}/worker-home",
        "Environment=GLAS_DB=/tmp/cirra-preflight-metadata.sqlite3",
        "Environment=PYTHONDONTWRITEBYTECODE=1",
        "ProtectSystem=strict",
        "ProtectHome=true",
        "PrivateTmp=true",
        "TemporaryFileSystem=/tmp:rw,nosuid,nodev,mode=1777",
        "NoNewPrivileges=true",
        "UMask=0077",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "RuntimeMaxSec=60",
        "LoadCredentialEncrypted=glas-bws-token:/etc/credstore.encrypted/glas-lugos-host-runtime",
        "LoadCredentialEncrypted=cirra-routing-key:/etc/credstore.encrypted/cirra-routing-key",
        "ReadOnlyPaths=/srv/lugos/state/cirra-ha",
    ]
    return [
        "systemd-run",
        "--quiet",
        "--collect",
        "--wait",
        "--pipe",
        "--unit=" + UNIT,
        *(v for prop in props for v in ("-p", prop)),
        "/usr/bin/python3",
        "-I",
        "-B",
        "/srv/lugos/runtimes/glas/host-runtime.py",
        CONFIG,
    ]


def native_probe(*, read=Path.read_bytes, run=subprocess.run):
    try:
        config = json.loads(read(Path(CONFIG)))
        if (
            config.get("command")
            != [
                f"{BASE}/ha-current/.venv/bin/python",
                "-I",
                "-B",
                f"{BASE}/ha-launch/run-candidate.py",
                "worker",
                "--check",
            ]
            or config.get("manifest") != WORKER_MANIFEST
        ):
            return "check-error/config"
        # Pin the GitHub-only role independently of the deployed launcher's count.
        manifest = json.loads(read(Path(WORKER_MANIFEST)))
        refs = manifest.get("secrets") if isinstance(manifest, dict) else None
        if (
            not isinstance(refs, list)
            or len(refs) != len(WORKER_BINDINGS)
            or any(not isinstance(row, dict) or not isinstance(row.get("env"), str) for row in refs)
            or {row["env"] for row in refs} != WORKER_BINDINGS
        ):
            return "blocked/bindings"
        status = run(
            ["systemctl", "show", UNIT, "-p", "LoadState", "--value"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        if status.stdout.strip() != b"not-found":
            return "check-error/busy"
        check = run(
            native_command(), stdin=subprocess.DEVNULL, capture_output=True, timeout=75, check=False
        )
        if check.returncode:
            # Classify only known native binding failures. Never return runner output.
            raw = (check.stderr + check.stdout)[-8192:].lower()
            if b"cirra candidate could not load its role or routing credential." in raw:
                return "blocked/role-or-routing"
            if b"missing" in raw and (b"role binding" in raw or b"role credential" in raw):
                return "blocked/bindings"
            return "check-error/runtime"
        evidence = json.loads(check.stdout)
        if evidence["role"] != "worker" or evidence["archived_python"] is not True:
            return "check-error/output"
        if (
            type(evidence["role_binding_count"]) is not int
            or evidence["role_binding_count"] != len(WORKER_BINDINGS)
            or evidence["bootstrap_absent"] is not True
        ):
            return "blocked/bindings"
        if evidence["routing_ready"] is not True:
            return "blocked/routing"
        return BINDINGS_OK
    except (OSError, subprocess.TimeoutExpired):
        return "check-error/runtime"
    except (ValueError, TypeError, KeyError):
        return "check-error/output"


def remote_probe():
    try:
        p = subprocess.run(
            [
                "ssh",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=8",
                "-o",
                "StrictHostKeyChecking=yes",
                "lugos-host",
                "sudo -n /usr/bin/python3 -I -B /usr/local/libexec/cirra-ha/incident.pyz preflight",
            ],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        value = p.stdout.strip()
        return value if p.returncode == 0 and value in CODES else "check-error/transport"
    except (OSError, subprocess.TimeoutExpired):
        return "check-error/transport"


def schedule_workspace(thread, db=DB):
    if not isinstance(thread, str) or not re.fullmatch("[A-Za-z0-9-]{1,100}", thread):
        return None
    try:
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1) as conn:
            row = conn.execute(
                "SELECT source_cwd FROM automation_runs WHERE thread_id=? AND automation_id=?",
                (thread, SCHEDULE),
            ).fetchone()
            if row and isinstance(row[0], str) and Path(row[0]).is_absolute():
                return Path(row[0]).resolve()
    except sqlite3.Error:
        pass
    return None


def evaluate(path, probe, work="", *, thread=""):
    if work and not WORK.fullmatch(work):
        raise ValueError("invalid durable work reference")
    path.parent.mkdir(parents=True, exist_ok=True)
    with change_lock(path.parent / "locks", SCHEDULE, 120):
        code = probe()
        if code not in CODES:
            code = "check-error/output"
        try:
            old = json.loads(path.read_bytes())
            if (
                old["current"] not in CODES
                or not isinstance(old["work"], str)
                or not isinstance(old["previous_work"], str)
                or type(old["changed"]) is not bool
                or not isinstance(old["thread"], str)
                or old["previous"] not in CODES | {"check-error/invalid-checkpoint"}
            ):
                raise ValueError("invalid checkpoint")
            previous = old["current"]
        except FileNotFoundError:
            old, previous = {}, LEGACY
        except (KeyError, OSError, TypeError, ValueError):
            old, previous = {}, "check-error/invalid-checkpoint"
        # A completed work item does not become new work again on the next idle run.
        work = work or old.get("work", "")
        previous_work = old.get("work", "")
        if thread and old.get("thread") == thread:
            previous, previous_work = old["previous"], old["previous_work"]
        changed = not old or (previous, previous_work) != (code, work)
        data = {
            "previous": previous,
            "current": code,
            "previous_work": previous_work,
            "work": work,
            "changed": changed,
            "thread": thread,
            "receipt": uuid.uuid4().hex,
        }
        save(path, data)
        return data


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", default="")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args(argv)
    if args.check_only:
        print(remote_probe())
        return 0
    thread = os.environ.get("CODEX_THREAD_ID", "")
    workspace = schedule_workspace(thread)
    if workspace != Path.cwd().resolve():
        print("Schedule identity could not be verified.", file=sys.stderr)
        return 1
    state = evaluate(
        workspace / ".cirra/release-readiness.json", remote_probe, args.work, thread=thread
    )
    if not state["changed"] and state["current"] == BINDINGS_OK:
        print(QUIET)
    else:
        print(
            json.dumps(
                {k: state[k] for k in ("previous", "current", "previous_work", "work", "changed")}
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
