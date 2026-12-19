"""Operator client for reviewed session audits on the managed Linux primary.

Run from a trusted checkout after verifying both operator SSH aliases. Review
runs outside the worker, without the service credentials. The native import
operator alone holds the publication lease and changes authoritative state.
"""

import argparse
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LINUX = "lugos-host"
MAC = "intelmac"
HOME = "/srv/lugos/services/cirra"
RUNTIME = HOME + "/ha-current"
STATE = "/srv/lugos/state/cirra-ha/current"
CONFIG = HOME + "/ha-config/service.yaml"
INBOX = HOME + "/session-reports"
PYTHON = RUNTIME + "/.venv/bin/python"
SCRIPT = RUNTIME + "/scripts/session-audit-inbox.py"
ROLE = ["sudo", "-n", "-u", "cirra-ha", PYTHON, "-IB"]
BINDING = ["--state-dir", STATE, "--service-config", CONFIG]
SSH = [
    "ssh",
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "ConnectTimeout=10",
]


def require(value, message):
    if not value:
        raise RuntimeError(message)


def run(command, data=b"", timeout=150):
    result = subprocess.run(command, input=data, capture_output=True, timeout=timeout)
    require(not result.returncode, "Command failed. Inspect the private service logs.")
    return json.loads(result.stdout)


def remote(argv, data=b""):
    return run([*SSH, LINUX, shlex.join(argv)], data)


def inbox(*args, data=b""):
    return remote([*ROLE, SCRIPT, *BINDING, "--inbox", INBOX, *args], data)


def worker(host, action):
    result = run([sys.executable, str(HERE / "deploy-ha.py"), action, "--host", host], timeout=1550)
    if action == "probe":
        require(
            result["healthy"] and result["ingress"]["ready"] and result["worker_active"],
            f"{host} needs a healthy receiver and running worker",
        )
    else:
        require(
            result["worker"] == ("started" if action == "worker-start" else "paused"),
            f"Unconfirmed {host} {action}",
        )


HEARTBEAT = """
import json, os, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path
linux = len(sys.argv) == 2
state = Path(sys.argv[1]) if linux else Path.home()/'.local/share/cirra-standby/state/current'
started = datetime.now(timezone.utc)
deadline = time.monotonic() + 90
while time.monotonic() < deadline:
    try:
        status = json.loads((state/'worker-status.json').read_bytes())
        stamp = datetime.fromisoformat(status['heartbeat_at'])
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        pid = status['pid']
        if type(pid) is int and pid > 1 and 0 <= age <= 90:
            os.kill(pid, 0)
            if linux and status['state'] == 'running' and status.get('invocation_id'):
                unit = subprocess.check_output(
                    ['systemctl', 'show', 'cirra-ha-worker.service', '-p', 'ActiveState',
                     '-p', 'InvocationID'], text=True, timeout=5)
                props = dict(line.split('=', 1) for line in unit.splitlines())
                if (props['ActiveState'] == 'active'
                        and props['InvocationID'] == status['invocation_id']):
                    break
            if not linux and status['state'] == 'standby' and stamp >= started:
                break
    except (FileNotFoundError, ProcessLookupError, subprocess.SubprocessError):
        pass
    time.sleep(1)
else:
    sys.exit(1)
print(json.dumps(True))
"""


def restart(host):
    worker(host, "worker-start")
    command = (
        shlex.join([*ROLE, "-", STATE])
        if host == LINUX
        else 'exec "$HOME/.local/share/cirra-standby/ha-current/.venv/bin/python" -IB -'
    )
    require(
        run([*SSH, host, command], HEARTBEAT.encode(), timeout=120) is True,
        f"{host} worker heartbeat did not confirm its expected role",
    )


# Readiness checks run before both workers are paused. The command below
# repeats authority, policy, report identity and digest checks under the lease.
PREFLIGHT = """
import json, sys
from pathlib import Path
from datetime import datetime, timezone
from cirra.job_queue import Queue
p=Path(sys.argv[1]).resolve(strict=True)
def read(name):
    return json.loads((p/name).read_bytes())
a=read('data-authority.json')
b=read('data-backup.json')
age=(datetime.now(timezone.utc)-datetime.fromisoformat(b['captured_at'])).total_seconds()
jobs,bad=Queue(p).scan()
print(json.dumps(not bad and all(j['state'] in ('done','skipped','attention') for j in jobs)
    and a['target'] is None and a['epoch']==b['epoch'] and a['host']==b['host']
    and 0 <= age < 86400))
"""

