"""Single-operator worker: fresh provider reads, isolated observation, review, publication."""

import json
import os
import random
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from cirra import provenance
from cirra.audit_worker import (
    AuditCheckPublisher,
    AuditPublication,
    AuditRunner,
    audit_once,
    default_branch_head,
    request_audits,
)
from cirra.config import PROVIDER_CREDENTIALS
from cirra.coordinator import review
from cirra.domain import (
    CirraError,
    ProviderAccessDenied,
    ProviderIdentityMismatch,
    ProviderRateLimited,
    ReadUnavailable,
    digest,
    require_github,
    utc_now,
)
from cirra.fixture import FixtureProvider
from cirra.github import GitHubClient, export_capture, native_id, record
from cirra.job_queue import AuditQueue, Queue, provider_retry_time
from cirra.locking import change_lock
from cirra.observer import NAME, ObserverCheck, load_observer, observe
from cirra.publish import (
    GitHubPublisher,
    github_app_token,
    publish,
    write_receipt,
)
from cirra.queue_format import activate
from cirra.quorum import QuorumUnavailable, current_owner
from cirra.report import export_report
from cirra.review_gate import RequiredReviewCheck, merge_revision
from cirra.store import Store

# Full-audit schedule checks read the default branch head, so they run once an
# hour; `schedule_days` and `max_age_days` decide whether a check queues work.
AUDIT_SCHEDULE_SECONDS = 3600
MAX_PREFLIGHT_FAILURES = 6
HEARTBEAT_INTERVAL_SECONDS = 30
OBSERVER_RETENTION_DAYS = 7
OBSERVER_PRUNE_INTERVAL_SECONDS = 86400
_HANDOFF_RELEASED = object()


@contextmanager
def using_reader(*, preflight=False):
    try:
        yield
    except (
        ProviderAccessDenied,
        ProviderIdentityMismatch,
        ProviderRateLimited,
        ReadUnavailable,
    ) as exc:
        exc.reader_refusal = True
        exc.before_execution = preflight
        raise


def is_open(route, change, reader):
    require_github(route.provider)
    client = GitHubClient(route.repository, token=reader)
    repo, _ = client.get()
    if native_id(record(repo).get("id")) != route.repository_id:
        raise ProviderIdentityMismatch("worker repository identity changed")
    item, _ = client.get(f"pulls/{change}")
    if (
        record(item).get("number") != change
        or native_id(record(record(item.get("base")).get("repo")).get("id")) != route.repository_id
    ):
        raise ProviderIdentityMismatch("worker received a different pull request identity")
    return item.get("state") == "open" and item.get("draft") is False


