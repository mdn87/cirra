"""Coordinate a frozen offline snapshot, one reviewer attempt, and refreshed CI evidence."""

import json
import time

from cirra import dispatch
from cirra.api_reviewer import (
    PROVIDER_PROTOCOLS,
    AllTiersUnavailable,
    ChainApiReviewer,
    api_instructions,
)
from cirra.config import API_REVIEWERS, AUTOMATIC_REVIEWERS
from cirra.domain import CirraError, digest
from cirra.policy import assess_checks
from cirra.quorum import QuorumUnavailable
from cirra.report import make_report
from cirra.reviewer import PROTOCOL, FakeReviewer, validate_response
from cirra.store import LostClaim
from cirra.wire_schema import WIRE_SCHEMA_VERSION


def failed_review(outcome, message):
    return {"outcome": outcome, "findings": [], "notes": [], "errors": [message]}


def analysis_identity(provider, config):
    packet = provider.packet()
    if config.reviewer_kind == "claude":
        return {
            "snapshot_digest": digest(provider.snapshot.record()),
            "input_digest": digest(packet),
            "config_digest": config.digest,
            "prompt_digest": digest(
                {"protocol": dispatch.PROTOCOL, "instructions": dispatch.instructions(config)}
            ),
            "reviewer": {
                "kind": "claude",
                "endpoint": config.reviewer_endpoint,
                "model": config.model,
                "version": dispatch.PROTOCOL,
            },
        }
    if config.reviewer_kind in API_REVIEWERS:
        chain = [
            {
                "kind": tier.kind,
                "endpoint": tier.endpoint,
                "model": tier.model,
                "version": PROVIDER_PROTOCOLS[tier.kind],
            }
            for tier in config.reviewer_chain
        ]
        return {
            "snapshot_digest": digest(provider.snapshot.record()),
            "input_digest": digest(packet),
            "config_digest": config.digest,
            "prompt_digest": digest(
                {
                    "wire_schema_version": WIRE_SCHEMA_VERSION,
                    "instructions": api_instructions(config),
                    "chain": chain,
                }
            ),
            "reviewer": {
                "kind": config.reviewer_kind,
                "endpoint": config.reviewer_endpoint,
                "model": config.model,
                "version": PROVIDER_PROTOCOLS[config.reviewer_kind],
                "chain": chain,
            },
        }
    return {
        "snapshot_digest": digest(provider.snapshot.record()),
        "input_digest": digest(packet),
        "config_digest": config.digest,
        "prompt_digest": digest(PROTOCOL),
        "reviewer": {
            "kind": "fake",
            "endpoint": "fake://local",
            "model": config.model,
            "version": PROTOCOL,
            "fixture_response_digest": provider.response_digest,
        },
    }


def build_reviewer(config, directory, *, credential=None, ownership_check=None):
    if config.reviewer_kind == "claude":
        return dispatch.ClaudeReviewer(config, directory)
    if config.reviewer_kind in API_REVIEWERS:
        return ChainApiReviewer(config, credential, ownership_check=ownership_check)
    raise CirraError(f"unsupported automatic reviewer kind: {config.reviewer_kind}")


def review(
    provider,
    config,
    store,
    *,
    rereview=False,
    reviewer=None,
    credential=None,
    ownership_check=None,
):
    if config.reviewer_kind not in ("fake", *AUTOMATIC_REVIEWERS):
        raise CirraError("session reviewers use prepare-review followed by import-review")
    snapshot = provider.snapshot
    identity = analysis_identity(provider, config)
    if reviewer is None and config.reviewer_kind == "fake":
        reviewer = FakeReviewer(provider.response)
    with store.lease(snapshot.change_key, config.claim_ttl_seconds, config.wait_seconds) as claim:
        attempt, reused = store.attempt(claim, digest(identity), identity, rereview)
        run_id = attempt["run_id"]
        duration = attempt["duration_seconds"]
        if attempt["state"] == "prepared":
            if ownership_check is not None:
                ownership_check()
            if reviewer is None and not config.merge_gate:
                reviewer = build_reviewer(
                    config,
                    store.path.parent / "dispatch" / run_id,
                    credential=credential,
                    ownership_check=ownership_check,
                )
            store.begin_call(claim, run_id)
            started = time.monotonic()
            try:
                if reviewer is None:
                    reviewer = build_reviewer(
                        config,
                        store.path.parent / "dispatch" / run_id,
                        credential=credential,
                        ownership_check=ownership_check,
                    )
                raw = reviewer.review(provider.packet())
                if not isinstance(raw, str) or len(raw.encode()) > config.max_response_bytes:
                    envelope = {
                        "error": "malformed",
                        "message": "reviewer response byte/type limit exceeded",
                    }
                else:
                    envelope = {"raw": raw, "metadata": getattr(reviewer, "metadata", {})}
            except QuorumUnavailable:
                raise
            except AllTiersUnavailable as exc:
                envelope = {
                    "error": "unavailable",
                    "message": str(exc),
                    "metadata": {"skipped_tiers": exc.skipped_tiers},
                }
            except TimeoutError:
                envelope = {"error": "timeout", "message": "reviewer deadline exceeded"}
            except Exception:
                # A transport exception may hide a completed call. Never automatically spend again.
                envelope = {
                    "error": "uncertain",
                    "message": "reviewer call outcome is unknown; use --rereview",
                }
            duration = time.monotonic() - started
            store.record_response(claim, run_id, envelope, duration)
            attempt["state"] = "responded"
            attempt["response_json"] = json.dumps(envelope)
        if attempt["state"] == "calling":
            result = failed_review(
                "uncertain",
                "previous call lost its response; inspect the run and use --rereview explicitly",
            )
            store.mark_uncertain(claim, run_id, result)
        elif attempt["state"] == "responded":
            envelope = json.loads(attempt["response_json"])
            metadata = envelope.get("metadata", {})
            executed = metadata.get("executed_reviewer") or {}
            reviewer_model = executed.get("resolved_model") or executed.get("model") or config.model
            result = (
                failed_review(envelope["error"], envelope["message"])
                if "error" in envelope
                else validate_response(
                    envelope["raw"], snapshot, config, reviewer_model=reviewer_model
                )
            )
            result.update(metadata)
            store.finish(claim, run_id, result)
        else:
            result = json.loads(attempt["result_json"])
        executed_model = result.get("executed_reviewer") or identity["reviewer"]
        result = {
            **result,
            "attempt": attempt["number"],
            "duration_seconds": duration,
            "model": executed_model,
            "usage": result.get("usage"),
            "cost": result.get("cost"),
            "cost_note": result.get("cost_note", "No measured model cost available."),
        }
        ci = assess_checks(provider.checks, snapshot, config, provider.check_errors)
        report = make_report(
            snapshot, ci, result, identity, run_id, config, collection=provider.collection
        )
        try:
            store.save_report(claim, report)
        except LostClaim:
            # The attempt is durable. Retry only its final write after releasing this lease.
            pass
        else:
            return report, reused
    with store.lease(snapshot.change_key, config.claim_ttl_seconds, config.wait_seconds) as fresh:
        if fresh.generation != claim.generation + 1:
            raise LostClaim("another invocation acquired the change before report recovery")
        store.save_report(fresh, report)
    return report, reused
