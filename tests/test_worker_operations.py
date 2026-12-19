"""Durability, admission, recovery and retention at the service entry points."""

import io
import os
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from cirra.domain import CirraError, ProviderAccessDenied, ProviderRateLimited
from cirra.health import check, queue_metrics
from cirra.job_queue import Queue
from cirra.publish import write_receipt
from cirra.reconcile import sync
from cirra.retention import cold_evidence, manifest
from cirra.transport import ReadUnavailable
from cirra.worker import Processor, heartbeat, using_reader, work_once


def route(name="first", credential="READER"):
    return SimpleNamespace(
        name=name,
        digest=name + "-v1",
        provider="github",
        instance="https://github.com",
        reader_env=credential,
    )


def hint(value, *, change=1):
    return {"change": change, "delivery": value, "payload_digest": value}


def test_receipt_syncs_new_directory_entries_after_file_replacement(tmp_path, monkeypatch):
    from cirra import publish

    path = tmp_path / "queue" / "job.json"
    seen = []
    monkeypatch.setattr(
        publish, "sync_directory", lambda parent: seen.append((parent, path.exists()))
    )
    write_receipt(path, {"state": "done"})
    assert (tmp_path, False) in seen
    assert (path.parent / "history" / "job", False) in seen
    assert seen[-1] == (path.parent, True)


def test_recover_interrupted_accept_and_replay_after_off_host_archive(tmp_path, monkeypatch):
    queue, target = Queue(tmp_path, 1), route()
    save = queue.save

    def interrupt(job):
        raise OSError("disk unavailable")

    monkeypatch.setattr(queue, "save", interrupt)
    with pytest.raises(OSError):
        queue.enqueue(target, hint("first"))
    assert len(list((queue.directory / "deliveries").glob("*.json"))) == 1
    assert queue.pending() == []
    monkeypatch.setattr(queue, "save", save)
    assert not queue.enqueue(target, hint("first"))["duplicate"]
    (job,) = queue.pending()
    job["state"] = "done"
    queue.save(job)
    assert queue.enqueue(target, hint("next"))["duplicate"] is False
    archived = queue.directory / "archive" / (job["id"] + ".json")
    assert archived.is_file()
    archived.replace(tmp_path / "cold.json")
    assert queue.enqueue(target, hint("first"))["duplicate"]
    assert queue.enqueue(target, {**hint("first"), "delivery": "another"})["duplicate"]
    with pytest.raises(CirraError, match="reused"):
        queue.enqueue(target, {**hint("new"), "delivery": "another"})
    assert len(queue.pending()) == 1


def test_requeue_archived_job_respects_capacity_and_can_reclaim_a_terminal_slot(tmp_path):
    queue, target = Queue(tmp_path, 1), route()
    original = queue.enqueue(target, hint("first"))["job_id"]
    job = queue.read(queue.directory / (original + ".json"))
    job["state"] = "done"
    queue.save(job)
    queue.archive_finished([job], pressure=True)
    current = queue.enqueue(target, hint("second"))["job_id"]

    with pytest.raises(CirraError, match="capacity"):
        queue.requeue(original, target, "retry archived job")
    assert queue.slots.count() == 1
    assert not (queue.directory / (original + ".json")).exists()
    assert not list((queue.directory / "history").glob(original + "-*.json"))

    finished = queue.read(queue.directory / (current + ".json"))
    finished["state"] = "done"
    queue.save(finished)
    assert queue.requeue(original, target, "retry archived job")["state"] == "queued"
    assert queue.slots.count() == 1
    assert (queue.directory / "archive" / (current + ".json")).is_file()


def test_legacy_version_moves_forward_and_malformed_job_does_not_block(tmp_path):
    queue, target = Queue(tmp_path), route()
    queue.enqueue(target, hint("good"))
    queue.enqueue(target, hint("bad"))
    jobs, _ = queue.scan()
    good, bad = sorted(jobs, key=lambda j: j["hint"]["delivery"], reverse=True)
    good.pop("schema_version")
    write_receipt(queue.directory / (good["id"] + ".json"), good)
    bad["hint"]["change"] = []
    write_receipt(queue.directory / (bad["id"] + ".json"), bad)
    assert [j["id"] for j in queue.pending()] == [good["id"]]
    assert queue.scan()[1] == [bad["id"] + ".json"]
    queue.save(good)
    assert queue.scan()[0][0]["schema_version"] == 1
    bad["hint"]["change"], bad["schema_version"] = 1, 2
    write_receipt(queue.directory / (bad["id"] + ".json"), bad)
    assert queue.scan()[1] == [bad["id"] + ".json"]


