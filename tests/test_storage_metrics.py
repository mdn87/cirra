"""Lifetime evidence is measured privately and stays on the service volume."""

import json
import os
from types import SimpleNamespace

import pytest

from cirra import cli, health
from cirra.job_queue import Queue
from cirra.store import Store
from cirra.worker import heartbeat


def test_timer_reports_headroom_without_visiting_retained_files(tmp_path, monkeypatch):
    heartbeat(Queue(tmp_path))
    monkeypatch.setattr(
        health, "_retained_storage", lambda _: pytest.fail("timer scanned retained evidence")
    )
    monkeypatch.setattr(
        health.shutil, "disk_usage", lambda _: SimpleNamespace(total=10000, free=499)
    )
    result = health.check(tmp_path, include_metrics=True)
    assert any(problem["kind"] == "disk" for problem in result["problems"])
    metrics = result["storage_metrics"]
    assert metrics["free_bytes"] == 499 and metrics["reserve_bytes"] == 500
    assert metrics["database_bytes"] == metrics["wal_bytes"] == 0
    assert "retained" not in metrics and not (tmp_path / "cirra.sqlite3").exists()


def test_storage_inventory_through_managed_selector(tmp_path):
    physical = tmp_path / "current.restores" / ("a" * 64)
    physical.mkdir(parents=True)
    heartbeat(Queue(physical))
    selector = tmp_path / "current"
    try:
        selector.symlink_to(physical, target_is_directory=True)
    except OSError:
        if os.name == "nt":
            pytest.skip("Windows requires permission to create a symlink")
        raise
    result = health.check(selector, measure_storage=True)
    assert result["storage_metrics"]["retained"]["reports"]["count"] == 0


def test_storage_cli_measures_private_receipts_logs_and_report_bytes(tmp_path, capsys):
    heartbeat(Queue(tmp_path))
    for path in (
        "queue/deliveries/private.json",
        "queue/completed/private.json",
        "audit-queue/latest/private.json",
        "observer/private-witness.json",
        "observer/history/private/old.json",
        f"observer/{'a' * 64}-{'b' * 32}/container.log",
    ):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"private")
    with Store(tmp_path).transaction() as connection:
        connection.execute(
            "INSERT INTO attempts(run_id, change_key, analysis_digest, number, state, "
            "input_json, created_at) VALUES('r', 'c', 'd', 1, 'done', '{}', 0)"
        )
        connection.execute(
            "INSERT INTO reports(run_id, report_digest, body) VALUES('r', 'd', ?)", ('"é"',)
        )
        connection.execute(
            "INSERT INTO audits(attempt_id, audit_id, number, repository_key, tier, head, "
            "state, identity_json, report_json, created_at) "
            "VALUES('id', 'audit', 1, 'repo', 'pr', 'head', 'complete', '{}', '[]', 0)"
        )
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert cli.main(["health", "--state-dir", str(tmp_path), "--measure-storage"]) == 0
    metrics = json.loads(capsys.readouterr().out)["storage_metrics"]
    assert metrics["database_bytes"] == (tmp_path / "cirra.sqlite3").stat().st_size
    assert "private" not in json.dumps(metrics)
    retained = metrics["retained"]
    for group in (
        "queue/deliveries",
        "queue/completed",
        "audit-queue/latest",
        "observer",
        "observer_logs",
    ):
        assert retained[group] == {"count": 1, "bytes": 7}
    assert retained["reports"] == {"count": 1, "bytes": 4}
    assert retained["audit_reports"] == {"count": 1, "bytes": 2}
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_incomplete_measurement_warns_without_reporting_false_zeroes(tmp_path, monkeypatch):
    heartbeat(Queue(tmp_path))
    monkeypatch.setattr(health, "STORAGE_SCAN_SECONDS", -1)
    result = health.check(tmp_path, measure_storage=True)
    assert result["healthy"]
    assert result["storage_metrics"]["retained"] is None
    assert [warning["kind"] for warning in result["warnings"]] == ["storage"]
    assert not (tmp_path / "cirra.sqlite3").exists()
