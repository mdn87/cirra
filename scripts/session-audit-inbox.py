"""List session work and stage independently accepted reports. Never import or run a worker."""

import argparse
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from cirra import audits
from cirra.audit_worker import repository_of, route_for
from cirra.domain import CirraError, canonical, digest
from cirra.job_queue import ACTIVE_AUDIT, AuditQueue
from cirra.publish import sync_directory
from cirra.reviewer import unique_object
from cirra.service_config import load_service
from cirra.store import Store
from cirra.vendor.production_audit.scripts import validate_report

HEX = re.compile("[0-9a-f]{64}")
MAX_MD = 4 * 1024 * 1024
MAX_INPUT = audits.MAX_REPORT_BYTES + 2 * MAX_MD + 65536
ATTEMPT_BATCH = 256


class Refusal(CirraError):
    """Only fixed, non-sensitive operator diagnoses are printed."""


def require(condition, message):
    if not condition:
        raise Refusal(message)


def safe(path, *, private=False, folder=False):
    mode = path.lstat()
    require(
        path.resolve(strict=True) == path
        and (stat.S_ISDIR(mode.st_mode) if folder else stat.S_ISREG(mode.st_mode)),
        "invalid path",
    )
    if private and os.name == "posix":
        require(mode.st_uid == os.geteuid() and not mode.st_mode & 0o077, "inbox must be private")
    return path


def read(path, limit, private=True):
    with safe(path, private=private).open("rb") as stream:
        raw = stream.read(limit + 1)
    require(len(raw) <= limit, "file too large")
    return raw.decode("utf-8")


def parse(raw):
    return json.loads(raw, object_pairs_hook=unique_object)


def waiting_rows(store, jobs):
    """Read only binding metadata, never saved report bodies, with one connection."""
    with store.connection() as connection:
        for start in range(0, len(jobs), ATTEMPT_BATCH):
            batch = jobs[start : start + ATTEMPT_BATCH]
            keys = [job["attempt_id"] for job in batch]
            params = ",".join("?" for _ in keys)
            rows = connection.execute(
                "SELECT attempt_id, audit_id, repository_key, tier, head, scope, state, "
                f"identity_json, report_digest FROM audits WHERE attempt_id IN ({params})",
                keys,
            )
            by_id = {row["attempt_id"]: row for row in rows}
            for job in batch:
                require(job["attempt_id"] in by_id, "missing audit attempt")
                yield job, by_id[job["attempt_id"]]


def scan(state):
    safe(state / "cirra.sqlite3")
    safe(state / "audit-queue", folder=True)  # AuditQueue would create a missing directory.
    jobs, bad = AuditQueue(state).scan()
    require(not bad, "unreadable audit jobs")
    return jobs


def summary(state):
    jobs = scan(state)
    active = [j for j in jobs if j["state"] in ACTIVE_AUDIT]
    today = datetime.now(UTC).date().isoformat()
    return dict(
        active=dict(Counter(j["state"] for j in active)),
        oldest_active=min((j["accepted_at"] for j in active), default=None),
        admitted_today=sum(j.get("admitted_on") == today for j in jobs),
        recent_errors=dict(
            Counter(j["state"] for j in jobs if j["state"] in ("attention", "failed"))
        ),
    )


def pending(state, config):
    jobs = scan(state)
    store = Store(state, readonly=True)
    waiting = []
    for job in jobs:
        if job["state"] != "awaiting_import":
            continue
        # A replacement can be recorded before the worker settles its predecessor.
        successor = job.get("superseded_by")
        require(successor is None or re.fullmatch("[a-f0-9]{32}", successor), "invalid successor")
        if job["cancel_requested"] or successor is not None:
            continue
        require(job.get("attempt_id"), "missing waiting attempt")
        waiting.append(job)
    for job, row in waiting_rows(store, waiting):
        attempt = job["attempt_id"]
        identity = job["identity"]
        name = job["context"].get("route")
        route = route_for(config.routes, name, identity)
        require(
            route
            and (not name or name == route.name)
            and route.policy.audit
            and route.policy.audit.runner_kind == "session",
            "no matching session route",
        )
        expected = audits.audit_identity(
            route.policy.audit,
            job["tier"],
            repository_of(route),
            identity["head"],
            identity["base"],
        )
        key = audits.repository_key(expected["repository"])
        require(
            identity == expected == parse(row["identity_json"])
            and digest(identity) == job["audit_id"] == row["audit_id"]
            and digest([key, job["scope"], job["tier"]]) == job["work_key"]
            and key == row["repository_key"]
            and job["scope"] == row["scope"]
            and job["tier"] == row["tier"]
            and row["head"] == identity["head"]
            and attempt == row["attempt_id"]
            and row["state"] in ("prepared", "complete"),
            "job, policy or attempt mismatch",
        )
        yield (
            dict(
                attempt_id=attempt,
                audit_id=row["audit_id"],
                job_id=job["id"],
                scope=row["scope"],
                tier=row["tier"],
                head=row["head"],
                base=identity["base"],
                state=row["state"],
            ),
            row["report_digest"],
        )