@pytest.mark.parametrize("limited", [False, True])
def test_preflight_refusal_defers_shared_reader_but_keeps_healthy_route_moving(tmp_path, limited):
    queue = Queue(tmp_path)
    routes = [route(), route("second"), route("healthy", "OTHER_READER")]
    config = SimpleNamespace(
        routes={r.name: r for r in routes}, max_attempts=2, retry_seconds=1, max_jobs_per_day=1
    )
    for r in routes:
        queue.enqueue(r, hint(r.name))

    def process(r, event):
        if r.name == "first":
            err = (
                ProviderRateLimited("provider quota", time.time() + 3600)
                if limited
                else ProviderAccessDenied("provider denied")
            )
            err.before_execution = True
            raise err
        assert r.name == "healthy"
        return {"state": "done"}

    first = work_once(config, queue, process)
    assert first["state"] == ("retry" if limited else "attention")
    assert queue.usage()["attempts"] == first["attempts"] == 0
    assert work_once(config, queue, process)["route"] == "healthy"
    assert queue.usage()["attempts"] == 1
    assert work_once(config, queue, process) is None
    seen = []
    assert (
        sum(
            "deferred_until" in result
            for result in sync(
                config,
                queue,
                lambda _: "unused",
                discover_changes=lambda r, _: seen.append(r.name) or [],
            )
        )
        == 2
    )
    assert seen == ["healthy"]


@pytest.mark.parametrize("limited", [True, False])
def test_repeated_preflight_failures_survive_restart_and_escalate(tmp_path, monkeypatch, limited):
    target = route()
    config = SimpleNamespace(
        routes={target.name: target},
        max_attempts=1,
        retry_seconds=30,
        max_retry_seconds=300,
        max_jobs_per_day=1,
    )
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr("cirra.worker.random.uniform", lambda low, high: 1.1)
    queue = Queue(tmp_path)
    identifier = queue.enqueue(target, hint("preflight"))["job_id"]
    job = queue.pending()[0]
    job.pop("preflight_failures")  # Pre-upgrade job, with an existing quota sequence.
    job["budget_sequence"] = 12
    queue.save(job)

    def refusal(*_):
        with using_reader(preflight=True):
            if limited:
                raise ProviderRateLimited("provider quota", reset)
            raise ReadUnavailable("reader offline")

    for count in range(1, 7):
        reset = now + (7200 if count == 3 else 1)
        queue = Queue(tmp_path)
        job = work_once(config, queue, refusal)
        assert job["state"] == ("retry" if count < 6 else "attention")
        assert job["attempts"] == queue.usage()["attempts"] == 0
        delay = min((30 if limited else 60) * 2 ** (count - 1) * 1.1, 300)
        expected = max(now + delay, reset) if limited else now + delay
        assert abs(job["not_before"] - expected) < 0.001
        assert queue.cooldown(queue.reader_key(target)) == job["not_before"]
        assert queue.status()[0]["preflight_failures"] == count
        assert not queue.pending()
        now = job["not_before"] + 1

    assert work_once(config, queue, refusal) is None
    heartbeat(queue)
    assert any(
        p["kind"] == "attention" and "preflight failed 6 times" in p["detail"]
        for p in check(tmp_path)["problems"]
    )
    restarted = queue.requeue(identifier, target, "reader recovered")
    assert restarted["preflight_failures"] == 0 and restarted["budget_sequence"] == 12
    assert work_once(config, queue, lambda *_: {"state": "done"})["state"] == "done"
    assert queue.usage()["attempts"] == 1