class Processor:
    def __init__(self, directory, credential, capture):
        self.directory, self.credential, self.capture = (
            Path(directory).resolve(),
            credential,
            capture,
        )

    def for_directory(self, directory):
        return type(self)(directory, self.credential, self.capture)

    def app_token(self, route):
        settings = route.publisher
        pem = self.credential(settings["private_key_env"])
        if not pem:
            raise CirraError("GitHub App private key GLAS binding is missing")
        return github_app_token(
            settings["app_id"],
            settings["installation_id"],
            pem,
            route.repository_id,
        )

    def __call__(self, route, hint):
        self.audit_requests = []
        result = self.process(route, hint)
        if self.audit_requests:
            result["audits"] = self.audit_requests
        return result

    def request_audits(self, route, change, data, reader):
        """Queue production audits for a captured change; never fails the review job."""
        if getattr(route.policy, "audit", None) is None:
            return []
        files = data["files"]
        paths = sorted(
            {item["path"] for item in files}
            | {item["old_path"] for item in files if item.get("old_path")}
        )
        try:
            return request_audits(
                self.directory,
                route,
                {"kind": "change", "changed_paths": paths},
                head=data["change"]["head_sha"],
                base=data["change"]["diff_base_sha"],
                change=change,
                default_head=lambda: default_branch_head(route, reader),
            )
        except (ProviderAccessDenied, ProviderRateLimited, ReadUnavailable) as exc:
            Queue(self.directory).defer_reader(route, exc)
            return [{"error": str(exc)}]
        except CirraError as exc:
            return [{"error": str(exc)}]

    def schedule_audits(self, routes, now=None):
        """Hourly full-audit schedule checks, starting with the first pass."""
        now = time.monotonic() if now is None else now
        schedule = self.__dict__.setdefault("audit_schedule", {})
        queue = Queue(self.directory)
        receipts = []
        for name, route in routes.items():
            due = schedule.get(name)
            if due is not None and now < due:
                continue
            if queue.cooldown(queue.reader_key(route)) > time.time():
                continue
            schedule[name] = now + AUDIT_SCHEDULE_SECONDS  # Also paces failing reads.
            self.audit_context = {"phase": "schedule", "route": name}
            try:
                reader = self.reader_credential(route)
                receipts += request_audits(
                    self.directory,
                    route,
                    {"kind": "schedule"},
                    default_head=lambda route=route, reader=reader: default_branch_head(
                        route, reader
                    ),
                )
            except (
                ProviderAccessDenied,
                ProviderRateLimited,
                ReadUnavailable,
                ProviderIdentityMismatch,
            ) as exc:
                if not isinstance(exc, ProviderIdentityMismatch):
                    queue.defer_reader(route, exc)
                refusal = {"route": name, "error": str(exc)}
                receipts.append(refusal)
                print(
                    json.dumps(
                        {
                            "operation": "schedule_audit",
                            "schedule_id": uuid.uuid4().hex,
                            "level": "warning",
                            **refusal,
                        }
                    ),
                    flush=True,
                )
        return receipts

    def audit(self, config):
        """Run one production-audit pass over routes whose policy has an audit block."""
        routes = {
            name: route
            for name, route in config.routes.items()
            if getattr(route.policy, "audit", None) is not None
        }
        if not routes:
            return None
        self.schedule_audits(routes)
        self.audit_context = {"phase": "queue"}
        store = Store(self.directory)
        runner = AuditRunner(
            self.directory,
            routes,
            self.credential,
            heartbeat=lambda: heartbeat(Queue(self.directory, config.max_jobs), audit_running=True),
        )
        publication = AuditPublication(
            self.directory,
            routes,
            lambda route: AuditCheckPublisher(
                route.repository, route.publisher["app_id"], self.app_token(route)
            ),
        )
        job = audit_once(
            AuditQueue(self.directory, store),
            store,
            min(route.policy.audit.max_audits_per_day for route in routes.values()),
            runner,
            on_complete=publication,
            on_job=lambda job: self.audit_context.update(
                job_id=job["id"],
                attempt_id=job.get("attempt_id"),
                route=job["context"].get("route"),
            ),
            # A delivery waiting in the review queue preempts a full audit, so the
            # worker can turn it into pr audit requests.
            interrupt=lambda: bool(Queue(self.directory).pending(config.routes)),
        )
        self.audit_context = {"phase": "checkout_maintenance"}
        runner.cleanup(
            store,
            on_attempt=lambda attempt, route: self.audit_context.update(
                attempt_id=attempt, route=route
            ),
        )
        return job

    def reader_credential(self, route):
        try:
            return self.credential(route.reader_env) if route.reader_env else None
        except CirraError as exc:
            refusal = ProviderAccessDenied("configured reader credential is unavailable")
            refusal.before_execution = True
            raise refusal from exc

    def process(self, route, hint):
        require_github(route.provider)
        reader = self.reader_credential(route)
        change = hint.get("change")
        branch = hint.get("branch")
        if not branch and (type(change) is not int or change < 1):
            raise CirraError("queued work is missing a valid change number")
        with using_reader(preflight=True):
            if branch:
                from cirra.reconcile import capture_branch

                data = capture_branch(route, branch, reader)
            else:
                if not is_open(route, change, reader):
                    return {"state": "skipped", "reason": "change is closed or a draft"}
                data = self.capture(
                    route.provider, route.repository, change, route.policy, token=reader
                )
            if data["change"]["repository_id"] != route.repository_id:
                raise ProviderIdentityMismatch(
                    "captured repository differs from the configured worker route"
                )
        if not branch:
            self.audit_requests = self.request_audits(route, change, data, reader)
        receipt_path, witness_key = None, None
        ci_result = None
        if route.observer:
            policy = load_observer(route.observer)
            expected = {
                "kind": "check_run",
                "source_id": str(route.publisher["app_id"]),
                "name": NAME,
                "definition_digest": policy["definition_digest"],
            }
            if expected not in route.policy.expected_checks:
                raise CirraError(
                    "review policy must pin the observer source, check name, and definition digest"
                )
            witness_key = self.credential(route.witness_env)

            def record_execution(path):
                nonlocal ci_result
                statement = json.loads(path.read_text())["statement"]
                ci_result = {
                    "route": route.name,
                    "repository": route.repository,
                    "change": change,
                    "head_sha": data["change"]["head_sha"],
                    "conclusion": statement["checks"][0]["check"]["raw_state"],
                    "receipt_path": str(path),
                    "observed_at": utc_now(),
                    "publication": "pending",
                    "branch": branch,
                }
                write_receipt(
                    self.directory / "ci" / f"{route.name}-{digest(change)}.json", ci_result
                )

            receipt_path = observe(
                data,
                policy,
                self.directory,
                witness_key,
                ObserverCheck(
                    route.repository, route.publisher["app_id"], lambda: self.app_token(route)
                ),
                token=reader,
                on_execution=record_execution,
            )
            if ci_result:
                ci_result["publication"] = "published"
                write_receipt(
                    self.directory / "ci" / f"{route.name}-{digest(change)}.json", ci_result
                )
            if branch or not getattr(route, "review_enabled", True):
                return {"state": "done", "ci": ci_result, "review": "disabled"}
            # Re-read the native check and its snapshot before attesting it.
            with using_reader():
                refreshed = self.capture(
                    route.provider,
                    route.repository,
                    change,
                    route.policy,
                    token=reader,
                    witness=receipt_path,
                    witness_key=witness_key,
                )
            if refreshed["change"] != data["change"]:
                raise CirraError("change moved during observation; refresh and retry")
            data = refreshed
        export_capture(data, self.directory)
        provider = FixtureProvider.from_data(data, route.policy)
        store = Store(self.directory)
        gate = None
        if (
            route.policy.merge_gate
            and data["collection"]["target_branch"] == route.policy.merge_gate.branch
        ):

            def gate_transport():
                return GitHubPublisher(
                    route.repository, route.publisher["app_id"], self.app_token(route)
                ).http

            def current_merge():
                with using_reader():
                    return merge_revision(
                        GitHubClient(route.repository, token=reader),
                        data["change"],
                        route.policy.merge_gate.branch,
                    )

            gate = RequiredReviewCheck(
                self.directory, route, data["change"], gate_transport, current_merge
            )
            gate.start()
        allowed_api_envs = {
            PROVIDER_CREDENTIALS[tier.kind]
            for tier in route.policy.reviewer_chain
            if tier.kind in PROVIDER_CREDENTIALS
        }

        if allowed_api_envs:

            def reviewer_credential(name):
                if name not in allowed_api_envs:
                    raise CirraError("unexpected reviewer credential reference")
                return self.credential(name)

            def check_ownership():
                owner = current_owner()
                if owner is not None:
                    owner.compare({}, {})

            report, reused = review(
                provider,
                route.policy,
                store,
                credential=reviewer_credential,
                ownership_check=check_ownership,
            )
        else:
            report, reused = review(provider, route.policy, store)
        export_report(report, self.directory)
        failed_review = report["review"]["outcome"] != "succeeded"
        if failed_review and not gate:
            return {
                "state": "attention",
                "run_id": report["run_id"],
                "reason": "review did not succeed; inspect the report before an explicit rereview",
                "ci": ci_result,
            }
        # A PR can close while tests/review run. It must still be open before a write.
        with using_reader():
            still_open = is_open(route, change, reader)
        if not still_open:
            return {
                "state": "skipped",
                "run_id": report["run_id"],
                "reason": "change closed during review",
            }

        def refresh():
            with using_reader():
                latest = self.capture(
                    route.provider, route.repository, change, route.policy, token=reader
                )
            if receipt_path:
                latest = provenance.apply(latest, receipt_path, witness_key)
            return FixtureProvider.from_data(latest, route.policy)

        if gate:
            receipt = gate.finish(store, report, refresh)
            result = {
                "state": "attention" if failed_review else "done",
                "run_id": report["run_id"],
                "reused": reused,
                "publication": receipt["state"],
                "native_id": receipt["native_id"],
                "review_gate": receipt,
                "ci": ci_result,
            }
            if failed_review:
                result["reason"] = (
                    "review did not succeed; inspect the report before an explicit rereview"
                )
            return result
        publisher = GitHubPublisher(
            route.repository, route.publisher["app_id"], self.app_token(route)
        )

        receipt = publish(store, route.policy, report["run_id"], refresh, publisher)
        return {
            "state": "done" if receipt["state"] == "published" else "attention",
            "run_id": report["run_id"],
            "reused": reused,
            "publication": receipt["state"],
            "native_id": receipt.get("native_id"),
            "ci": ci_result,
        }


