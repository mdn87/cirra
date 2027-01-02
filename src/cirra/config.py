"""Load explicitly selected operator policy; never discover policy inside a change."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from cirra.audit import SEVERITIES, AuditPolicy, load_audit_policy
from cirra.domain import CirraError, fields, number, string

REVIEW_OUTPUTS = ("cirra/review", "cirra/code-review")
DEFAULT_INTERMEDIATE_COMPARISONS = 32
API_REVIEWERS = ("anthropic_api", "openai_api")
AUTOMATIC_REVIEWERS = ("claude", *API_REVIEWERS)
PROVIDER_ENDPOINTS = {
    "fake": "fake://local",
    "session": "session://manual",
    "claude": "cli://claude",
    "anthropic_api": "https://api.anthropic.com/v1/messages",
    "openai_api": "https://api.openai.com/v1/responses",
}
PROVIDER_CREDENTIALS = {
    "anthropic_api": "CIRRA_ANTHROPIC_API_KEY",
    "openai_api": "CIRRA_OPENAI_API_KEY",
}


@dataclass(frozen=True)
class ReviewerTier:
    kind: str
    endpoint: str
    model: str


@dataclass(frozen=True)
class MergeGate:
    branch: str
    block_at: str
    max_intermediate_comparisons: int = DEFAULT_INTERMEDIATE_COMPARISONS


class UniqueLoader(yaml.SafeLoader):
    pass


def unique_mapping(loader, node):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if not isinstance(key, str) or key in mapping:
            raise CirraError("policy keys must be unique strings")
        mapping[key] = loader.construct_object(value_node)
    return mapping


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


@dataclass(frozen=True)
class Config:
    path: str
    digest: str
    repositories: tuple[dict, ...]
    ci_mode: str
    expected_checks: tuple[dict, ...]
    reviewer_kind: str
    reviewer_endpoint: str
    model: str
    max_diff_bytes: int
    max_response_bytes: int
    max_findings: int
    claim_ttl_seconds: float
    wait_seconds: float
    review_timeout_seconds: float = 180
    review_budget_usd: float = 1
    audit: AuditPolicy | None = None
    merge_gate: MergeGate | None = None
    fallbacks: tuple[ReviewerTier, ...] = ()

    @property
    def reviewer_chain(self):
        return (
            ReviewerTier(self.reviewer_kind, self.reviewer_endpoint, self.model),
            *self.fallbacks,
        )


def load_config(path):
    path = Path(path).resolve()
    raw = path.read_bytes()
    if len(raw) > 65536:
        raise CirraError("operator policy exceeds 64 KiB")
    try:
        data = yaml.load(raw.decode("utf-8"), Loader=UniqueLoader)
    except (yaml.YAMLError, UnicodeError, RecursionError) as exc:
        raise CirraError("operator policy is not valid safe YAML") from exc
    fields(data, ["version", "repositories", "ci", "reviewer", "limits"], ["audit"], label="policy")
    if type(data["version"]) is not int or data["version"] != 1:
        raise CirraError("only policy version 1 is supported")
    repositories = data["repositories"]
    if not isinstance(repositories, list) or not repositories:
        raise CirraError("repositories must be an explicit nonempty allowlist")
    for repo in repositories:
        fields(repo, ["provider", "instance", "repository_id"], label="repository")
        for name, value in repo.items():
            string(value, name)
    ci = fields(data["ci"], ["mode", "expected"], label="ci")
    if ci["mode"] not in ("required", "review_only") or not isinstance(ci["expected"], list):
        raise CirraError("ci requires mode required/review_only and an expected list")
    if bool(ci["expected"]) != (ci["mode"] == "required"):
        raise CirraError("required mode needs checks; an empty list requires review_only mode")
    identities = set()
    for check in ci["expected"]:
        fields(check, ["kind", "source_id", "name"], ["definition_digest"], label="expected check")
        if "definition_digest" in check and not re.fullmatch(
            r"[a-f0-9]{64}", str(check["definition_digest"])
        ):
            raise CirraError("CI definition_digest must be a lowercase SHA-256 digest")
        if check["kind"] not in ("check_run", "commit_status", "pipeline_job", "observer_run"):
            raise CirraError("unsupported expected check kind")
        if check["kind"] == "observer_run" and (
            check["source_id"] != "cirra/docker" or "definition_digest" not in check
        ):
            raise CirraError("local observer checks must pin cirra/docker and its definition")
        for name, value in check.items():
            string(value, name)
        if check["source_id"] in ("not_exposed", "unknown"):
            raise CirraError("expected checks need an exposed native source identity")
        identity = (check["kind"], check["source_id"], check["name"])
        if identity in identities or check["name"] in REVIEW_OUTPUTS:
            raise CirraError("duplicate expected check or Cirra's own output in policy")
        identities.add(identity)
    reviewer = fields(
        data["reviewer"],
        ["kind", "endpoint", "model"],
        ["merge_gate", "fallbacks"],
        label="reviewer",
    )
    if not isinstance(reviewer["kind"], str) or reviewer["kind"] not in PROVIDER_ENDPOINTS:
        raise CirraError(
            "reviewer kind must be fake, session, claude, anthropic_api, or openai_api"
        )
    if reviewer["endpoint"] != PROVIDER_ENDPOINTS[reviewer["kind"]]:
        raise CirraError("reviewer endpoint does not match the selected kind")
    string(reviewer["model"], "model")
    fallbacks = []
    if "fallbacks" in reviewer:
        if reviewer["kind"] not in API_REVIEWERS:
            raise CirraError("reviewer fallbacks are supported only for direct HTTPS API policies")
        raw_fallbacks = reviewer["fallbacks"]
        if not isinstance(raw_fallbacks, list) or not 1 <= len(raw_fallbacks) <= 1:
            raise CirraError("reviewer fallbacks must be a list of exactly one API fallback in v1")
        seen = {(reviewer["kind"], reviewer["model"])}
        for entry in raw_fallbacks:
            item = fields(entry, ["kind", "endpoint", "model"], [], label="reviewer fallback")
            if not isinstance(item["kind"], str) or item["kind"] not in API_REVIEWERS:
                raise CirraError("reviewer fallback kind must be anthropic_api or openai_api")
            if item["endpoint"] != PROVIDER_ENDPOINTS[item["kind"]]:
                raise CirraError("reviewer fallback endpoint does not match the selected kind")
            string(item["model"], "fallback model")
            key = (item["kind"], item["model"])
            if key in seen:
                raise CirraError("duplicate reviewer tier in fallback chain")
            seen.add(key)
            fallbacks.append(ReviewerTier(item["kind"], item["endpoint"], item["model"]))
    limits = fields(
        data["limits"],
        [
            "max_diff_bytes",
            "max_response_bytes",
            "max_findings",
            "claim_ttl_seconds",
            "wait_seconds",
        ],
        ["review_timeout_seconds", "review_budget_usd"],
        label="limits",
    )
    for name in ("max_diff_bytes", "max_response_bytes"):
        number(limits[name], name, 1, 8 * 1024 * 1024, integral=True)
    number(limits["max_findings"], "max_findings", 0, 1000, integral=True)
    number(limits["claim_ttl_seconds"], "claim_ttl_seconds", 0.2, 600)
    number(limits["wait_seconds"], "wait_seconds", 0, 600)
    if "review_timeout_seconds" in limits:
        number(limits["review_timeout_seconds"], "review_timeout_seconds", 1, 900)
    if "review_budget_usd" in limits:
        number(limits["review_budget_usd"], "review_budget_usd", 0.01, 20)
    gate = None
    if "merge_gate" in reviewer:
        settings = fields(
            reviewer["merge_gate"],
            ["branch", "block_at"],
            ["max_intermediate_comparisons"],
            label="merge gate",
        )
        branch = string(settings["branch"], "merge gate target branch", 255)
        if (
            settings["block_at"] not in SEVERITIES
            or reviewer["kind"] not in AUTOMATIC_REVIEWERS
            or limits["max_findings"] == 0
            or any(repo["provider"] != "github" for repo in repositories)
            or not any(
                c["kind"] == "check_run"
                and c["name"] == "cirra/isolated-tests"
                and c.get("definition_digest")
                for c in ci["expected"]
            )
        ):
            raise CirraError(
                "merge gate needs GitHub, automatic reviewer findings, a severity "
                "and a pinned isolated check"
            )
        comparison_limit = number(
            settings.get("max_intermediate_comparisons", DEFAULT_INTERMEDIATE_COMPARISONS),
            "intermediate comparison limit",
            0,
            100,
            integral=True,
        )
        gate = MergeGate(branch, settings["block_at"], comparison_limit)
    return Config(
        path=str(path),
        digest=hashlib.sha256(raw).hexdigest(),
        repositories=tuple(repositories),
        ci_mode=ci["mode"],
        expected_checks=tuple(ci["expected"]),
        reviewer_kind=reviewer["kind"],
        reviewer_endpoint=reviewer["endpoint"],
        model=reviewer["model"],
        **limits,
        audit=load_audit_policy(data["audit"]) if "audit" in data else None,
        merge_gate=gate,
        fallbacks=tuple(fallbacks),
    )