def test_started_work_breaks_preflight_streak_and_bad_count_is_unreadable(tmp_path):
    target, queue = route(), Queue(tmp_path)
    config = SimpleNamespace(
        routes={target.name: target}, max_attempts=2, retry_seconds=1, max_jobs_per_day=2
    )
    queue.enqueue(target, hint("preflight"))
    job = queue.pending()[0]
    job["preflight_failures"] = 5
    queue.save(job)

    def started(*_):
        with using_reader():
            raise ReadUnavailable("after execution")

    job = work_once(config, queue, started)
    assert job["state"] == "retry" and job["preflight_failures"] == 0
    assert job["attempts"] == queue.usage()["attempts"] == 1
    for invalid in (-1, True, "5"):
        job["preflight_failures"] = invalid
        queue.save(job)
        assert queue.scan() == ([], [job["id"] + ".json"])


@pytest.mark.parametrize("failure", [ProviderAccessDenied, ReadUnavailable])
def test_scheduled_audits_continue_with_an_independent_reader_after_a_refusal(
    tmp_path, monkeypatch, failure
):
    denied = route()
    shared = route("shared")
    healthy = route("healthy", "OTHER_READER")
    contacted = []

    def request(directory, target, event, **kwargs):
        contacted.append(target.name)
        if target == denied:
            raise failure("provider denied access")
        return [{"job_id": target.name}]

    monkeypatch.setattr("cirra.worker.request_audits", request)
    processor = Processor(tmp_path, lambda name: name, None)
    results = processor.schedule_audits({r.name: r for r in (denied, shared, healthy)}, now=1)
    assert contacted == [denied.name, healthy.name]
    assert results == [
        {"route": denied.name, "error": "provider denied access"},
        {"job_id": healthy.name},
    ]


@pytest.mark.parametrize("preflight", [True, False])
def test_read_outage_defers_shared_reader_and_charges_only_started_work(tmp_path, preflight):
    queue = Queue(tmp_path)
    routes = [route(), route("shared"), route("independent", "OTHER_READER")]
    config = SimpleNamespace(
        routes={r.name: r for r in routes}, max_attempts=1, retry_seconds=5, max_jobs_per_day=2
    )
    for r in routes:
        queue.enqueue(r, hint(r.name))

    def process(r, event):
        if r.name == "first":
            with using_reader(preflight=preflight):
                raise ReadUnavailable("reader temporarily unavailable")
        assert r.name == "independent"
        return {"state": "done"}

    first = work_once(config, queue, process)
    assert first["state"] == ("retry" if preflight else "attention")
    assert queue.usage()["attempts"] == first["attempts"] == (0 if preflight else 1)
    assert queue.cooldown(queue.reader_key(routes[1])) > time.time()
    assert work_once(config, queue, process)["route"] == "independent"


def test_wrong_repository_stops_its_job_without_retrying_or_pausing_a_shared_reader(
    tmp_path, monkeypatch
):
    targets = [route(), route("healthy")]
    for target in targets:
        target.repository_id, target.repository = "17", "example/" + target.name
    config = SimpleNamespace(
        routes={r.name: r for r in targets}, max_attempts=3, retry_seconds=1, max_jobs_per_day=1
    )
    client = SimpleNamespace(get=lambda: ({"id": 18}, False))
    monkeypatch.setattr("cirra.worker.GitHubClient", lambda *a, **kw: client)
    queue = Queue(tmp_path)
    for target in targets:
        queue.enqueue(target, hint(target.name))
    job = work_once(config, queue, Processor(tmp_path, lambda _: "reader", None))
    assert job["state"] == "attention" and "identity" in job["error"]
    assert queue.usage()["attempts"] == job["attempts"] == 0
    assert [j["route"] for j in queue.pending(config.routes)] == ["healthy"]


def test_capacity_refusal_oldest_age_and_delivery_objectives(tmp_path):
    queue, target = Queue(tmp_path, 2), route()
    heartbeat(queue)
    queue.enqueue(target, hint("finished"))
    queue.enqueue(target, hint("waiting"))
    now = datetime.now(UTC)
    for job in queue.pending():
        job["accepted_at"] = (now - timedelta(minutes=50)).isoformat()
        if job["hint"]["delivery"] == "finished":
            job.update(state="done", updated_at=(now - timedelta(minutes=35)).isoformat())
        queue.save(job)
    assert queue.enqueue(target, hint("fresh"))["duplicate"] is False
    assert queue.enqueue(target, hint("finished"))["duplicate"]
    with pytest.raises(CirraError, match="capacity"):
        queue.enqueue(target, hint("refused"))
    metrics = queue_metrics(queue)
    assert metrics["remaining"] == 0
    assert metrics["admissions_today"] == {"accepted": 3, "duplicate": 1, "refused": 1}
    assert metrics["acceptance_percent_today"] == 80
    assert 3000 <= metrics["oldest_eligible_seconds"] < 3010
    assert metrics["webhook_arrivals_24h"] == 3 and metrics["webhook_completions_24h"] == 1
    assert metrics["eligible_webhooks_24h"] == 2 and metrics["completed_within_30m"] == 1
    assert metrics["on_time_percent"] == 50
    assert {"admission", "backlog", "capacity"} <= {p["kind"] for p in check(tmp_path)["problems"]}
    queue.defer_reader(target, ProviderRateLimited("quota", time.time() + 1800))
    assert queue_metrics(queue)["oldest_eligible_seconds"] == 0