def heartbeat(queue, **extra):
    # Liveness is the file's content and mtime; a history copy per poll would add
    # an fsync'd file every pass.
    write_receipt(
        queue.directory.parent / "worker-status.json",
        {
            "state": "running",
            "pid": os.getpid(),
            "max_jobs": queue.maximum,
            "invocation_id": os.environ.get("INVOCATION_ID"),
            "heartbeat_at": utc_now(),
            "daily_usage": queue.usage(),
            **extra,
        },
        history=False,
    )


class _HeartbeatPacer:
    def __init__(self, interval=HEARTBEAT_INTERVAL_SECONDS):
        self.interval = interval
        self._last_at = None
        self._last_key = None

    def emit(self, queue, *, force=False, **extra):
        key = (queue.directory.parent, tuple(sorted(extra.items())))
        now = time.monotonic()
        if (
            not force
            and self._last_at is not None
            and key == self._last_key
            and now - self._last_at < self.interval
        ):
            return False
        heartbeat(queue, **extra)
        self._last_at = now
        self._last_key = key
        return True

    def invalidate(self):
        self._last_at = None


def prune_cold_observer_evidence(state_dir, *, days=OBSERVER_RETENTION_DAYS, now=None):
    """Remove cold observer sandbox archives and Git objects, keeping receipts and witnesses."""
    from cirra.retention import cold_observer_artifacts

    root = Path(state_dir).resolve(strict=True)
    removed = 0
    for rel in cold_observer_artifacts(root, days=days, now=now):
        target = root / rel
        try:
            target.unlink()
            removed += 1
        except FileNotFoundError:
            continue
        parent = target.parent
        attempt_root = root / "observer" / rel.parts[1]
        while parent != attempt_root and parent.is_relative_to(attempt_root):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    return removed