IMPORT = """
import json, runpy, subprocess, sys
from cirra.service_config import load_service
home, state, config, inbox, script, attempt, expected = sys.argv[1:]
status=subprocess.run(['systemctl','is-active','cirra-ha-worker.service'],
                      timeout=10, capture_output=True, text=True)
if status.stdout.strip()!='inactive':
    sys.exit(1)
args=['--state-dir',state,'--service-config',config]
# No credential environment is passed to Git or the inbox subprocess.
verifier=subprocess.run([sys.executable,'-IB',script,*args,'--inbox',inbox,'verify',attempt,expected],
    stdin=subprocess.DEVNULL,capture_output=True,check=True,timeout=90,env={'PATH':'/usr/bin:/bin'})
path=json.loads(verifier.stdout)['path']
operator=runpy.run_path(home+'/ha-current/scripts/import-coordinated-audit.py')
binding=runpy.run_path(home+'/ha-launch/run-candidate.py')
def credential(name):
    if name == 'CIRRA_ROUTING_KEY':
        return binding['load_routing_key']('worker',check=True)
    return None
try:
    result=operator['import_coordinated'](load_service(config),state,attempt,path,expected,credential)
except operator['CommittedUnconfirmed'] as exc:
    result=exc.receipt
print(json.dumps(result))
"""


def checkpoint(attempt, expected):
    args = [
        "sudo",
        "-n",
        "systemd-run",
        "--quiet",
        "--collect",
        "--wait",
        "--pipe",
        "--unit=cirra-ha-check-worker.service",
    ]
    for prop in (
        "User=cirra-ha",
        "Group=cirra-ha",
        f"Environment=HOME={HOME}/service-home",
        "ProtectSystem=strict",
        "ProtectHome=true",
        "PrivateTmp=true",
        "NoNewPrivileges=true",
        "UMask=0077",
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
        "ReadWritePaths=/srv/lugos/state/cirra-ha",
        "LoadCredentialEncrypted=cirra-routing-key:/etc/credstore.encrypted/cirra-routing-key",
    ):
        args.extend(["-p", prop])
    for _ in range(2):
        r = remote(
            [*args, PYTHON, "-IB", "-", HOME, STATE, CONFIG, INBOX, SCRIPT, attempt, expected],
            IMPORT.encode(),
        )
        require(
            r["attempt_id"] == attempt and r["report_digest"] == expected,
            "Receipt does not match the accepted report",
        )
        if r["state"] == "complete" and r["authority_checkpointed"]:
            return r
        require(r["state"] == "committed_unconfirmed", "Import refused")
        # Immutable replay. A new operator process rechecks the current authority.
        time.sleep(2)
    raise RuntimeError(
        "Checkpoint is unconfirmed. Reconcile the identical digest on the authority."
    )