def test_large_legacy_census_is_bounded_and_ingress_reclaims_at_most_one(tmp_path, monkeypatch):
    queue, target = Queue(tmp_path, 521), route()
    for index in range(520):
        (queue.directory / f"{index:064x}.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(queue, "scan", lambda: pytest.fail("ingress loaded the full queue"))
    with pytest.raises(CirraError, match="capacity"):
        queue.enqueue(target, hint("first"))
    assert queue.maintain() is False
    assert queue.maintain() is True
    added = queue.enqueue(target, hint("first"))
    path = queue.directory / (added["job_id"] + ".json")
    job = queue.review_record(path)
    job["state"] = "done"
    queue.save(job)
    reads = []
    read = queue.review_record
    monkeypatch.setattr(queue, "review_record", lambda p: (reads.append(p), read(p))[1])
    assert not queue.enqueue(target, hint("next"))["duplicate"]
    assert reads == [path] and queue.slots.count() == 521


@pytest.mark.parametrize("is_reader", [True, False])
def test_refusal_after_execution_charges_once_and_pauses_only_its_credential(tmp_path, is_reader):
    from contextlib import nullcontext

    from cirra.worker import using_reader

    queue = Queue(tmp_path)
    first, second = route(), route("second")
    config = SimpleNamespace(
        routes={r.name: r for r in (first, second)},
        max_attempts=2,
        retry_seconds=1,
        max_jobs_per_day=3,
    )
    queue.enqueue(first, hint("first"))
    queue.enqueue(second, hint("second"))

    def reject(*_):
        with using_reader() if is_reader else nullcontext():
            raise ProviderAccessDenied("provider denied")

    assert work_once(config, queue, reject)["state"] == "attention"
    assert queue.usage()["attempts"] == 1
    assert [j["route"] for j in queue.pending(config.routes)] == ([] if is_reader else ["second"])


def test_cold_evidence_lists_only_completed_old_source_and_immutable_records(tmp_path):
    queue, target = Queue(tmp_path), route()
    queue.enqueue(target, hint("one"))
    (job,) = queue.pending()
    job["state"] = "done"
    queue.save(job)
    queue.archive_finished([job], pressure=True)
    stamp = time.time() - 31 * 86400
    observer = tmp_path / "observer"
    observer.mkdir()
    old, active = "a" * 64, "b" * 64
    for alias, status in ((old, "observed"), (active, "running")):
        write_receipt(observer / f"{alias}.json", {"state": status}, history=False)
        directory = observer / (alias + "-" + "f" * 32)
        directory.mkdir()
        (directory / "source.tar").write_bytes(b"fixture")
        (directory / "container.log").write_bytes(b"retained evidence")
    for path in tmp_path.rglob("*"):
        if path.is_file():
            os.utime(path, (stamp, stamp))
    keep = list(cold_evidence(tmp_path))
    names = {p.as_posix() for p in keep}
    assert f"queue/archive/{job['id']}.json" in names
    assert any(n.startswith("queue/history/") for n in names)
    assert any(n.startswith("observer/" + old) and n.endswith("/source.tar") for n in names)
    assert all(
        not n.startswith("observer/" + active)
        and not n.endswith("container.log")
        and "/completed/" not in n
        and "/deliveries/" not in n
        for n in names
    )
    out = io.BytesIO()
    manifest(tmp_path, 30, out)
    assert set(out.getvalue().decode().split("\0")) == names | {""}
