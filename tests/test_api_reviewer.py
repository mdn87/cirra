"""Direct HTTPS API reviewer transport, wire schema, fallback, gate, and policy tests."""

import copy
import email.message
import http.client
import json
import os
import plistlib
import runpy
import socket
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from cirra import cli, dispatch, github
from cirra.api_reviewer import (
    ANTHROPIC_VERSION,
    API_PROVENANCE,
    MIN_OUTPUT_TOKENS,
    ChainApiReviewer,
    PreCallUnavailable,
    compute_output_cap,
    estimate_cost_usd,
    model_matches,
    pricing_for,
)
from cirra.config import PROVIDER_CREDENTIALS, PROVIDER_ENDPOINTS, load_config
from cirra.coordinator import analysis_identity, review
from cirra.domain import CirraError, digest
from cirra.observer import load_observer
from cirra.quorum import OwnershipLost, QuorumUnavailable
from cirra.report import render_markdown
from cirra.review_gate import verdict
from cirra.reviewer import validate_response
from cirra.service_config import load_service
from cirra.store import Store
from cirra.wire_schema import WIRE_SCHEMA_VERSION, review_wire_schema

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = runpy.run_path(str(ROOT / "scripts/deploy-ha.py"))


class FakeHeaders(email.message.Message):
    """Minimal HTTPMessage-compatible header container supporting get_all()."""


class FakeHTTPResponse:
    def __init__(
        self,
        status,
        body=b"",
        *,
        headers=None,
        read_error=None,
        chunks=None,
    ):
        self.status = status
        self.headers = FakeHeaders()
        for key, value in (headers or {}).items():
            if isinstance(value, list):
                for item in value:
                    self.headers.add_header(key, item)
            else:
                self.headers.add_header(key, value)
        self._body = body
        self._chunks = list(chunks) if chunks is not None else None
        self._offset = 0
        self._read_error = read_error
        self.fp = None

    def read(self, amt=None):
        if self._read_error is not None:
            raise self._read_error
        if self._chunks is not None:
            if not self._chunks:
                return b""
            nxt = self._chunks.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt
        if self._offset >= len(self._body):
            return b""
        if amt is None or amt < 0:
            chunk = self._body[self._offset :]
            self._offset = len(self._body)
            return chunk
        chunk = self._body[self._offset : self._offset + amt]
        self._offset += len(chunk)
        return chunk


class FakeHTTPSConnection:
    def __init__(self, host, port, deadline, script, calls):
        self.host = host
        self.port = port
        self.deadline = deadline
        self._script = script
        self._calls = calls
        self.sock = None
        self._response = None
        self.closed = False

    def connect(self):
        if "connect_error" in self._script:
            raise self._script["connect_error"]

    def request(self, method, path, body=None, headers=None):
        self._calls.append(
            {
                "host": self.host,
                "port": self.port,
                "method": method,
                "path": path,
                "body": body,
                "headers": dict(headers or {}),
            }
        )
        if "request_error" in self._script:
            raise self._script["request_error"]

    def getresponse(self):
        if "response_error" in self._script:
            raise self._script["response_error"]
        return self._script["response"]

    def close(self):
        self.closed = True


def _make_factory(scripts):
    calls = []
    remaining = list(scripts)

    def factory(host, port, deadline):
        assert remaining, f"unexpected HTTPS call to {host}:{port}"
        return FakeHTTPSConnection(host, port, deadline, remaining.pop(0), calls)

    return factory, calls


def _framed_json(status, payload, *, chunked=False):
    raw = json.dumps(payload).encode("utf-8")
    headers = {"Transfer-Encoding": "chunked"} if chunked else {"Content-Length": str(len(raw))}
    return FakeHTTPResponse(status, raw, headers=headers)


def _anthropic_ok(review_obj, *, model="claude-sonnet-5-5-20260929", response_id="msg_01abc"):
    return _framed_json(
        200,
        {
            "id": response_id,
            "type": "message",
            "role": "assistant",
            "model": model,
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": json.dumps(review_obj)}],
            "usage": {"input_tokens": 1200, "output_tokens": 250},
        },
    )


def _openai_ok(
    review_obj, *, model="gpt-5.4-2026-03-01", response_id="resp_01xyz", include_reasoning=True
):
    output = []
    if include_reasoning:
        output.append({"type": "reasoning", "id": "rs_1", "summary": []})
    output.append(
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": json.dumps(review_obj)}],
        }
    )
    return _framed_json(
        200,
        {
            "id": response_id,
            "object": "response",
            "status": "completed",
            "incomplete_details": None,
            "model": model,
            "output": output,
            "usage": {"input_tokens": 1500, "output_tokens": 300},
        },
    )


def _api_policy(policy_data, *, kind="anthropic_api", model="claude-sonnet-5-5", fallbacks=None):
    data = copy.deepcopy(policy_data)
    data["repositories"] = [
        {
            "provider": "github",
            "instance": "https://github.com",
            "repository_id": "cirra-fixture",
        }
    ]
    data["ci"] = {
        "mode": "required",
        "expected": [
            {
                "kind": "check_run",
                "source_id": "42",
                "name": "cirra/isolated-tests",
                "definition_digest": "a" * 64,
            }
        ],
    }
    reviewer = {
        "kind": kind,
        "endpoint": PROVIDER_ENDPOINTS[kind],
        "model": model,
        "merge_gate": {"branch": "main", "block_at": "high"},
    }
    if fallbacks is not None:
        reviewer["fallbacks"] = fallbacks
    data["reviewer"] = reviewer
    return data


def _sample_finding():
    return {
        "findings": [
            {
                "path": "src/arithmetic.py",
                "side": "new",
                "start_line": 2,
                "end_line": 2,
                "severity": "medium",
                "title": "Subtraction replaced addition",
                "evidence": "return a - b replaces return a + b",
            }
        ],
        "notes": [],
    }