def binding(state, item):
    attempt = item["attempt_id"]
    packet = parse(
        read(state / "audit-packets" / f"{attempt}.json", audits.MAX_REPORT_BYTES, False)
    )
    pinned = packet.pop("packet_digest")
    repo = packet["repository"]
    skill = audits.vendored_identity()
    require(
        digest(packet) == pinned
        and packet["protocol"] == audits.PROTOCOL
        and packet["schema_version"] == 1
        and packet["attempt_id"] == attempt
        and packet["audit_id"] == item["audit_id"]
        and packet["tier"] == item["tier"]
        and packet["skill"]
        == dict(
            name="production-audit",
            version=skill["skill_version"],
            catalog_digest=skill["catalog_digest"],
        )
        and repo["head"] == item["head"]
        and repo["base"] == item["base"]
        and isinstance(repo["path"], str)
        and repo["path"],
        "packet mismatch",
    )
    packet["packet_digest"] = pinned
    checkout = safe(state / "audit-attempts" / attempt / "checkout", folder=True)
    require(
        audits.resolve(checkout, "HEAD") == item["head"]
        and (not item["base"] or audits.resolve(checkout, item["base"]) == item["base"]),
        "checkout mismatch",
    )
    return packet, checkout


def encode(payload, packet, checkout, expected):
    require(set(payload) == {"report", "markdown", "acceptance"}, "invalid stage envelope")
    report, markdown, acceptance = (payload[k] for k in ("report", "markdown", "acceptance"))
    require(
        set(acceptance) == {"reviewer", "digest", "verdict", "evidence"}
        and all(isinstance(v, str) and v.strip() for v in acceptance.values())
        and acceptance["verdict"] == "accept"
        and acceptance["digest"] == expected == digest(report)
        and len(canonical(acceptance)) <= 16384,
        "missing or mismatched acceptance",
    )
    data = canonical(report) + "\n"
    require(
        len(data) <= audits.MAX_REPORT_BYTES
        and isinstance(markdown, str)
        and markdown.strip()
        and len(markdown.encode()) <= MAX_MD,
        "invalid report size",
    )
    repo = report["repository"]
    require(
        report["tier"] == packet["tier"]
        and report["skill_version"] == packet["skill"]["version"]
        and repo["path"] in (packet["repository"]["path"], str(checkout))
        and all(repo.get(k) == packet["repository"][k] for k in ("head", "base")),
        "report does not match packet",
    )
    require(not validate_report.validate(report, checkout), "native report validation failed")
    when = datetime.fromisoformat(report["generated_at"].replace("Z", "+00:00"))
    stamp = (when.astimezone(UTC) if when.tzinfo else when).strftime("%Y%m%d-%H%M%S")
    stem = f"production-audit-{packet['tier']}-{stamp}"
    receipt = dict(
        acceptance=acceptance,
        packet_digest=packet["packet_digest"],
        markdown_digest=digest(markdown),
    )
    return {
        stem + ".json": data,
        stem + ".md": markdown,
        f"acceptance-{digest(receipt)}.json": canonical(receipt) + "\n",
    }


