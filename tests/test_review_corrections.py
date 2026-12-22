import copy
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_coordination_extensions import Publisher, captured

from cirra import events, release
from cirra.coordinator import review
from cirra.domain import CirraError
from cirra.fixture import FixtureProvider
from cirra.policy import assess_checks
from cirra.publish import GitHubPublisher, github_app_token, marker, publish
from cirra.store import Store
from cirra.transport import RemoteUncertain


def test_slow_publisher_does_not_block_another_changes_review(inputs, fixture_data, tmp_path):
    provider, config = captured(inputs, fixture_data)
    config = replace(config, claim_ttl_seconds=10, wait_seconds=15)
    store = Store(tmp_path / "state")
    report, _ = review(provider, config, store)
    other_data = copy.deepcopy(fixture_data)
    other_data["change"]["change_id"] = "another-change"
    other = FixtureProvider.from_data(other_data, config)
    entered, unblock = threading.Event(), threading.Event()

    class SlowPublisher(Publisher):
        def find(self, report, slot):
            entered.set()
            assert unblock.wait(30)
            return []

    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = workers.submit(
            publish, store, config, report["run_id"], lambda: provider, SlowPublisher()
        )
        try:
            if not entered.wait(15):
                # Surface a worker exception instead of hiding it as a barrier timeout.
                pending.result(timeout=1)
                pytest.fail("publisher did not reach the network barrier")
            second = workers.submit(review, other, config, store)
            assert second.result(timeout=10)[0]["review"]["outcome"] == "succeeded"
        finally:
            unblock.set()
        assert pending.result(timeout=15)["state"] == "published"


def test_uncertain_patch_retries_known_id_without_claiming_duplicate_create_risk(
    inputs, fixture_data, tmp_path
):
    provider, config = captured(inputs, fixture_data)
    store, writer = Store(tmp_path / "state"), Publisher()
    report, _ = review(provider, config, store)
    first = publish(store, config, report["run_id"], lambda: provider, writer)

    def lost(report, metadata, identifier):
        raise RemoteUncertain("unconfirmed update")

    writer.write = lost
    assert (
        publish(store, config, report["run_id"], lambda: provider, writer)["state"] == "uncertain"
    )
    receipt = publish(store, config, report["run_id"], lambda: provider, writer, reconcile=True)
    assert "Known-object" in receipt["reason"]
    del writer.write
    receipt = publish(
        store, config, report["run_id"], lambda: provider, writer, retry_uncertain=True
    )
    assert receipt["state"] == "published" and receipt["native_id"] == first["native_id"]
    assert not receipt["duplicate_risk_accepted"]


def test_definitive_refusal_allows_retry_and_oversize_never_writes_intent(
    inputs, fixture_data, tmp_path
):
    provider, config = captured(inputs, fixture_data)
    store, writer = Store(tmp_path / "state"), Publisher()
    report, _ = review(provider, config, store)

    def refused(report, metadata, identifier):
        raise CirraError("provider refused request (HTTP 422)")

    writer.write = refused
    assert publish(store, config, report["run_id"], lambda: provider, writer)["state"] == "failed"
    del writer.write
    assert (
        publish(store, config, report["run_id"], lambda: provider, writer)["state"] == "published"
    )
    with store.connection() as connection:
        before = connection.execute(
            "SELECT body FROM reports ORDER BY sequence DESC LIMIT 1"
        ).fetchone()[0]
    huge = json.loads(before)
    huge["review"]["notes"] = ["x" * 61000]
    with store.lease(provider.snapshot.change_key, 10, 2) as claim:
        huge["report_digest"] = "huge-test-report"
        store.save_report(claim, huge)
    writes = writer.writes
    with pytest.raises(CirraError, match="60 KiB"):
        publish(store, config, report["run_id"], lambda: provider, writer)
    assert writer.writes == writes


def test_canonical_choice_persists_and_missing_object_can_be_recreated_explicitly(
    inputs, fixture_data, tmp_path
):
    provider, config = captured(inputs, fixture_data)
    store, writer = Store(tmp_path / "state"), Publisher()
    report, _ = review(provider, config, store)
    publish(store, config, report["run_id"], lambda: provider, writer)
    writer.objects.append({**copy.deepcopy(writer.objects[0]), "id": "999"})
    with pytest.raises(CirraError, match="multiple"):
        publish(store, config, report["run_id"], lambda: provider, writer)
    receipt = publish(store, config, report["run_id"], lambda: provider, writer, canonical_id="999")
    writer.objects.append({**copy.deepcopy(writer.objects[0]), "id": "888"})
    assert publish(store, config, report["run_id"], lambda: provider, writer)["native_id"] == "999"
    assert receipt["canonical_id"] == "999"
    writer.objects = []
    assert (
        publish(store, config, report["run_id"], lambda: provider, writer, reconcile=True)["state"]
        == "uncertain"
    )
    receipt = publish(
        store, config, report["run_id"], lambda: provider, writer, retry_uncertain=True
    )
    assert receipt["state"] == "published" and receipt["duplicate_risk_accepted"]
    assert receipt["canonical_id"] is None


