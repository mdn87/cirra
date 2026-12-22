import copy
from dataclasses import replace

from cirra import forgejo
from cirra.fixture import FixtureProvider

HEAD, BASE, TARGET = "2" * 40, "1" * 40, "3" * 40
TIME = "2026-10-15T00:00:00Z"


class ForgejoAPI:
    instance = "https://forge.example"

    def get(self, route="", params=None):
        if not route:
            return {"id": 42, "full_name": "group/repo"}, False
        if route == "pulls/9":
            return {
                "number": 9,
                "head": {"sha": HEAD},
                "base": {"sha": TARGET, "repo": {"id": 42}},
                "merge_base": BASE,
                "changed_files": 1,
            }, False
        if route == "pulls/9.diff":
            return (
                "diff --git a/old.py b/new.py\nsimilarity index 80%\n--- a/old.py\n+++ b/new.py\n"
                "@@ -1 +1 @@\n-return a + b\n+return a - b\n",
                False,
            )
        if route == "pulls/9/files":
            return [
                {
                    "filename": "new.py",
                    "previous_filename": "old.py",
                    "status": "renamed",
                    "additions": 1,
                    "deletions": 1,
                }
            ], False
        if route.endswith("/statuses"):
            return [
                {
                    "id": 7,
                    "status": "success",
                    "creator": {"id": 8},
                    "context": "test",
                    "created_at": TIME,
                    "target_url": "https://forge.example/group/repo/actions/1",
                }
            ], False
        raise AssertionError(route)


def test_forgejo_native_diff_rename_and_status_contract(inputs):
    _, config = inputs()
    config = replace(
        config,
        reviewer_kind="session",
        repositories=(
            {"provider": "forgejo", "instance": "https://forge.example", "repository_id": "42"},
        ),
    )
    provider = FixtureProvider.from_data(
        forgejo.collect("group/repo", 9, config, client=ForgejoAPI()), config
    )
    assert provider.snapshot.files[0].old_path == "old.py"
    assert not provider.snapshot.coverage_gaps
    assert provider.checks[0]["source_id"] == "8"
    assert not provider.checks[0]["provenance"]["trusted"]


def test_report_neutralizes_historical_quick_actions(inputs, fixture_data, tmp_path):
    from cirra.coordinator import review
    from cirra.report import render_markdown
    from cirra.store import Store

    fixture_data["reviewer_response"]["findings"][0]["evidence"] = "/merge\n/approve @maintainer"
    provider, config = inputs(data=fixture_data)
    report, _ = review(provider, config, Store(tmp_path / "state"))

    body = render_markdown(report)
    assert "/merge" not in body and "/approve" not in body and "@maintainer" not in body


def test_github_publisher_ownership_and_neutral_conclusion(inputs, fixture_data, tmp_path):
    from cirra.coordinator import review
    from cirra.publish import GitHubPublisher
    from cirra.store import Store

    provider, config = inputs(data=fixture_data)
    report, _ = review(provider, config, Store(tmp_path / "state"))

    class HTTP:
        def request(self, method, route, params=None, body=None):
            self.body = copy.deepcopy(body)
            return {**body, "id": 5, "app": {"id": 42}}, False

    http = HTTP()
    result = GitHubPublisher("group/repo", "42", "test", http=http).write(report, {"slot": "test"})
    assert http.body["conclusion"] == "neutral"
    assert http.body["head_sha"] == provider.snapshot.head_sha
    assert result["metadata"] == {"slot": "test"}