def stage(inbox, parent, destination, files, report):
    parent.mkdir(mode=0o700, exist_ok=True)
    sync_directory(inbox)
    safe(parent, private=True, folder=True)
    if destination.exists():
        return  # Idempotence requires the same receipt, Markdown and report below.
    with tempfile.TemporaryDirectory(dir=inbox) as temp:
        work = Path(temp)
        for name, data in files.items():
            with os.fdopen(
                os.open(
                    work / name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                    0o600,
                ),
                "wb",
            ) as stream:
                stream.write(data.encode())
                stream.flush()
                os.fsync(stream.fileno())
        require(
            not validate_report.file_problems(work / next(iter(files)), report),
            "invalid report filename or missing companion",
        )
        sync_directory(work)
        work.rename(destination)
        sync_directory(parent)


def execute(args):
    selector = args.state_dir.absolute()
    state = selector.resolve(strict=True)
    inbox = safe(args.inbox.absolute(), private=True, folder=True)
    require(
        selector.is_symlink()
        and HEX.fullmatch(state.name)
        and state == selector.with_name(selector.name + ".restores") / state.name
        and not inbox.is_relative_to(state.parent),
        "invalid managed state or inbox",
    )
    if args.command == "summary":
        result = summary(state)
        require(selector.resolve(strict=True) == state, "selector changed")
        return result
    rows = list(pending(state, load_service(args.service_config)))
    require(selector.resolve(strict=True) == state, "selector changed")
    if args.command == "list":
        for item, saved in rows:
            # Hints for interrupted reviews. Only verify can authenticate the
            # contents against the packet, receipt and independent decision.
            parent = inbox / item["attempt_id"]
            staged = []
            if parent.exists():
                safe(parent, private=True, folder=True)
                for candidate in parent.iterdir():
                    if HEX.fullmatch(candidate.name) and (saved is None or saved == candidate.name):
                        safe(candidate, private=True, folder=True)
                        staged.append(candidate.name)
            item["staged_digests"] = sorted(staged)
        require(selector.resolve(strict=True) == state, "selector changed")
        return [item for item, _ in rows]
    matches = [(item, saved) for item, saved in rows if item["attempt_id"] == args.attempt]
    require(len(matches) == 1, "expected one waiting attempt")
    item, saved = matches[0]
    packet, checkout = binding(state, item)
    if args.command == "packet":
        require(selector.resolve(strict=True) == state, "selector changed")
        return packet
    parent = inbox / args.attempt
    if args.command == "stage":
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        require(len(raw) <= MAX_INPUT, "stage input too large")
        payload = parse(raw)
        expected = payload["acceptance"]["digest"]
    else:
        expected = args.digest
    require(
        HEX.fullmatch(expected) and (item["state"] == "prepared" or expected == saved),
        "unexpected report digest",
    )
    dest = parent / expected
    if args.command == "verify":
        safe(parent, private=True, folder=True)
        safe(dest, private=True, folder=True)
        (report,) = dest.glob("production-audit-*.json")
        (receipt,) = dest.glob("acceptance-*.json")
        payload = dict(
            report=parse(read(report, audits.MAX_REPORT_BYTES)),
            markdown=read(report.with_suffix(".md"), MAX_MD),
            acceptance=parse(read(receipt, 65536))["acceptance"],
        )
    files = encode(payload, packet, checkout, expected)
    require(selector.resolve(strict=True) == state, "selector changed")
    if args.command == "stage":
        stage(inbox, parent, dest, files, payload["report"])
    safe(dest, private=True, folder=True)
    path = dest / next(iter(files))
    require(
        set(files) == {p.name for p in dest.iterdir()}
        and all(read(dest / name, len(data.encode())) == data for name, data in files.items())
        and not validate_report.file_problems(path, payload["report"]),
        "staged files changed",
    )
    return dict(attempt_id=args.attempt, digest=expected, path=str(path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("--state-dir", "--service-config", "--inbox"):
        parser.add_argument(option, type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    commands.add_parser("summary")
    for action in ("packet", "stage", "verify"):
        sub = commands.add_parser(action)
        sub.add_argument("attempt")
        if action == "verify":
            sub.add_argument("digest")
    os.umask(0o077)
    try:
        print(canonical(execute(parser.parse_args())))
        return 0
    except Refusal as exc:
        print(f"Audit inbox refused request ({exc})", file=sys.stderr)
        return 1
    except (
        validate_report.GitError,
        CirraError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        sqlite3.Error,
        OverflowError,
        RecursionError,
    ):
        print("Audit inbox refused invalid job, binding or report", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