def _retry_delay(config, failures, *, minimum=0):
    return min(
        max(config.retry_seconds, minimum) * 2 ** (failures - 1) * random.uniform(1, 1.25),
        getattr(config, "max_retry_seconds", 3600),
    )


def work_once(config, queue, process):
    from cirra.quorum import current_owner

    jobs = queue.pending(config.routes)
    if not jobs:
        return None
    job = jobs[0]
    route = config.routes.get(job["route"])
    shared_inbox = getattr(queue, "shared_inbox", None)
    if route is None or job["route_digest"] not in (
        route.digest,
        getattr(route, "intake_digest", None),
    ):
        job.update(state="attention", error="route or policy changed; inspect before requeuing")
    elif shared_inbox is not None and not shared_inbox.require_pending(current_owner(), job):
        job.update(
            state="skipped",
            result={"state": "skipped", "reason": "already settled by a previous publishing owner"},
        )
    elif job["attempts"] >= config.max_attempts:
        job.update(state="attention", error="retry limit reached; inspect the saved job")
    elif job.get("preflight_failures", 0) >= MAX_PREFLIGHT_FAILURES:
        job.update(state="attention", error="reader preflight limit reached; inspect the reader")
    else:
        branch_ci = bool(
            job["hint"].get("branch") in getattr(route, "branches", ())
            and getattr(route, "observer", None)
        )
        reservation = queue.begin_review(job, config.max_jobs_per_day, branch_ci=branch_ci)
        if reservation is None:
            return job if job["state"] == "attention" else None
        started = time.monotonic()
        job.update(
            state="running",
            attempts=job["attempts"] + 1,
            started_at=utc_now(),
            updated_at=utc_now(),
        )
        queue.save(job)
        # Only a proven transient refusal before work started continues the streak.
        previous_failures = job.get("preflight_failures", 0)
        job["preflight_failures"] = 0
        try:
            result = process(route, job["hint"])
            job.update(state=result["state"], result=result)
            job.pop("error", None)
        except QuorumUnavailable:
            raise  # Leave the durable running record for the next owner's recovery.
        except ProviderIdentityMismatch as exc:
            if getattr(exc, "before_execution", False):
                queue.return_unused_attempt(reservation)
                job["attempts"] -= 1
            job.update(state="attention", error=str(exc))
        except (ProviderAccessDenied, ProviderRateLimited, ReadUnavailable) as exc:
            preflight = getattr(exc, "before_execution", False)
            denied = isinstance(exc, ProviderAccessDenied)
            if preflight and not denied:
                failures = previous_failures + 1
                job["preflight_failures"] = failures
                delay = _retry_delay(
                    config, failures, minimum=60 if isinstance(exc, ReadUnavailable) else 0
                )
                until = max(time.time() + delay, getattr(exc, "retry_at", 0))
            else:
                until = provider_retry_time(exc, config.retry_seconds)
            queue.defer_route(
                route, until, reader=preflight or getattr(exc, "reader_refusal", False)
            )
            if preflight:
                queue.return_unused_attempt(reservation)
                job["attempts"] -= 1
            exhausted = job["preflight_failures"] >= MAX_PREFLIGHT_FAILURES
            stop = denied or exhausted or job["attempts"] >= config.max_attempts
            job.update(
                state="attention" if stop else "retry",
                not_before=until,
                error=f"reader preflight failed {MAX_PREFLIGHT_FAILURES} times: {exc}"
                if exhausted
                else str(exc),
            )
        except Exception as exc:  # A bad delivery cannot stop unrelated work.
            job.update(
                state="retry" if job["attempts"] < config.max_attempts else "attention",
                not_before=time.time() + _retry_delay(config, job["attempts"]),
                error=str(exc)
                if isinstance(exc, CirraError)
                else f"worker processing failed ({type(exc).__name__})",
            )
        job["attempt_seconds"] = round(time.monotonic() - started, 3)
    job["updated_at"] = utc_now()
    queue.save(job)
    return job