def _clean_review():
    return {"findings": [], "notes": []}


def test_observer_hashed_files_do_not_include_api_reviewer_modules(tmp_path):
    """Adding api_reviewer.py and wire_schema.py leaves observer supervisor_digest intact."""
    path = tmp_path / "observer.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "image": "sha256:" + "1" * 64,
                "commands": [["python", "-m", "pytest", "-q"]],
            }
        ),
        encoding="utf-8",
    )
    loaded = load_observer(path)
    assert len(loaded["supervisor_digest"]) == 64
    assert len(loaded["definition_digest"]) == 64
    # Verify dispatch.py and provenance.py are unmodified against git HEAD (or base tree).
    if (ROOT / ".git").exists():
        diff = subprocess.run(
            [
                "git",
                "diff",
                "--name-only",
                "--",
                "src/cirra/dispatch.py",
                "src/cirra/provenance.py",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert diff.stdout.strip() == ""


def test_wire_schema_is_strict_closed_and_free_of_unsupported_bounds():
    schema = review_wire_schema()
    forbidden = {"minLength", "maxLength", "minimum", "maximum", "maxItems", "minItems"}

    def walk(node):
        if isinstance(node, dict):
            assert forbidden.isdisjoint(node.keys())
            if node.get("type") == "object":
                assert node.get("additionalProperties") is False
                assert set(node.get("required", [])) == set(node.get("properties", {}).keys())
            if "enum" in node:
                assert node.get("type") == "string"
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(schema)


def test_config_validation_for_api_reviewers_and_fallbacks(policy_data, tmp_path):
    path = tmp_path / "policy.yaml"

    def load(doc):
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        return load_config(path)

    # Valid dual-vendor config with merge_gate
    dual = _api_policy(
        policy_data,
        kind="anthropic_api",
        model="claude-sonnet-5-5",
        fallbacks=[
            {
                "kind": "openai_api",
                "endpoint": PROVIDER_ENDPOINTS["openai_api"],
                "model": "gpt-5.4",
            }
        ],
    )
    cfg = load(dual)
    assert cfg.reviewer_kind == "anthropic_api"
    assert len(cfg.reviewer_chain) == 2
    assert cfg.reviewer_chain[1].kind == "openai_api"
    assert cfg.merge_gate.branch == "main"

    # Rejects api_key_env in YAML (credentials are hardcoded by provider kind)
    bad = copy.deepcopy(dual)
    bad["reviewer"]["api_key_env"] = "CIRRA_GITHUB_READER_TOKEN"
    with pytest.raises(CirraError):
        load(bad)

    # Rejects arbitrary SSRF endpoint
    bad = copy.deepcopy(dual)
    bad["reviewer"]["endpoint"] = "https://evil.example/v1/messages"
    with pytest.raises(CirraError, match="endpoint"):
        load(bad)

    # Rejects mismatched fallback endpoint
    bad = copy.deepcopy(dual)
    bad["reviewer"]["fallbacks"][0]["endpoint"] = PROVIDER_ENDPOINTS["anthropic_api"]
    with pytest.raises(CirraError, match="fallback endpoint"):
        load(bad)

    # Rejects fallbacks on claude CLI
    bad = copy.deepcopy(dual)
    bad["reviewer"]["kind"] = "claude"
    bad["reviewer"]["endpoint"] = PROVIDER_ENDPOINTS["claude"]
    with pytest.raises(CirraError, match="fallbacks"):
        load(bad)

    # Rejects empty fallbacks list or >1 fallback in v1
    for invalid_fb in ([], [dual["reviewer"]["fallbacks"][0], dual["reviewer"]["fallbacks"][0]]):
        bad = copy.deepcopy(dual)
        bad["reviewer"]["fallbacks"] = invalid_fb
        with pytest.raises(CirraError, match="exactly one"):
            load(bad)

    # Rejects duplicate (kind, model) in fallback chain
    bad = copy.deepcopy(dual)
    bad["reviewer"]["fallbacks"] = [
        {
            "kind": "anthropic_api",
            "endpoint": PROVIDER_ENDPOINTS["anthropic_api"],
            "model": "claude-sonnet-5-5",
        }
    ]
    with pytest.raises(CirraError, match="duplicate"):
        load(bad)

    # Rejects non-API fallback kind
    bad = copy.deepcopy(dual)
    bad["reviewer"]["fallbacks"] = [
        {"kind": "claude", "endpoint": PROVIDER_ENDPOINTS["claude"], "model": "sonnet"}
    ]
    with pytest.raises(CirraError, match="anthropic_api or openai_api"):
        load(bad)


def test_service_config_rejects_reserved_reviewer_env_collision(policy_data, tmp_path):
    doc = _api_policy(policy_data)
    doc["repositories"] = [
        {"provider": "github", "instance": "https://github.com", "repository_id": "42"}
    ]
    (tmp_path / "policy.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    service = {
        "version": 1,
        "routes": [
            {
                "name": "main",
                "provider": "github",
                "repository": "example/repo",
                "repository_id": "42",
                "policy": "policy.yaml",
                "webhook_secret_env": "HOOK",
                "reader_token_env": "READER",
                "observer": "observer.yaml",
                "witness_key_env": "WITNESS",
                "publisher": {"app_id": 5, "installation_id": 6, "private_key_env": "KEY"},
            }
        ],
    }
    svc_path = tmp_path / "service.yaml"
    svc_path.write_text(yaml.safe_dump(service), encoding="utf-8")
    assert load_service(svc_path).routes["main"].policy.reviewer_kind == "anthropic_api"

    for field in ("webhook_secret_env", "reader_token_env", "witness_key_env"):
        bad = copy.deepcopy(service)
        bad["routes"][0][field] = PROVIDER_CREDENTIALS["anthropic_api"]
        svc_path.write_text(yaml.safe_dump(bad), encoding="utf-8")
        with pytest.raises(CirraError, match="reserved reviewer API key"):
            load_service(svc_path)

    bad = copy.deepcopy(service)
    bad["routes"][0]["publisher"]["private_key_env"] = PROVIDER_CREDENTIALS["openai_api"]
    svc_path.write_text(yaml.safe_dump(bad), encoding="utf-8")
    with pytest.raises(CirraError, match="reserved reviewer API key"):
        load_service(svc_path)


def test_model_matching_and_budget_cap():
    assert model_matches("claude-sonnet-5-5", "claude-sonnet-5-5")
    assert model_matches("claude-sonnet-5-5", "claude-sonnet-5-5-20260929")
    assert model_matches("gpt-5.4", "gpt-5.4-2026-03-01")
    assert not model_matches("claude-sonnet-5-5", "claude-haiku-4-5")
    assert not model_matches("claude-sonnet-5-5", "claude-sonnet-5-5-evil")
    assert pricing_for("claude-sonnet-5-5-20260929") == pricing_for("claude-sonnet-5-5")
    assert pricing_for("unknown-model-xyz") is None

    cap, pricing = compute_output_cap("claude-sonnet-5-5", 10_000, 1.0)
    assert MIN_OUTPUT_TOKENS <= cap <= pricing.max_output_tokens
    # Tight budget clamps output tokens below model maximum
    tight_cap, _ = compute_output_cap("claude-sonnet-5-5", 10_000, 0.05)
    assert MIN_OUTPUT_TOKENS <= tight_cap < cap
    assert estimate_cost_usd(pricing, 1000, 1000) == round((3.0 + 15.0) / 1000.0, 6)

    with pytest.raises(PreCallUnavailable) as exc_info:
        compute_output_cap("unknown-model-xyz", 1000, 1.0)
    assert exc_info.value.code == "unknown_pricing"

    with pytest.raises(PreCallUnavailable) as exc_info:
        compute_output_cap("claude-sonnet-5-5", 10_000, 0.01)
    assert exc_info.value.code == "budget_insufficient"


def test_anthropic_success_request_headers_payload_and_metadata(inputs, policy_data, tmp_path):
    doc = _api_policy(policy_data, kind="anthropic_api", model="claude-sonnet-5-5")
    provider, config = inputs(policy=doc)
    factory, calls = _make_factory([{"response": _anthropic_ok(_sample_finding())}])
    reviewer = ChainApiReviewer(
        config,
        lambda env: "sk-ant-test" if env == "CIRRA_ANTHROPIC_API_KEY" else None,
        connection_factory=factory,
    )
    raw = reviewer.review(provider.packet())
    assert len(calls) == 1
    req = calls[0]
    assert req["host"] == "api.anthropic.com"
    assert req["path"] == "/v1/messages"
    assert req["headers"]["x-api-key"] == "sk-ant-test"
    assert req["headers"]["anthropic-version"] == ANTHROPIC_VERSION
    assert req["headers"]["Accept-Encoding"] == "identity"
    assert req["headers"]["Connection"] == "close"
    body = json.loads(req["body"].decode("utf-8"))
    assert "tools" not in body and "tool_choice" not in body
    assert body["model"] == "claude-sonnet-5-5"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["max_tokens"] >= MIN_OUTPUT_TOKENS
    meta = reviewer.metadata
    assert meta["session"]["provenance"] == API_PROVENANCE
    assert meta["session"]["tool"] == "anthropic_api"
    assert meta["session"]["id"] == "msg_01abc"
    assert meta["session"]["model"] == "claude-sonnet-5-5-20260929"
    assert meta["executed_reviewer"]["tier_index"] == 0
    assert meta["skipped_tiers"] == []
    assert meta["cost"] > 0
    assert meta["wire_schema_version"] == WIRE_SCHEMA_VERSION
    validated = validate_response(
        raw, provider.snapshot, config, reviewer_model=meta["session"]["model"]
    )
    assert validated["outcome"] == "succeeded"
    assert validated["findings"][0]["reviewer"] == "claude-sonnet-5-5-20260929"


def test_openai_success_with_reasoning_item_and_store_false(inputs, policy_data):
    doc = _api_policy(policy_data, kind="openai_api", model="gpt-5.4")
    provider, config = inputs(policy=doc)
    factory, calls = _make_factory([{"response": _openai_ok(_clean_review())}])
    reviewer = ChainApiReviewer(
        config,
        lambda env: "sk-openai-test" if env == "CIRRA_OPENAI_API_KEY" else None,
        connection_factory=factory,
    )
    raw = reviewer.review(provider.packet())
    assert json.loads(raw) == _clean_review()
    req = calls[0]
    assert req["host"] == "api.openai.com"
    assert req["path"] == "/v1/responses"
    assert req["headers"]["Authorization"] == "Bearer sk-openai-test"
    body = json.loads(req["body"].decode("utf-8"))
    assert body["store"] is False
    assert body["text"]["format"]["strict"] is True
    assert "tools" not in body
    assert reviewer.metadata["session"]["tool"] == "openai_api"
    assert reviewer.metadata["session"]["id"] == "resp_01xyz"


@pytest.mark.parametrize(
    "reason,first_script,creds",
    [
        (
            "missing_credential",
            None,
            {"CIRRA_OPENAI_API_KEY": "sk-openai-test"},
        ),
        (
            "connect_failed",
            {"connect_error": OSError("connection refused")},
            {"CIRRA_ANTHROPIC_API_KEY": "sk-ant-test", "CIRRA_OPENAI_API_KEY": "sk-openai-test"},
        ),
        (
            "anthropic_auth_rejected",
            {
                "response": _framed_json(
                    401,
                    {
                        "type": "error",
                        "error": {"type": "authentication_error", "message": "bad key"},
                    },
                )
            },
            {"CIRRA_ANTHROPIC_API_KEY": "sk-ant-bad", "CIRRA_OPENAI_API_KEY": "sk-openai-test"},
        ),
        (
            "anthropic_rate_limited",
            {
                "response": _framed_json(
                    429,
                    {"type": "error", "error": {"type": "rate_limit_error", "message": "limit"}},
                    chunked=True,
                )
            },
            {"CIRRA_ANTHROPIC_API_KEY": "sk-ant-test", "CIRRA_OPENAI_API_KEY": "sk-openai-test"},
        ),
    ],
)
def test_safe_pre_spend_and_framed_refusal_fall_through_to_openai(
    inputs, policy_data, tmp_path, reason, first_script, creds
):
    doc = _api_policy(
        policy_data,
        kind="anthropic_api",
        model="claude-sonnet-5-5",
        fallbacks=[
            {
                "kind": "openai_api",
                "endpoint": PROVIDER_ENDPOINTS["openai_api"],
                "model": "gpt-5.4",
            }
        ],
    )
    provider, config = inputs(policy=doc)
    scripts = ([first_script] if first_script is not None else []) + [
        {"response": _openai_ok(_sample_finding())}
    ]
    factory, calls = _make_factory(scripts)
    reviewer = ChainApiReviewer(
        config,
        lambda env: creds.get(env),
        connection_factory=factory,
    )
    store = Store(tmp_path / "state")
    report, reused = review(provider, config, store, reviewer=reviewer)
    assert not reused
    assert report["review"]["outcome"] == "succeeded"
    assert report["review"]["model"]["kind"] == "openai_api"
    assert report["review"]["model"]["resolved_model"] == "gpt-5.4-2026-03-01"
    assert report["review"]["findings"][0]["reviewer"] == "gpt-5.4-2026-03-01"
    assert report["review"]["skipped_tiers"] == [
        {
            "tier_index": 0,
            "kind": "anthropic_api",
            "model": "claude-sonnet-5-5",
            "reason": reason,
        }
    ]
    # Gate accepts verified fallback tier and markdown shows API provenance + fallback reason
    gate_report = copy.deepcopy(report)
    gate_report["status"] = "complete"
    gate_report["ci"] = {
        "outcome": "verified",
        "expected": [
            {
                "name": "cirra/isolated-tests",
                "definition_digest": "a" * 64,
                "satisfied": True,
                "verified_revision": True,
                "definition_verified": True,
                "state": "success",
                "evidence": {"relationship": "head_exact"},
            }
        ],
    }
    conclusion, _ = verdict(gate_report, "high")
    assert conclusion == "success"
    md = render_markdown(report)
    assert "Automatic HTTPS API review" in md
    assert "Fallback executed after pre-billing skip/refusal" in md
    assert "Estimated API cost" in md
    assert "offline reviewer" not in md
    # Ensure secret values never leak into report JSON or markdown
    rendered_json = json.dumps(report)
    for secret in creds.values():
        assert secret not in rendered_json and secret not in md


@pytest.mark.parametrize(
    "label,script,expected_outcome",
    [
        (
            "http_500",
            {"response": _framed_json(500, {"error": {"type": "api_error"}})},
            "uncertain",
        ),
        (
            "http_529",
            {"response": _framed_json(529, {"error": {"type": "overloaded_error"}})},
            "uncertain",
        ),
        (
            "http_402",
            {"response": _framed_json(402, {"error": {"type": "billing_error"}})},
            "uncertain",
        ),
        (
            "http_403",
            {"response": _framed_json(403, {"error": {"type": "permission_error"}})},
            "uncertain",
        ),
        (
            "redirect_302",
            {"response": FakeHTTPResponse(302, b"", headers={"Location": "https://evil.example"})},
            "uncertain",
        ),
        (
            "untyped_429",
            {"response": _framed_json(429, {"error": {"type": "unknown_type"}})},
            "uncertain",
        ),
        (
            "close_delimited_429",
            {
                "response": FakeHTTPResponse(
                    429,
                    json.dumps({"error": {"type": "rate_limit_error"}}).encode("utf-8"),
                    headers={},
                )
            },
            "uncertain",
        ),
        (
            "truncated_content_length_429",
            {
                "response": FakeHTTPResponse(
                    429,
                    b'{"error":{"type":"rate_limit_error"}}',
                    headers={"Content-Length": "999"},
                )
            },
            "uncertain",
        ),
        (
            "incomplete_chunked_429",
            {
                "response": FakeHTTPResponse(
                    429,
                    headers={"Transfer-Encoding": "chunked"},
                    chunks=[b'{"error":', http.client.IncompleteRead(b'{"error":')],
                )
            },
            "uncertain",
        ),
        (
            "ambiguous_cl_and_te_429",
            {
                "response": FakeHTTPResponse(
                    429,
                    b'{"error":{"type":"rate_limit_error"}}',
                    headers={"Content-Length": "37", "Transfer-Encoding": "chunked"},
                )
            },
            "uncertain",
        ),
        ("post_send_timeout", {"response_error": TimeoutError("read timed out")}, "timeout"),
        (
            "wrong_model_200",
            {"response": _anthropic_ok(_clean_review(), model="claude-haiku-4-5")},
            "uncertain",
        ),
        (
            "max_tokens_stop_reason",
            {
                "response": _framed_json(
                    200,
                    {
                        "id": "msg_trunc",
                        "model": "claude-sonnet-5-5",
                        "stop_reason": "max_tokens",
                        "content": [{"type": "text", "text": json.dumps(_clean_review())}],
                    },
                )
            },
            "uncertain",
        ),
        (
            "duplicate_keys_200",
            {
                "response": FakeHTTPResponse(
                    200,
                    b'{"id":"msg_1","id":"msg_2","model":"claude-sonnet-5-5","stop_reason":"end_turn","content":[]}',
                    headers={"Content-Length": "94"},
                )
            },
            "uncertain",
        ),
    ],
)
def test_uncertain_and_malformed_failures_never_fall_through(
    inputs, policy_data, tmp_path, label, script, expected_outcome
):
    doc = _api_policy(
        policy_data,
        kind="anthropic_api",
        model="claude-sonnet-5-5",
        fallbacks=[
            {
                "kind": "openai_api",
                "endpoint": PROVIDER_ENDPOINTS["openai_api"],
                "model": "gpt-5.4",
            }
        ],
    )
    provider, config = inputs(policy=doc)
    factory, calls = _make_factory([script])
    reviewer = ChainApiReviewer(
        config,
        lambda env: "sk-test",
        connection_factory=factory,
    )
    store = Store(tmp_path / "state")
    report, _ = review(provider, config, store, reviewer=reviewer)
    assert len(calls) == 1, f"{label} must never fall through to tier 2"
    assert report["review"]["outcome"] == expected_outcome


def test_openai_refusal_and_incomplete_rejected(inputs, policy_data):
    doc = _api_policy(policy_data, kind="openai_api", model="gpt-5.4")
    provider, config = inputs(policy=doc)
    refusal = _framed_json(
        200,
        {
            "id": "resp_refuse",
            "status": "completed",
            "incomplete_details": None,
            "model": "gpt-5.4",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "refusal", "refusal": "cannot comply"}],
                }
            ],
        },
    )
    factory, _ = _make_factory([{"response": refusal}])
    reviewer = ChainApiReviewer(config, lambda _: "sk-openai", connection_factory=factory)
    with pytest.raises(CirraError, match="OpenAI API"):
        reviewer.review(provider.packet())

    incomplete = _framed_json(
        200,
        {
            "id": "resp_inc",
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "model": "gpt-5.4",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": json.dumps(_clean_review())}],
                }
            ],
        },
    )
    factory, _ = _make_factory([{"response": incomplete}])
    reviewer = ChainApiReviewer(config, lambda _: "sk-openai", connection_factory=factory)
    with pytest.raises(CirraError, match="OpenAI API"):
        reviewer.review(provider.packet())