READBACK = """
import json,sys
from pathlib import Path
from cirra import audits
from cirra.store import Store
from cirra.domain import digest
from cirra.job_queue import AuditQueue
state, attempt, expected, job_id = sys.argv[1:]
selector=Path(state)
p=selector.resolve(strict=True)
if not selector.is_symlink() or not (p/'audit-queue').is_dir():
    sys.exit(1)
s=Store(p,readonly=True)
queue=AuditQueue(p)
if job_id and (queue.directory/(job_id+'.json')).is_file():
    j=queue.read(job_id)
else:
    matches=[]
    for directory in (queue.directory,queue.directory/'archive'):
        jobs,bad=queue.scan(directory)
        if bad:
            sys.exit(1)
        matches.extend(row for row in jobs if row.get('attempt_id') == attempt
                       and (not job_id or row['id'] == job_id))
    (j,)=matches
a=audits.get(s,attempt)
if (j['attempt_id'] != attempt or j['audit_id'] != a['audit_id']
    or j['cancel_requested'] or j.get('superseded_by') is not None
    or j['state'] not in ('awaiting_import','awaiting_baseline','awaiting_publication',
                          'attention','done')
    or j['identity']!=json.loads(a['identity_json']) or j['scope']!=a['scope'] or
    a['state']!='complete' or digest(json.loads(a['report_json']))!=a['report_digest'] or
    a['report_digest'] != expected):
    sys.exit(1)
pub=j.get('result',{}).get('publication',{})
if j['state']=='done':
    if a['tier']=='pr':
        receipt=json.loads((p/'audit-publication'/(a['audit_id']+'.json')).read_bytes())
        if (receipt['state']!='published' or receipt['attempt_id']!=attempt or
            receipt['audit_id']!=a['audit_id'] or not receipt.get('native_id')
            or receipt['native_id']!=pub['native_id'] or receipt['conclusion']!=pub['conclusion']):
            sys.exit(1)
    elif pub['state']!='not_published':
        sys.exit(1)
latest=None
if a['tier']=='full' and j['scope']=='repository':
    latest=audits.latest_full(s,a['repository_key'])['attempt_id']==attempt
if selector.resolve(strict=True)!=p:
    sys.exit(1)
print(json.dumps(dict(state=j['state'],head=a['head'],native_id=pub.get('native_id'),
                      conclusion=pub.get('conclusion'),audit_id=a['audit_id'],digest=expected,
                      current_baseline=latest,attempt_id=attempt,job_id=j['id'])))
"""


def validate_identity(attempt, expected):
    require(
        re.fullmatch("[0-9a-f]{32}", attempt) and re.fullmatch("[0-9a-f]{64}", expected),
        "Use the original attempt and accepted report digest",
    )


def status(attempt, expected, job_id=""):
    """A completed worker may already have removed the checkout and archived the job."""
    validate_identity(attempt, expected)
    return remote([*ROLE, "-", STATE, attempt, expected, job_id], READBACK.encode())


def settled(receipt):
    require(receipt["state"] == "done", "Import committed. Check publication separately.")
    require(receipt.get("current_baseline") is not False, "A newer repository baseline is active")
    return receipt


def settle(attempt, expected):
    validate_identity(attempt, expected)
    matches = [r for r in inbox("list") if r["attempt_id"] == attempt]
    if not matches:
        return settled(status(attempt, expected))
    (row,) = matches
    accepted = inbox("verify", attempt, expected)
    require(
        accepted["digest"] == expected and accepted["attempt_id"] == attempt, "Acceptance mismatch"
    )
    for host in (LINUX, MAC):
        worker(host, "probe")
    require(
        remote([*ROLE, "-", STATE], PREFLIGHT.encode()) is True,
        "Wait for idle review queue and fresh authoritative backup",
    )
    # Always attempt both restarts, even when a remote stop lost its response.
    try:
        worker(MAC, "worker-stop")
        try:
            worker(LINUX, "worker-stop")
            checkpoint(attempt, expected)
        finally:
            restart(LINUX)
    finally:
        restart(MAC)
    for host in (LINUX, MAC):
        worker(host, "probe")
    for _ in range(30):
        receipt = status(attempt, expected, row["job_id"])
        if receipt["state"] != "awaiting_import":
            return settled(receipt)
        time.sleep(2)
    raise RuntimeError(
        "Import committed. Worker settlement is unconfirmed, inspect the original job."
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("list", "summary"):
        sub.add_parser(name)
    for name in ("packet", "stage", "verify", "settle", "status"):
        cmd = sub.add_parser(name)
        cmd.add_argument("attempt")
        if name in ("verify", "settle", "status"):
            cmd.add_argument("digest")
    args = p.parse_args()
    if args.command == "settle":
        result = settle(args.attempt, args.digest)
    elif args.command == "status":
        result = status(args.attempt, args.digest)
    elif args.command in ("list", "summary"):
        result = inbox(args.command)
    elif args.command == "stage":
        data = sys.stdin.buffer.read(16 * 1024**2 + 1)
        require(0 < len(data) <= 16 * 1024**2, "Expected one bounded JSON envelope on stdin")
        result = inbox("stage", args.attempt, data=data)
    elif args.command == "verify":
        result = inbox("verify", args.attempt, args.digest)
    else:
        result = inbox("packet", args.attempt)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