class _FailbackAdvertiser:
    """Keep a leased readiness record in quorum while preferred_node is in standby."""

    def __init__(self, quorum):
        self.quorum = quorum
        self.lease_id = None
        self.epoch = None
        self.next_keepalive = 0.0

    def clear(self):
        lease_id = self.lease_id
        self.lease_id = None
        self.epoch = None
        self.next_keepalive = 0.0
        if lease_id is not None and hasattr(self.quorum, "revoke"):
            try:
                self.quorum.revoke(lease_id)
            except QuorumUnavailable:
                pass

    def sleep_seconds(self, poll_seconds):
        if self.lease_id is None:
            return poll_seconds
        return min(poll_seconds, max(1.0, self.next_keepalive - time.monotonic()))

    @contextmanager
    def keeping_alive(self, *, interval=None):
        import threading

        from cirra.data_authority import FAILBACK_READY_TTL

        lease_id = self.lease_id
        if lease_id is None or not hasattr(self.quorum, "keepalive"):
            yield
            return
        wait_seconds = (
            max(5.0, FAILBACK_READY_TTL / 3.0) if interval is None else max(0.005, float(interval))
        )
        done = threading.Event()
        state = {"expired": False, "next_keepalive": self.next_keepalive}

        def renew():
            while not done.wait(wait_seconds):
                try:
                    ttl = self.quorum.keepalive(lease_id)
                except QuorumUnavailable:
                    state["expired"] = True
                    return
                if ttl <= 0:
                    state["expired"] = True
                    return
                state["next_keepalive"] = time.monotonic() + max(
                    5.0, min(ttl, FAILBACK_READY_TTL) / 3.0
                )

        thread = threading.Thread(target=renew, name="cirra-failback-keepalive", daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join(timeout=5)
            if state["expired"]:
                self.clear()
            else:
                self.next_keepalive = state["next_keepalive"]

    def tick(self, authority, state_root, selector=None):
        from cirra.data_authority import FAILBACK_READY, FAILBACK_READY_TTL, _stamp
        from cirra.domain import canonical

        if selector is not None and not selector.is_symlink():
            self.clear()
            return False
        disk = shutil.disk_usage(state_root)
        reserve = min(disk.total // 20, 1024**3)
        if disk.free < reserve:
            self.clear()
            return False
        target_epoch = authority.failback_target_epoch()
        if target_epoch is None:
            self.clear()
            return False
        now_mono = time.monotonic()
        if self.lease_id is not None and self.epoch == target_epoch:
            if now_mono < self.next_keepalive:
                return True
            if hasattr(self.quorum, "keepalive"):
                try:
                    ttl = self.quorum.keepalive(self.lease_id)
                except QuorumUnavailable:
                    self.clear()
                    return False
                if ttl > 0:
                    self.next_keepalive = now_mono + max(5.0, min(ttl, FAILBACK_READY_TTL) / 3.0)
                    return True
            self.clear()
        self.clear()
        if not hasattr(self.quorum, "lease"):
            return False
        lease_id = self.quorum.lease(ttl=FAILBACK_READY_TTL)
        record = {
            "host": authority.primary,
            "epoch": target_epoch,
            "ready_since": _stamp(),
        }
        existing = self.quorum.get(FAILBACK_READY)
        if not self.quorum.compare(
            {FAILBACK_READY: existing},
            {FAILBACK_READY: canonical(record)},
            leases={FAILBACK_READY: lease_id},
        ):
            try:
                if hasattr(self.quorum, "revoke"):
                    self.quorum.revoke(lease_id)
            except QuorumUnavailable:
                pass
            return False
        self.lease_id = lease_id
        self.epoch = target_epoch
        self.next_keepalive = now_mono + FAILBACK_READY_TTL / 3.0
        return True


def _archive_matches_authority(archive, current):
    """Skip pointless 850 MB re-extractions when donor.zip.receipt.json does not match quorum."""
    if current is None:
        return False
    metadata = archive.with_name(archive.name + ".receipt.json")
    try:
        receipt = json.loads(metadata.read_bytes())
    except FileNotFoundError:
        return True  # Manual archive without sidecar receipt.
    except (OSError, ValueError):
        return False
    if not isinstance(receipt, dict):
        return False
    if receipt.get("host") != current["host"] or receipt.get("epoch") != current["epoch"]:
        return False
    if current["target"] is not None:
        return receipt.get("tip") == current["tip"]
    return True


def _needs_standby_epoch_sync(selected, current):
    """Return True when standby state is from an older tenure/epoch than active quorum."""
    if current is None or current["target"] is not None:
        return False
    try:
        local = json.loads((selected / "data-authority.json").read_bytes())
    except (FileNotFoundError, OSError, ValueError):
        return True
    if not isinstance(local, dict):
        return True
    return local.get("host") != current["host"] or local.get("epoch") != current["epoch"]


def _receipt_mtime(archive):
    metadata = archive.with_name(archive.name + ".receipt.json")
    try:
        return metadata.stat().st_mtime_ns
    except OSError:
        return None


def run_worker(config, directory, process, *, once=False, stopped=None):
    import threading

    from cirra.coordination import connect
    from cirra.data_authority import DataAuthority
    from cirra.private_transfer import capture_pending, clear_handoff_backup_needed
    from cirra.quorum import OWNER_KEY, QuorumUnavailable
    from cirra.standby_install import install

    stopped = stopped or threading.Event()
    shared = connect(config, directory, getattr(process, "credential", None))
    if shared is None:
        return _work_as_owner(config, Queue(directory, config.max_jobs), process, once, stopped)
    selector = Path(directory).absolute()
    queue = shared.queue
    queue.shared_inbox = shared
    policy = shared.quorum.config
    authority = DataAuthority(shared)
    pacer = _HeartbeatPacer()
    advertiser = _FailbackAdvertiser(shared.quorum)
    next_restore = 0
    last_receipt_mtime = None
    if policy.recovery_archive is not None and not selector.is_symlink():
        raise CirraError("automatic private restore requires a managed state-directory symlink")
    if not once and policy.node != policy.preferred_node:
        stopped.wait(min(5, policy.lease_seconds / 3))
    try:
        while not stopped.is_set():
            try:
                selected = selector.resolve(strict=True)
                if selected != queue.directory.parent:
                    if not hasattr(process, "for_directory"):
                        raise CirraError(
                            "this processor cannot follow an installed private restore"
                        )
                    process = process.for_directory(selected)
                    shared = connect(config, selected, process.credential)
                    queue = shared.queue
                    queue.shared_inbox = shared
                    authority = DataAuthority(shared)
                    advertiser.quorum = shared.quorum
                shared.check()
                owner = None
                if shared.quorum.get(OWNER_KEY) is None:
                    if not authority.eligible():
                        if authority.should_abort_stale_handoff():
                            abort_owner = shared.quorum.acquire()
                            if abort_owner is not None:
                                pacer.invalidate()
                                with abort_owner.maintaining():
                                    with change_lock(queue.directory / "locks", "worker", 0):
                                        if selector.resolve(strict=True) == selected:
                                            clear_handoff_backup_needed(selected)
                                            authority.abort_failback_handoff(abort_owner)
                                            print(
                                                json.dumps(
                                                    {
                                                        "level": "warning",
                                                        "operation": "auto_failback",
                                                        "phase": "recovered_aborted_handoff",
                                                        "observed_at": utc_now(),
                                                    }
                                                ),
                                                flush=True,
                                            )
                                    outcome = _work_as_owner(
                                        config,
                                        queue,
                                        process,
                                        once,
                                        stopped,
                                        shared,
                                        abort_owner,
                                        authority,
                                        selector,
                                    )
                                    if outcome is not _HANDOFF_RELEASED:
                                        return outcome
                                pacer.invalidate()
                                stopped.wait(min(5, config.poll_seconds))
                                continue
                        if capture_pending(selected) and authority.can_recover_backup():
                            backup_owner = shared.quorum.acquire()
                            if backup_owner is not None:
                                with (
                                    backup_owner.maintaining(),
                                    change_lock(queue.directory / "locks", "worker", 0),
                                ):
                                    if selector.resolve(strict=True) == selected:
                                        authority.activate_backup(backup_owner)
                                        _capture_backup(config, selected, process, backup_owner)
                        if not once:
                            advertiser.tick(authority, selected, selector)
                        current_auth = authority._current(shared.quorum)
                        if policy.recovery_archive and authority.expected_donor() is not None:
                            receipt_mtime = _receipt_mtime(policy.recovery_archive)
                            if receipt_mtime != last_receipt_mtime:
                                last_receipt_mtime = receipt_mtime
                                next_restore = 0
                            if time.monotonic() >= next_restore and _archive_matches_authority(
                                policy.recovery_archive, current_auth
                            ):
                                next_restore = time.monotonic() + 30
                                try:
                                    with advertiser.keeping_alive():
                                        install(
                                            config,
                                            selector,
                                            process.credential,
                                            policy.recovery_archive,
                                        )
                                    if selector.resolve(strict=True) != selected:
                                        pacer.invalidate()
                                        continue
                                except (CirraError, OSError, ValueError) as exc:
                                    print(
                                        json.dumps(
                                            {
                                                "level": "warning",
                                                "operation": "install_private_restore",
                                                "type": type(exc).__name__,
                                                "observed_at": utc_now(),
                                            }
                                        ),
                                        flush=True,
                                    )
                        pacer.emit(queue, state="waiting_for_private_state")
                        if once:
                            raise QuorumUnavailable(
                                "this worker needs a verified current private state"
                            )
                        stopped.wait(advertiser.sleep_seconds(config.poll_seconds))
                        continue
                    owner = shared.quorum.acquire()
                if owner is not None:
                    advertiser.clear()
                    pacer.invalidate()
                    with owner.maintaining():
                        outcome = _work_as_owner(
                            config,
                            queue,
                            process,
                            once,
                            stopped,
                            shared,
                            owner,
                            authority,
                            selector,
                        )
                        if outcome is not _HANDOFF_RELEASED:
                            return outcome
                    pacer.invalidate()
                    stopped.wait(min(5, config.poll_seconds))
                    continue
                if once:
                    raise QuorumUnavailable("another worker owns this cluster")
                advertiser.tick(authority, selected, selector)
                current_auth = authority._current(shared.quorum)
                if (
                    policy.recovery_archive
                    and authority.expected_donor() is not None
                    and _needs_standby_epoch_sync(selected, current_auth)
                ):
                    receipt_mtime = _receipt_mtime(policy.recovery_archive)
                    if receipt_mtime is not None:
                        if receipt_mtime != last_receipt_mtime:
                            last_receipt_mtime = receipt_mtime
                            next_restore = 0
                        if time.monotonic() >= next_restore and _archive_matches_authority(
                            policy.recovery_archive, current_auth
                        ):
                            next_restore = time.monotonic() + 30
                            try:
                                with advertiser.keeping_alive():
                                    install(
                                        config,
                                        selector,
                                        process.credential,
                                        policy.recovery_archive,
                                    )
                                if selector.resolve(strict=True) != selected:
                                    pacer.invalidate()
                                    continue
                            except (CirraError, OSError, ValueError) as exc:
                                print(
                                    json.dumps(
                                        {
                                            "level": "warning",
                                            "operation": "install_private_restore",
                                            "type": type(exc).__name__,
                                            "observed_at": utc_now(),
                                        }
                                    ),
                                    flush=True,
                                )
                pacer.emit(queue, state="standby")
            except QuorumUnavailable:
                if once:
                    raise
                pacer.emit(queue, state="waiting_for_quorum")
            stopped.wait(advertiser.sleep_seconds(config.poll_seconds))
        return None
    finally:
        advertiser.clear()


def _capture_backup(config, directory, process, owner, *, allow_frozen=False):
    from cirra.private_transfer import capture_requested, configured_witness
    from cirra.quorum import QuorumUnavailable

    try:
        capture_requested(
            directory,
            owner,
            witness_key=lambda: configured_witness(config, process.credential),
            allow_frozen=allow_frozen,
        )
    except QuorumUnavailable:
        raise
    except (CirraError, OSError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "level": "error",
                    "operation": "capture_private_backup",
                    "type": type(exc).__name__,
                    "observed_at": utc_now(),
                }
            ),
            flush=True,
        )