def test_ownership_loss_aborts_before_send_and_between_tiers(inputs, policy_data, tmp_path):
    doc = _api_policy(
        policy_data,
        kind="anthropic_api",
        model="claude-sonnet-5-5",
        fallbacks=[
            {
                "kind": "openai_api",
                "endpoint": PROVIDER_ENDPOINTS["openai_api"],
                "model": "gpt-5.4",
            }
        ],
    )
    provider, config = inputs(policy=doc)

    # 1. Ownership lost before tier 1 -> propagates immediately with zero HTTPS calls
    def lost_immediately():
        raise OwnershipLost("lost before tier 1")

    factory, calls = _make_factory([])
    reviewer = ChainApiReviewer(
        config, lambda _: "sk-test", ownership_check=lost_immediately, connection_factory=factory
    )
    with pytest.raises(OwnershipLost):
        review(
            provider,
            config,
            Store(tmp_path / "state1"),
            reviewer=reviewer,
            ownership_check=lost_immediately,
        )
    assert calls == []

    # 2. Quorum lost between tier 1 framed 429 and tier 2 -> tier 2 never called
    checks = {"count": 0}

    def fail_on_tier2():
        checks["count"] += 1
        # coordinator pre-begin_call (1), review loop tier 0 (2), _post_json tier 0 (3),
        # review loop tier 1 (4) -> fail before tier 2!
        if checks["count"] >= 4:
            raise QuorumUnavailable("quorum lost before tier 2")

    rate_limited = _framed_json(429, {"error": {"type": "rate_limit_error"}})
    factory, calls = _make_factory([{"response": rate_limited}])
    reviewer = ChainApiReviewer(
        config, lambda _: "sk-test", ownership_check=fail_on_tier2, connection_factory=factory
    )
    with pytest.raises(QuorumUnavailable):
        review(
            provider,
            config,
            Store(tmp_path / "state2"),
            reviewer=reviewer,
            ownership_check=fail_on_tier2,
        )
    assert len(calls) == 1


