"""Explicit operator-owned routes and credential references for the local services."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from cirra.config import AUTOMATIC_REVIEWERS, PROVIDER_CREDENTIALS, UniqueLoader, load_config
from cirra.domain import CirraError, digest, fields, number, require_github, string
from cirra.github import repository_name
from cirra.quorum import QuorumConfig


def read_yaml(path):
    raw = Path(path).read_bytes()
    if len(raw) > 65536:
        raise CirraError("service configuration exceeds 64 KiB")
    try:
        return yaml.load(raw.decode("utf-8"), Loader=UniqueLoader), hashlib.sha256(raw).hexdigest()
    except (yaml.YAMLError, UnicodeError, RecursionError):
        raise CirraError("service configuration is not valid safe YAML") from None


def env_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        raise CirraError("credential references must name environment variables")
    return value


def local_path(root, value):
    return (root / string(value, "configuration path")).resolve()


def branch_name(value):
    # Deliberately narrow operator allowlist; never accept arbitrary refspecs.
    if (
        not isinstance(value, str)
        or len(value) > 200
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", value)
        or any(
            part in ("", ".", "..") or part.startswith(".") or part.endswith((".", ".lock"))
            for part in value.split("/")
        )
        or ".." in value
    ):
        raise CirraError("branch must be a safe short branch name")
    return value


@dataclass(frozen=True)
class Route:
    name: str
    provider: str
    repository: str
    repository_id: str
    policy: object
    secret_env: str
    reader_env: str | None
    publisher: dict
    observer: Path | None
    witness_env: str | None
    digest: str
    review_enabled: bool = True
    branches: tuple[str, ...] = ()
    intake_digest: str | None = None

    @property
    def instance(self):
        require_github(self.provider)
        return "https://github.com"


@dataclass(frozen=True)
class ServiceConfig:
    routes: dict
    poll_seconds: float
    retry_seconds: float
    max_attempts: int
    max_jobs: int
    max_jobs_per_day: int = 30
    max_retry_seconds: float = 3600
    reconcile_seconds: float = 0
    coordination: QuorumConfig | None = None
    retired_gitlab: tuple[str, str, str, str] | None = None


def intake_policy_digest(item, directory, policy):
    """Retain admission identity across observer-pin or automatic-reviewer execution upgrades.

    The retained policy is operator-owned configuration. Repositories, CI mode,
    limits, merge_gate settings, and audit settings must remain identical; route
    fields still participate in the digest.
    """
    if "intake_policy" not in item:
        return policy.digest
    baseline = load_config(local_path(directory, item["intake_policy"]))
    both_automatic = (
        baseline.reviewer_kind in AUTOMATIC_REVIEWERS
        and policy.reviewer_kind in AUTOMATIC_REVIEWERS
    )
    if not both_automatic and baseline.reviewer_kind != policy.reviewer_kind:
        raise CirraError("intake compatibility requires compatible automatic reviewer policies")
    documents = []
    for path in (baseline.path, policy.path):
        data, _ = read_yaml(path)
        count = 0
        for check in data["ci"]["expected"]:
            if check.get("name") == "cirra/isolated-tests" and "definition_digest" in check:
                check["definition_digest"] = "observer-runtime-pin"
                count += 1
        if count != 1:
            raise CirraError("intake compatibility requires one pinned observer check")
        if both_automatic:
            reviewer = dict(data["reviewer"])
            reviewer["kind"] = "automatic-reviewer"
            reviewer["endpoint"] = "automatic-reviewer-endpoint"
            reviewer["model"] = "automatic-reviewer-model"
            reviewer.pop("fallbacks", None)
            data["reviewer"] = reviewer
        documents.append(data)
    if documents[0] != documents[1]:
        raise CirraError(
            "intake compatibility permits only observer pin or automatic reviewer execution changes"
        )
    return baseline.digest


def load_service(path):
    path = Path(path).resolve()
    data, _ = read_yaml(path)
    return service_document(path, data)


def service_document(path, data):
    """Validate the installed document or a projected HA configuration before switching."""
    fields(
        data,
        ["version", "routes"],
        ["worker", "coordination", "retired_gitlab"],
        label="service configuration",
    )
    if type(data["version"]) is not int or data["version"] != 1:
        raise CirraError("unsupported service configuration version")
    if not isinstance(data["routes"], list) or not 1 <= len(data["routes"]) <= 32:
        raise CirraError("service needs between one and 32 explicit routes")
    worker = fields(
        data.get("worker", {}),
        [],
        [
            "poll_seconds",
            "retry_seconds",
            "max_attempts",
            "max_jobs",
            "max_jobs_per_day",
            "max_retry_seconds",
            "reconcile_seconds",
        ],
        label="worker",
    )
    settings = {
        "poll_seconds": 2,
        "retry_seconds": 30,
        "max_attempts": 3,
        "max_jobs": 10000,
        "max_jobs_per_day": 30,
        "max_retry_seconds": 3600,
        "reconcile_seconds": 0,
    }
    settings.update(worker)
    number(settings["poll_seconds"], "poll seconds", 0.1, 60)
    number(settings["retry_seconds"], "retry seconds", 1, 3600)
    number(settings["max_attempts"], "maximum attempts", 1, 10, integral=True)
    number(settings["max_jobs"], "maximum retained deliveries", 1, 100000, integral=True)
    number(settings["max_jobs_per_day"], "maximum daily job attempts", 1, 1000, integral=True)
    number(settings["max_retry_seconds"], "maximum retry seconds", settings["retry_seconds"], 86400)
    number(settings["reconcile_seconds"], "reconcile seconds", 0, 86400)
    if 0 < settings["reconcile_seconds"] < 60:
        raise CirraError("reconciliation must be disabled or at least 60 seconds apart")
    routes = {}
    for item in data["routes"]:
        fields(
            item,
            [
                "name",
                "provider",
                "repository",
                "repository_id",
                "policy",
                "webhook_secret_env",
                "publisher",
            ],
            [
                "reader_token_env",
                "observer",
                "witness_key_env",
                "review_enabled",
                "branches",
                "intake_policy",
            ],
            label="service route",
        )
        name = string(item["name"], "route name", 64)
        if not re.fullmatch(r"[a-z][a-z0-9-]*", name) or name in routes:
            raise CirraError("route names must be unique lowercase slugs")
        provider = item["provider"]
        require_github(provider)
        repository = string(item["repository"], "repository")
        repository_name(repository)
        repository_id = string(item["repository_id"], "repository ID")
        if not re.fullmatch(r"[1-9][0-9]*", repository_id):
            raise CirraError("repository ID must be a positive integer string")
        policy = load_config(local_path(path.parent, item["policy"]))
        identity = {
            "provider": provider,
            "instance": f"https://{provider}.com",
            "repository_id": repository_id,
        }
        review_enabled = item.get("review_enabled", True)
        if type(review_enabled) is not bool:
            raise CirraError("review_enabled must be a boolean")
        if identity not in policy.repositories or (
            review_enabled and policy.reviewer_kind not in AUTOMATIC_REVIEWERS
        ):
            raise CirraError("service route needs an allowlisted automatic review policy")
        if not isinstance(item["publisher"], dict):
            raise CirraError("publisher configuration must be an object")
        publisher = dict(item["publisher"])
        if "private_key_file" in publisher and "private_key_env" not in publisher:
            raise CirraError(
                "Migrate the GitHub publisher's private_key_file to private_key_env. "
                "Map the existing App key in the worker's GLAS manifest before deployment."
            )
        fields(
            publisher,
            ["app_id", "installation_id"],
            ["private_key_env"],
            label="publisher",
        )
        if "private_key_env" not in publisher:
            raise CirraError("GitHub publisher requires private_key_env from GLAS")
        for key in ("app_id", "installation_id"):
            number(publisher[key], key, 1, 2**63 - 1, integral=True)
        env_name(publisher["private_key_env"])
        observer = local_path(path.parent, item["observer"]) if item.get("observer") else None
        witness_env = env_name(item["witness_key_env"]) if item.get("witness_key_env") else None
        if bool(observer) != bool(witness_env):
            raise CirraError("Docker observation requires a policy and a witness key reference")
        if not review_enabled and not observer:
            raise CirraError("CI-only routes require an observer")
        if policy.merge_gate and (not observer or not review_enabled):
            raise CirraError("a merge gate route requires both the observer and the reviewer")
        branches = item.get("branches", [])
        if not isinstance(branches, list) or len(branches) > 10:
            raise CirraError("branches must be a list of at most ten operator-selected branches")
        branches = tuple(branch_name(branch) for branch in branches)
        if len(set(branches)) != len(branches) or (branches and not observer):
            raise CirraError("branch CI requires unique branches and an observer")
        original_route = {key: value for key, value in item.items() if key != "intake_policy"}
        intake_policy = intake_policy_digest(item, path.parent, policy)
        secret_env = env_name(item["webhook_secret_env"])
        reader_env = env_name(item["reader_token_env"]) if item.get("reader_token_env") else None
        reserved_reviewer_envs = set(PROVIDER_CREDENTIALS.values())
        for candidate in (secret_env, reader_env, publisher["private_key_env"], witness_env):
            if candidate in reserved_reviewer_envs:
                raise CirraError("route credentials cannot reuse a reserved reviewer API key name")
        routes[name] = Route(
            name,
            provider,
            repository,
            repository_id,
            policy,
            secret_env,
            reader_env,
            publisher,
            observer,
            witness_env,
            digest({"route": original_route, "policy": policy.digest}),
            review_enabled,
            branches,
            digest({"route": original_route, "policy": intake_policy}),
        )
    coordination = (
        QuorumConfig.load(path.parent, data["coordination"]) if "coordination" in data else None
    )
    retired = None
    if "retired_gitlab" in data:
        row = data["retired_gitlab"]
        fields(row, ["name", "repository_id", "intake_digest"], [], label="retired GitLab identity")
        name = string(row["name"], "retired route name", 64)
        repo = string(row["repository_id"], "retired repository ID")
        original = string(row["intake_digest"], "retired intake digest", 64)
        if (
            not coordination
            or name in routes
            or not re.fullmatch(r"[a-z][a-z0-9-]*", name)
            or not re.fullmatch(r"[1-9][0-9]*", repo)
            or not re.fullmatch(r"[0-9a-f]{64}", original)
        ):
            raise CirraError("invalid retired GitLab identity for coordinated intake")
        retired = (name, "gitlab", repo, original)
    return ServiceConfig(
        routes=routes, coordination=coordination, retired_gitlab=retired, **settings
    )