def _perform_failback_handoff(config, queue, process, owner, authority, pacer, stopped):
    """Gracefully freeze, capture and verify the exact frozen tip off-host, then release."""
    from cirra.private_transfer import clear_handoff_backup_needed, mark_handoff_backup_needed

    root = queue.directory.parent
    handoff = authority.begin_failback_handoff(owner)
    mark_handoff_backup_needed(root, handoff)
    print(
        json.dumps(
            {
                "level": "info",
                "operation": "auto_failback",
                "phase": "frozen_waiting_backup",
                "deadline": handoff["deadline"],
                "observed_at": utc_now(),
            }
        ),
        flush=True,
    )
    try:
        while not stopped.is_set():
            owner.compare({}, {})
            pacer.emit(queue)
            _capture_backup(config, root, process, owner, allow_frozen=True)
            if authority.handoff_backup_complete():
                clear_handoff_backup_needed(root)
                authority.mark_failback_backup_ready(owner)
                print(
                    json.dumps(
                        {
                            "level": "info",
                            "operation": "auto_failback",
                            "phase": "released",
                            "observed_at": utc_now(),
                        }
                    ),
                    flush=True,
                )
                return _HANDOFF_RELEASED
            if authority.handoff_timed_out_or_target_gone(handoff):
                clear_handoff_backup_needed(root)
                authority.abort_failback_handoff(owner)
                print(
                    json.dumps(
                        {
                            "level": "warning",
                            "operation": "auto_failback",
                            "phase": "aborted",
                            "observed_at": utc_now(),
                        }
                    ),
                    flush=True,
                )
                return None
            stopped.wait(min(1.0, config.poll_seconds))
        return None
    finally:
        if stopped.is_set():
            clear_handoff_backup_needed(root)