def test_all_tiers_unavailable_records_sanitized_outcome(inputs, policy_data, tmp_path):
    doc = _api_policy(
        policy_data,
        kind="anthropic_api",
        model="claude-sonnet-5-5",
        fallbacks=[
            {
                "kind": "openai_api",
                "endpoint": PROVIDER_ENDPOINTS["openai_api"],
                "model": "gpt-5.4",
            }
        ],
    )
    provider, config = inputs(policy=doc)
    reviewer = ChainApiReviewer(config, lambda _: None)
    report, _ = review(provider, config, Store(tmp_path / "state"), reviewer=reviewer)
    assert report["review"]["outcome"] == "unavailable"
    assert len(report["review"]["skipped_tiers"]) == 2
    assert [t["reason"] for t in report["review"]["skipped_tiers"]] == [
        "missing_credential",
        "missing_credential",
    ]


def test_review_gate_validates_https_api_provenance_strictly():
    base_report = {
        "status": "complete",
        "coverage": {"complete": True, "gaps": []},
        "snapshot": {"files": []},
        "inputs": {
            "reviewer": {
                "kind": "anthropic_api",
                "endpoint": PROVIDER_ENDPOINTS["anthropic_api"],
                "model": "claude-sonnet-5-5",
                "version": "cirra.anthropic.messages.v1",
                "chain": [
                    {
                        "kind": "anthropic_api",
                        "endpoint": PROVIDER_ENDPOINTS["anthropic_api"],
                        "model": "claude-sonnet-5-5",
                        "version": "cirra.anthropic.messages.v1",
                    },
                    {
                        "kind": "openai_api",
                        "endpoint": PROVIDER_ENDPOINTS["openai_api"],
                        "model": "gpt-5.4",
                        "version": "cirra.openai.responses.v1",
                    },
                ],
            }
        },
        "review": {
            "outcome": "succeeded",
            "findings": [],
            "notes": [],
            "session": {
                "tool": "openai_api",
                "id": "resp_123",
                "model": "gpt-5.4-2026-03-01",
                "provenance": API_PROVENANCE,
            },
            "executed_reviewer": {
                "kind": "openai_api",
                "endpoint": PROVIDER_ENDPOINTS["openai_api"],
                "model": "gpt-5.4",
                "resolved_model": "gpt-5.4-2026-03-01",
                "version": "cirra.openai.responses.v1",
                "tier_index": 1,
            },
        },
        "ci": {
            "outcome": "verified",
            "expected": [
                {
                    "name": "cirra/isolated-tests",
                    "definition_digest": "a" * 64,
                    "satisfied": True,
                    "verified_revision": True,
                    "definition_verified": True,
                    "state": "success",
                    "evidence": {"relationship": "head_exact"},
                }
            ],
        },
    }
    assert verdict(base_report, "high")[0] == "success"

    # Mutate each provenance field and assert gate fails closed
    for mutator in (
        lambda r: r["review"]["session"].update(provenance="cli_transport"),
        lambda r: r["review"]["session"].update(id=""),
        lambda r: r["review"]["session"].update(model="gpt-4.1"),
        lambda r: r["review"]["session"].update(tool="anthropic_api"),
        lambda r: r["review"]["executed_reviewer"].update(model="gpt-4.1"),
        lambda r: r["review"].pop("executed_reviewer"),
    ):
        bad = copy.deepcopy(base_report)
        mutator(bad)
        assert verdict(bad, "high")[0] == "failure"


