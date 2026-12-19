"""The health timer reads only the latest complete full audit for each repository."""

from datetime import UTC, datetime

import pytest

from cirra import health
from cirra.domain import CirraError
from cirra.store import Store


def test_batch_uses_one_indexed_query_and_preserves_ties_order_and_missing_keys(tmp_path):
    with Store(tmp_path).transaction() as connection:
        connection.executemany(
            "INSERT INTO audits(attempt_id, audit_id, number, repository_key, tier, head, state, "
            "identity_json, created_at, completed_at, scope) "
            "VALUES(:id, :id, 1, :repo, :tier, '', :state, '{}', 0, :at, :scope)",
            (
                dict(id=identifier, repo=repo, at=at, tier=tier, state=state, scope=scope)
                for identifier, repo, at, tier, state, scope in (
                    ("first", "a", 8, "full", "complete", "repository"),
                    ("winner", "a", 8, "full", "complete", "repository"),
                    ("older", "a", 7, "full", "complete", "repository"),
                    ("other", "b", 5, "full", "complete", "repository"),
                    ("pr", "b", 9, "pr", "complete", "repository"),
                    ("change", "b", 9, "full", "complete", "change:1"),
                    ("failed", "b", 9, "full", "failed", "repository"),
                )
            ),
        )
    with Store(tmp_path, readonly=True).connection() as connection:
        statements = []
        connection.set_trace_callback(statements.append)
        assert health._latest_baselines(connection, []) == {}
        latest = health._latest_baselines(connection, ["a", "b", "absent", *map(str, range(253))])
        with pytest.raises(CirraError, match="repository limit"):
            health._latest_baselines(connection, list(map(str, range(257))))
        assert {key: row["attempt_id"] for key, row in latest.items()} == {
            "a": "winner",
            "b": "other",
        }
        [query] = statements
        plan = [r[3] for r in connection.execute("EXPLAIN QUERY PLAN " + query)]
        assert any("USING INDEX audits_repository_baseline" in step for step in plan)
        assert not any("TEMP B-TREE" in step for step in plan)
    metrics, warnings = health._audit_metrics(
        tmp_path, [], datetime.fromtimestamp(10, UTC), {"b": 1, "absent": 1, "a": 1}
    )
    assert [row["age_seconds"] for row in metrics["baselines"]] == [5, None, 2]
    assert [warning["repository_key"] for warning in warnings] == ["absent"]