def test_saved_gitlab_report_is_readable_but_cannot_be_published(
    inputs, fixture_data, tmp_path, capsys
):
    from cirra.cli import main

    provider, config = captured(inputs, fixture_data)
    provider.snapshot = replace(provider.snapshot, provider="gitlab", instance="https://gitlab.com")
    state = tmp_path / "state"
    store = Store(state)
    report, _ = review(provider, config, store)
    args = ["--run", report["run_id"], "--state-dir", str(state)]
    assert main(["show", *args, "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["snapshot"] == report["snapshot"]
    assert main(["show", *args]) == 0
    assert report["run_id"] in capsys.readouterr().out
    assert (
        main(
            [
                "publish",
                *args,
                "--config",
                config.path,
                "--publisher-id",
                "42",
                "--reader-token-env",
                "NEVER_READ_RETIRED_CREDENTIAL",
            ]
        )
        == 2
    )
    assert "GitLab is deprecated" in capsys.readouterr().err
    with pytest.raises(CirraError, match="deprecated"):
        publish(store, config, report["run_id"], lambda: pytest.fail("live refresh"), Publisher())
    assert not (state / "publication").exists()
    request = tmp_path / "request.json"
    assert (
        main(
            [
                "plan-release",
                *args,
                "--workflow-id",
                "1",
                "--ref",
                "main",
                "--config",
                config.path,
                "--output",
                str(request),
            ]
        )
        == 2
    )
    assert "GitLab is deprecated" in capsys.readouterr().err and not request.exists()
    request.write_text(json.dumps({"snapshot": report["snapshot"]}))
    assert (
        main(
            [
                "dispatch-release",
                "--request",
                str(request),
                "--config",
                config.path,
                "--state-dir",
                str(state),
                "--app-id",
                "7",
                "--installation-id",
                "5",
                "--app-key-env",
                "NEVER_READ_RETIRED_CREDENTIAL",
            ]
        )
        == 2
    )
    assert "GitLab is deprecated" in capsys.readouterr().err


def test_changed_delivery_header_does_not_bypass_authenticated_payload_dedup(tmp_path):
    hint = {
        "provider": "github",
        "instance": "https://github.com",
        "delivery": "one",
        "payload_digest": "same-body",
    }
    calls = []

    def capture():
        calls.append(True)
        return tmp_path / "snapshot.json"

    store = Store(tmp_path / "state")
    events.ingest(store, hint, capture)
    assert events.ingest(store, {**hint, "delivery": "two"}, capture)["duplicate"]
    assert len(calls) == 1


@pytest.mark.parametrize("widen", ["permissions", "repository"])
def test_app_token_rejects_wider_server_grants(monkeypatch, widen):
    monkeypatch.setitem(sys.modules, "jwt", SimpleNamespace(encode=lambda *a, **kw: "signed-jwt"))

    class HTTP:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, route, params=None, body=None):
            if method == "GET":
                return {"app_id": 42}, False
            result = {
                "token": "synthetic-token",
                "permissions": dict(body["permissions"]),
                "repositories": [{"id": 123}],
            }
            if widen == "permissions":
                result["permissions"]["contents"] = "write"
            else:
                result["repositories"].append({"id": 456})
            return result, False

    monkeypatch.setattr("cirra.publish.JSONClient", HTTP)
    with pytest.raises(CirraError, match="restricted|exact"):
        github_app_token(42, 7, "key", 123)


def test_github_find_ignores_foreign_app_and_rejects_malformed_write(inputs, tmp_path):
    provider, config = inputs()
    report, _ = review(provider, config, Store(tmp_path / "state"))

    class HTTP:
        def request(self, method, route, params=None, body=None):
            if method == "POST":
                return {"app": None}, False
            common = {
                "head_sha": provider.snapshot.head_sha,
                "external_id": "slot",
                "name": "cirra/review",
                "output": {"summary": marker({"slot": "slot"})},
            }
            return {
                "check_runs": [
                    {**common, "id": 1, "app": {"id": 999}},
                    {**common, "id": 2, "app": {"id": 42}},
                ]
            }, False

    publisher = GitHubPublisher("owner/repo", 42, "token", http=HTTP())
    assert [item["id"] for item in publisher.find(report, "slot")] == ["2"]
    with pytest.raises(RemoteUncertain, match="malformed"):
        publisher.write(report, {"slot": "slot"})


@pytest.mark.parametrize("legacy", [False, True])
def test_advisory_reconciles_the_original_output_and_update_id(
    inputs, fixture_data, tmp_path, legacy
):
    provider, config = captured(inputs, fixture_data)
    store = Store(tmp_path / "state")
    report, _ = review(provider, config, store)

    class Checks:
        item = None
        methods = []

        def request(self, method, route, params=None, body=None):
            if method == "GET":
                return {"check_runs": [copy.deepcopy(self.item)] if self.item else []}, False
            self.methods.append(method)
            self.item = {**(self.item or {}), **copy.deepcopy(body), "id": 7, "app": {"id": 42}}
            reply = copy.deepcopy(self.item)
            if method == "PATCH":
                assert route.endswith("/7")
                reply["id"] = 8
            return reply, False

    http = Checks()
    publisher = GitHubPublisher("example/repo", 42, "fixture", http=http)

    def run(**options):
        return publish(store, config, report["run_id"], lambda: provider, publisher, **options)

    assert run()["native_id"] == "7"
    pending = run()
    assert pending["state"] == "uncertain"
    path = store.path.parent / "publication" / (pending["metadata"]["slot"] + ".json")
    expected = copy.deepcopy(http.item)
    if legacy:
        # Previous releases saved the report digest but no digest of the posted body.
        from cirra.report import render_markdown

        metadata = pending["metadata"]
        metadata.pop("awaiting_ack")
        metadata.pop("operation_id")
        pending.pop("body_digest")
        historical = store.report_by_digest(metadata["run_id"], metadata["report_digest"])
        previous = render_markdown(historical, legacy_format=True)
        assert "**Next step**" not in previous
        expected["output"]["summary"] = marker(metadata) + "\n\n" + previous
        path.write_text(json.dumps(pending), encoding="utf-8")
    provider.checks[0]["raw_state"] = "failure"
    for field, value in (
        ("title", "A different report"),
        ("summary", expected["output"]["summary"] + " changed"),
        ("text", "other output"),
    ):
        http.item = copy.deepcopy(expected)
        http.item["output"][field] = value
        assert run(reconcile=True)["state"] == "uncertain"
    for field, value in (("id", 8), ("conclusion", "success"), ("status", "in_progress")):
        http.item = {**expected, field: value}
        assert run()["state"] == "uncertain"
    http.item = expected
    confirmed = run(reconcile=True)
    assert confirmed["state"] == "published" and confirmed["native_id"] == "7"
    assert "awaiting_ack" not in confirmed["metadata"]
    assert http.methods == ["POST", "PATCH"]


def test_reconcile_without_receipt_requires_a_matching_saved_report(inputs, fixture_data, tmp_path):
    provider, config = captured(inputs, fixture_data)
    store, writer = Store(tmp_path / "state"), Publisher()
    report, _ = review(provider, config, store)
    run_id = report["run_id"]
    publish(store, config, run_id, lambda: provider, writer)
    restored = Store(tmp_path / "recovered")
    other, _ = review(provider, config, restored)
    result = publish(restored, config, other["run_id"], lambda: provider, writer, reconcile=True)
    assert result["state"] == "uncertain" and writer.writes == 1
    writer.hide = True
    assert (
        publish(restored, config, other["run_id"], lambda: provider, writer)["state"] == "uncertain"
    )
    assert writer.writes == 1


def test_ci_definition_mismatch_never_satisfies_release_evidence(inputs):
    provider, config = inputs()
    config = replace(
        config,
        expected_checks=tuple(
            {**item, "definition_digest": "d" * 64} for item in config.expected_checks
        ),
    )
    assert assess_checks(provider.checks, provider.snapshot, config)["outcome"] == "incomplete"
    provider.checks[0]["provenance"]["definition_digest"] = "d" * 64
    assert assess_checks(provider.checks, provider.snapshot, config)["outcome"] == "verified"


@pytest.mark.parametrize("condition", ["accepted", "unmerged", "unprotected"])
def test_release_uses_protected_target_and_never_retries_acknowledged_dispatch(
    inputs, fixture_data, tmp_path, condition
):
    fixture_data["reviewer_response"] = {"findings": [], "notes": []}
    fixture_data["checks"][0]["provenance"]["definition_digest"] = "d" * 64
    provider, config = captured(inputs, fixture_data)
    config = replace(
        config,
        expected_checks=tuple(
            {**item, "definition_digest": "d" * 64} for item in config.expected_checks
        ),
    )
    store = Store(tmp_path / "state")
    report, _ = review(provider, config, store)
    request = release.plan(report, 12, "main")
    assert release.plan(report, 12, "main")["request_id"] == request["request_id"]

    class HTTP:
        writes = 0

        def request(self, method, route, params=None, body=None):
            if method == "POST":
                self.writes += 1
                assert body["ref"] == "main"
                return None, False
            if "/pulls/" in route:
                return {
                    "merged": condition != "unmerged",
                    "head": {"sha": provider.snapshot.head_sha},
                    "base": {"ref": "main", "repo": {"id": provider.snapshot.repository_id}},
                }, False
            if "/branches/" in route:
                return {"protected": condition != "unprotected", "commit": {"sha": "a" * 40}}, False
            if "/compare/" in route:
                return {
                    "status": "ahead",
                    "merge_base_commit": {"sha": provider.snapshot.head_sha},
                }, False
            return {"workflow_runs": []}, False

    http = HTTP()
    if condition != "accepted":
        with pytest.raises(CirraError, match="merged|protected"):
            release.dispatch(request, store, config, lambda: provider, http)
        assert http.writes == 0
    else:
        one = release.dispatch(request, store, config, lambda: provider, http)
        two = release.dispatch(request, store, config, lambda: provider, http, retry_uncertain=True)
        assert one["state"] == two["state"] == "accepted" and http.writes == 1
        assert one["workflow_sha"] == "a" * 40