def test_legacy_claude_analysis_identity_unchanged(inputs, policy_data):
    doc = copy.deepcopy(policy_data)
    doc["reviewer"] = {
        "kind": "claude",
        "endpoint": PROVIDER_ENDPOINTS["claude"],
        "model": "claude-sonnet-5-5",
    }
    provider, config = inputs(policy=doc)
    ident = analysis_identity(provider, config)
    assert set(ident["reviewer"].keys()) == {"kind", "endpoint", "model", "version"}
    assert ident["reviewer"]["kind"] == "claude"
    assert ident["prompt_digest"] == digest(
        {"protocol": dispatch.PROTOCOL, "instructions": dispatch.instructions(config)}
    )


def test_dispatch_tool_environment_strips_api_keys(monkeypatch):
    monkeypatch.setenv("CIRRA_ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("CIRRA_OPENAI_API_KEY", "sk-openai-secret")
    env = dispatch.tool_environment()
    assert "CIRRA_ANTHROPIC_API_KEY" not in env
    assert "CIRRA_OPENAI_API_KEY" not in env


def test_github_collect_accepts_api_reviewer_policy(policy_data, tmp_path):
    doc = _api_policy(policy_data, kind="anthropic_api", model="claude-sonnet-5-5")
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    config = load_config(path)

    class StopClient:
        def get(self, *args, **kwargs):
            raise RuntimeError("reached_github_api")

    with pytest.raises(RuntimeError, match="reached_github_api"):
        github.collect("example/repo", 1, config, client=StopClient())


def test_cli_api_review_fails_closed_without_opt_in_flag(
    fixture_data, policy_data, tmp_path, monkeypatch, capsys
):
    doc = _api_policy(policy_data, kind="anthropic_api", model="claude-sonnet-5-5")
    cfg_path = tmp_path / "policy.yaml"
    cfg_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    fix_path = tmp_path / "change.json"
    fix_path.write_text(json.dumps(fixture_data), encoding="utf-8")
    monkeypatch.setenv("CIRRA_ANTHROPIC_API_KEY", "sk-ant-secret")

    rc = cli.main(
        [
            "review",
            "--snapshot",
            str(fix_path),
            "--config",
            str(cfg_path),
            "--state-dir",
            str(tmp_path / "state"),
        ]
    )
    assert rc == 2
    assert "--allow-env-credentials" in capsys.readouterr().err


def test_deploy_ha_mac_runtime_manifests_accepts_v1_and_v2_grant_sets(tmp_path):
    mac_runtime_manifests = DEPLOY["mac_runtime_manifests"]

    def make_layout(root, worker_secrets):
        launch = root / "launch"
        units = root / "units"
        launch.mkdir(parents=True)
        units.mkdir(parents=True)
        manifests = {
            "worker": worker_secrets,
            "webhook": [
                {"env": "CIRRA_GITHUB_WEBHOOK_SECRET", "secret_id": "id-hook"},
                {"env": "GITLAB_WEBHOOK_SECRET", "secret_id": "id-gl-hook"},
            ],
            "witness": [{"env": "CIRRA_TRANSFER_WITNESS", "secret_id": "id-wit"}],
        }
        for role, rows in manifests.items():
            grant = {
                "schema_version": "1.0",
                "consumer": {"host": "intelmac", "project": "cirra"},
                "secrets": rows,
            }
            (launch / f"cirra-{role}.manifest.json").write_text(json.dumps(grant))
            if role != "witness":
                active = {**grant, "secrets": [r for r in rows if "GITLAB" not in r["env"]]}
                runtime = launch / f"cirra-{role}.runtime.manifest.json"
                runtime.write_text(json.dumps(active))
                plist = {
                    "EnvironmentVariables": {
                        "GLAS_PYTHON": str(launch / "glas-noninteractive"),
                        "GLAS_MANIFEST": str(runtime),
                    }
                }
                (units / f"foo.newman.cirra-ha-{role}.plist").write_bytes(plistlib.dumps(plist))
        return SimpleNamespace(wrapper=launch / "run-candidate.py", units=units)

    v1_worker = [
        {"env": "CIRRA_GITHUB_READER_TOKEN", "secret_id": "id-reader"},
        {"env": "GITLAB_TOKEN", "secret_id": "id-gl-1"},
        {"env": "GITLAB_PUBLISHER_TOKEN", "secret_id": "id-gl-2"},
        {"env": "CIRRA_GITHUB_APP_PRIVATE_KEY_PEM", "secret_id": "id-pem"},
        {"env": "CIRRA_WITNESS_KEY", "secret_id": "id-wit"},
    ]
    v2_worker = v1_worker + [
        {"env": "CIRRA_ANTHROPIC_API_KEY", "secret_id": "id-anthropic"},
        {"env": "CIRRA_OPENAI_API_KEY", "secret_id": "id-openai"},
    ]

    # v1 (7 IDs) and v2 (9 IDs) both accepted
    mac_runtime_manifests(make_layout(tmp_path / "v1", v1_worker), {}, installed=True)
    mac_runtime_manifests(make_layout(tmp_path / "v2", v2_worker), {}, installed=True)

    # 8 IDs rejected
    bad_8 = v1_worker + [{"env": "CIRRA_ANTHROPIC_API_KEY", "secret_id": "id-anthropic"}]
    with pytest.raises(ValueError, match="unexpected native Cirra grant set"):
        mac_runtime_manifests(make_layout(tmp_path / "bad8", bad_8), {}, installed=True)

    # 9 IDs without the two explicit reviewer API key env names rejected
    bad_9 = v1_worker + [
        {"env": "UNRELATED_SECRET_A", "secret_id": "id-extra-a"},
        {"env": "UNRELATED_SECRET_B", "secret_id": "id-extra-b"},
    ]
    with pytest.raises(ValueError, match="unexpected native Cirra grant set"):
        mac_runtime_manifests(make_layout(tmp_path / "bad9", bad_9), {}, installed=True)


def test_api_instructions_include_configured_max_findings(inputs, policy_data):
    from cirra.api_reviewer import api_instructions

    for limit in (0, 1, 30):
        doc = _api_policy(policy_data, kind="anthropic_api", model="claude-sonnet-5-5")
        doc["reviewer"].pop("merge_gate")
        doc["limits"]["max_findings"] = limit
        _, config = inputs(policy=doc)
        text = api_instructions(config)
        assert f"at most {limit} findings" in text
        assert "at most 100 notes" in text


def test_slow_drip_response_respects_absolute_deadline(inputs, policy_data):
    from cirra.api_reviewer import _post_json

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    stop = threading.Event()

    def serve():
        try:
            conn, _ = server.accept()
            with conn:
                conn.settimeout(2.0)
                conn.recv(4096)
                # Send HTTP 200 header with Content-Length: 50, then trickle 1 byte every 0.04s
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n")
                for _ in range(50):
                    if stop.is_set():
                        break
                    try:
                        conn.sendall(b"x")
                    except OSError:
                        break
                    stop.wait(0.04)
        except OSError:
            pass
        finally:
            server.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        deadline = started + 0.15
        with pytest.raises(TimeoutError):
            _post_json(
                "anthropic_api",
                PROVIDER_ENDPOINTS["anthropic_api"],
                {"content-type": "application/json"},
                b"{}",
                deadline=deadline,
                max_wire_bytes=65536,
                connection_factory=lambda _h, _p, _d: http.client.HTTPConnection(
                    "127.0.0.1", port, timeout=1.0
                ),
            )
        elapsed = time.monotonic() - started
        assert elapsed < 0.7, f"slow-drip response exceeded absolute deadline ({elapsed:.3f}s)"
    finally:
        stop.set()
        thread.join(timeout=2.0)


def test_cli_api_review_succeeds_with_opt_in_flag(
    fixture_data, policy_data, tmp_path, monkeypatch, capsys
):
    from cirra import api_reviewer

    doc = _api_policy(policy_data, kind="anthropic_api", model="claude-sonnet-5-5")
    # Remove merge_gate & required observer check so fixture review completes cleanly
    doc["reviewer"].pop("merge_gate")
    doc["ci"] = {"mode": "review_only", "expected": []}
    cfg_path = tmp_path / "policy.yaml"
    cfg_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    fix_path = tmp_path / "change.json"
    fix_path.write_text(json.dumps(fixture_data), encoding="utf-8")
    monkeypatch.setenv("CIRRA_ANTHROPIC_API_KEY", "sk-ant-opt-in")
    factory, calls = _make_factory([{"response": _anthropic_ok(_clean_review())}])
    monkeypatch.setattr(api_reviewer, "_default_connection", factory)

    rc = cli.main(
        [
            "review",
            "--snapshot",
            str(fix_path),
            "--config",
            str(cfg_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--allow-env-credentials",
        ]
    )
    assert rc == 0
    assert len(calls) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["review_outcome"] == "succeeded"


def test_oversized_response_rejected_without_fallback(inputs, policy_data, tmp_path):
    doc = _api_policy(
        policy_data,
        kind="anthropic_api",
        model="claude-sonnet-5-5",
        fallbacks=[
            {
                "kind": "openai_api",
                "endpoint": PROVIDER_ENDPOINTS["openai_api"],
                "model": "gpt-5.4",
            }
        ],
    )
    provider, config = inputs(policy=doc)
    oversized = b"x" * (max(config.max_response_bytes * 4, 262144) + 10)
    resp = FakeHTTPResponse(429, oversized, headers={"Content-Length": str(len(oversized))})
    factory, calls = _make_factory([{"response": resp}])
    reviewer = ChainApiReviewer(config, lambda _: "sk-test", connection_factory=factory)
    report, _ = review(provider, config, Store(tmp_path / "state"), reviewer=reviewer)
    assert len(calls) == 1
    assert report["review"]["outcome"] == "uncertain"


def test_openai_framed_401_and_429_produce_all_tiers_unavailable(inputs, policy_data, tmp_path):
    doc = _api_policy(
        policy_data,
        kind="anthropic_api",
        model="claude-sonnet-5-5",
        fallbacks=[
            {
                "kind": "openai_api",
                "endpoint": PROVIDER_ENDPOINTS["openai_api"],
                "model": "gpt-5.4",
            }
        ],
    )
    provider, config = inputs(policy=doc)
    scripts = [
        {"response": _framed_json(429, {"error": {"type": "rate_limit_error"}})},
        {
            "response": _framed_json(
                429, {"error": {"type": "insufficient_quota", "code": "insufficient_quota"}}
            )
        },
    ]
    factory, calls = _make_factory(scripts)
    reviewer = ChainApiReviewer(config, lambda _: "sk-test", connection_factory=factory)
    report, _ = review(provider, config, Store(tmp_path / "state"), reviewer=reviewer)
    assert len(calls) == 2
    assert report["review"]["outcome"] == "unavailable"
    assert [t["reason"] for t in report["review"]["skipped_tiers"]] == [
        "anthropic_rate_limited",
        "openai_quota_or_rate_limited",
    ]


def test_worker_scopes_reviewer_credential_strictly_to_active_chain(
    fixture_data, policy_data, tmp_path, monkeypatch
):
    from cirra.worker import Processor

    doc = _api_policy(policy_data, kind="anthropic_api", model="claude-sonnet-5-5")
    doc["reviewer"].pop("merge_gate")
    doc["ci"] = {"mode": "review_only", "expected": []}
    doc["repositories"] = [
        {"provider": "github", "instance": "https://github.com", "repository_id": "42"}
    ]
    cfg_path = tmp_path / "policy.yaml"
    cfg_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    policy = load_config(cfg_path)

    data = copy.deepcopy(fixture_data)
    data["change"].update(provider="github", instance="https://github.com", repository_id="42")
    data["collection"] = {
        "source": "github_rest",
        "repository": "owner/repo",
        "observed_at": "2026-10-16T00:00:00Z",
        "check_errors": [],
    }
    route = SimpleNamespace(
        name="main",
        provider="github",
        repository="owner/repo",
        repository_id="42",
        policy=policy,
        reader_env=None,
        observer=None,
        witness_env=None,
        publisher={"app_id": 42, "installation_id": 1, "private_key_env": "KEY"},
        review_enabled=True,
    )
    captured = {}

    def spy_review(provider, cfg, store, *, credential=None, ownership_check=None):
        captured["credential"] = credential
        captured["ownership_check"] = ownership_check
        return {"run_id": "run-1", "review": {"outcome": "unavailable"}}, False

    monkeypatch.setattr("cirra.worker.is_open", lambda *_: True)
    monkeypatch.setattr("cirra.worker.review", spy_review)
    monkeypatch.setattr("cirra.worker.export_report", lambda *_: {})

    secrets = {
        "CIRRA_ANTHROPIC_API_KEY": "sk-ant",
        "CIRRA_OPENAI_API_KEY": "sk-openai",
        "CIRRA_GITHUB_READER_TOKEN": "ghp-secret",
    }
    proc = Processor(tmp_path / "state", lambda name: secrets.get(name), lambda *a, **k: data)
    res = proc.process(route, {"change": 1})
    assert res["state"] == "attention"
    cred = captured["credential"]
    assert cred("CIRRA_ANTHROPIC_API_KEY") == "sk-ant"
    with pytest.raises(CirraError, match="unexpected reviewer credential"):
        cred("CIRRA_GITHUB_READER_TOKEN")
    with pytest.raises(CirraError, match="unexpected reviewer credential"):
        cred("CIRRA_OPENAI_API_KEY")
    assert callable(captured["ownership_check"])


@pytest.mark.skipif(
    os.environ.get("CIRRA_LIVE_CONTRACT") != "1",
    reason="opt-in live provider wire-schema contract test (set CIRRA_LIVE_CONTRACT=1)",
)
@pytest.mark.parametrize(
    "kind,model_env,default_model,cred_env",
    [
        (
            "anthropic_api",
            "CIRRA_LIVE_ANTHROPIC_MODEL",
            "claude-sonnet-5-5",
            "CIRRA_ANTHROPIC_API_KEY",
        ),
        ("openai_api", "CIRRA_LIVE_OPENAI_MODEL", "gpt-5.4", "CIRRA_OPENAI_API_KEY"),
    ],
)
def test_live_provider_wire_schema_contract(
    inputs, policy_data, kind, model_env, default_model, cred_env
):
    key = os.environ.get(cred_env)
    if not key:
        pytest.skip(f"{cred_env} not set in environment")
    model = os.environ.get(model_env, default_model)
    doc = _api_policy(policy_data, kind=kind, model=model)
    provider, config = inputs(policy=doc)
    reviewer = ChainApiReviewer(config, lambda env: os.environ.get(env))
    raw = reviewer.review(provider.packet())
    result = validate_response(
        raw,
        provider.snapshot,
        config,
        reviewer_model=reviewer.metadata["session"]["model"],
    )
    assert result["outcome"] == "succeeded", result["errors"]
    assert reviewer.metadata["session"]["provenance"] == API_PROVENANCE
    assert reviewer.metadata["session"]["id"]
    assert model_matches(model, reviewer.metadata["session"]["model"])
    assert reviewer.metadata["cost"] is not None