def _work_as_owner(
    config, queue, process, once, stopped, shared=None, owner=None, authority=None, selector=None
):
    # The OS releases this lock after process death. An abandoned running job
    # resumes through the existing review/publisher recovery mechanisms.
    with change_lock(queue.directory / "locks", "worker", 0):
        if selector is not None and selector.resolve(strict=True) != queue.directory.parent:
            raise QuorumUnavailable("the standby selected a newer verified private restore")
        if owner is not None:
            owner.compare({}, {})
        activate(queue.directory.parent)
        pacer = _HeartbeatPacer()
        next_reconcile = 0
        next_observer_prune = 0
        audit_queue = AuditQueue(queue.directory.parent)
        while not stopped.is_set():
            if shared is not None:
                owner.compare({}, {})
                authority.activate(owner)
            try:
                ready = queue.maintain()
                audit_queue.maintain()
            except QuorumUnavailable:
                raise
            except (CirraError, OSError, ValueError) as exc:
                print(
                    json.dumps(
                        {
                            "level": "error",
                            "operation": "maintain_queue",
                            "observed_at": utc_now(),
                            "type": type(exc).__name__,
                        }
                    ),
                    flush=True,
                )
                ready = True  # Keep serving already accepted work while maintenance retries.
            if not ready:
                pacer.emit(queue)
                stopped.wait(0.05)
                continue
            if shared is not None:
                shared.materialize(owner)
            interval = getattr(config, "reconcile_seconds", 0)
            if interval and time.monotonic() >= next_reconcile:
                from cirra.reconcile import sync

                results = sync(config, queue, process.credential)
                write_receipt(
                    queue.directory.parent / "reconciliation.json",
                    {"observed_at": utc_now(), "routes": results},
                    history=False,
                )
                next_reconcile = time.monotonic() + interval
            if time.monotonic() >= next_observer_prune:
                try:
                    prune_cold_observer_evidence(queue.directory.parent)
                except (CirraError, OSError, ValueError) as exc:
                    print(
                        json.dumps(
                            {
                                "level": "warning",
                                "operation": "prune_cold_observer_evidence",
                                "type": type(exc).__name__,
                                "observed_at": utc_now(),
                            }
                        ),
                        flush=True,
                    )
                next_observer_prune = time.monotonic() + OBSERVER_PRUNE_INTERVAL_SECONDS
            pacer.emit(queue)
            job = work_once(config, queue, process)
            if shared is not None and job and job["state"] in ("done", "skipped", "attention"):
                shared.settle(owner, job["id"], job["state"])
            if job:
                print(
                    json.dumps(
                        {
                            key: job.get(key)
                            for key in (
                                "id",
                                "route",
                                "state",
                                "attempts",
                                "preflight_failures",
                                "not_before",
                                "started_at",
                                "updated_at",
                                "attempt_seconds",
                                "result",
                                "error",
                            )
                        }
                        | {
                            "operation": "process_review",
                            "level": {"attention": "error", "retry": "warning"}.get(
                                job["state"], "info"
                            ),
                        }
                    ),
                    flush=True,
                )
            audit_job = None
            if getattr(process, "audit", None):
                pass_id, start = uuid.uuid4().hex, time.monotonic()
                try:
                    if owner is not None:
                        owner.compare({}, {})
                    audit_job = process.audit(config)
                except QuorumUnavailable:
                    raise
                except Exception as exc:
                    # Audits never stop review work; the failure is visible in the log.
                    message = str(exc) if isinstance(exc, CirraError) else type(exc).__name__
                    print(
                        json.dumps(
                            {
                                "audit_error": message,
                                "level": "error",
                                "operation": "audit_pass",
                                "pass_id": pass_id,
                                "observed_at": utc_now(),
                                "duration_ms": round(1000 * (time.monotonic() - start)),
                                **getattr(process, "audit_context", {}),
                            }
                        ),
                        flush=True,
                    )
                if audit_job:
                    print(
                        json.dumps(
                            {
                                "audit": {
                                    key: audit_job.get(key)
                                    for key in (
                                        "id",
                                        "attempt_id",
                                        "tier",
                                        "state",
                                        "updated_at",
                                        "result",
                                        "error",
                                    )
                                },
                                "route": audit_job["context"].get("route"),
                                "operation": "process_audit",
                                "level": "error"
                                if audit_job["state"] in ("failed", "attention")
                                else "info",
                                "pass_id": pass_id,
                                "duration_ms": round(1000 * (time.monotonic() - start)),
                            }
                        ),
                        flush=True,
                    )
            if job or audit_job:
                pacer.invalidate()
            if authority is not None and (job or audit_job):
                authority.checkpoint(owner)
            if authority is not None:
                _capture_backup(config, queue.directory.parent, process, owner)
            if once:
                return job
            if not job and not audit_job:
                if authority is not None and authority.should_begin_failback():
                    outcome = _perform_failback_handoff(
                        config, queue, process, owner, authority, pacer, stopped
                    )
                    if outcome is _HANDOFF_RELEASED:
                        return _HANDOFF_RELEASED
                stopped.wait(config.poll_seconds)
