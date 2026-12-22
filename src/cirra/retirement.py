"""Read-only gates for the one-time retirement of the enrolled GitLab route."""

import ast
import json
from pathlib import Path

from cirra.coordination import check_legacy_work
from cirra.data_authority import AUTHORITY, valid_authority
from cirra.domain import CirraError, digest
from cirra.private_transfer import _fresh
from cirra.quorum import OWNER_KEY, Quorum
from cirra.shared_inbox import CONFIG, COUNT, HEX, PENDING, intake_digest
from cirra.standby_install import archive_digest

BINDINGS = {
    "webhook": {"CIRRA_GITLAB_WEBHOOK_SECRET"},
    "worker": {"GITLAB_TOKEN", "GITLAB_PUBLISHER_TOKEN"},
}


def binding_updates(wrapper, source, mac):
    """Remove only known runtime bindings, keeping the backing credentials intact."""
    tree = ast.parse(source)
    assignments = [
        item
        for item in tree.body
        if isinstance(item, ast.Assign)
        and len(item.targets) == 1
        and isinstance(item.targets[0], ast.Name)
        and item.targets[0].id == "ROLE_SECRETS"
    ]
    if len(assignments) != 1 or not isinstance(assignments[0].value, ast.Dict):
        raise CirraError("unknown HA role binding format")
    assignment = assignments[0]
    roles = ast.literal_eval(assignment.value)
    if set(roles) != set(BINDINGS) or len(assignment.value.keys) != len(roles):
        raise CirraError("unexpected HA roles")
    updates = {}
    lines = ["ROLE_SECRETS = {"]
    for role, remove in BINDINGS.items():
        path = wrapper.parent / (("cirra-" if mac else "") + role + ".manifest.json")
        if path.is_symlink() or not path.is_file():
            raise CirraError("expected a regular role manifest")
        doc = json.loads(path.read_bytes())
        refs = [row["env"] for row in doc["secrets"]]
        if (
            not isinstance(roles[role], set)
            or roles[role] != set(refs)
            or len(refs) != len(set(refs))
            or {env for env in refs if "GITLAB" in env} != remove
            or not roles[role] - remove
        ):
            raise CirraError("role and manifest disagree about the installed bindings")
        doc["secrets"] = [row for row in doc["secrets"] if row["env"] not in remove]
        updates[path] = (json.dumps(doc, indent=2) + "\n").encode()
        remaining = ", ".join(repr(env) for env in sorted(roles[role] - remove))
        lines.append(f"    {role!r}: {{{remaining}}},")
    lines.append("}")
    rows = source.splitlines(keepends=True)
    rows[assignment.lineno - 1 : assignment.end_lineno] = [("\n".join(lines) + "\n").encode()]
    updates[wrapper] = b"".join(rows)
    compile(updates[wrapper], str(wrapper), "exec")
    return updates


def check_transition(config, state, host, *, paused):
    """Check both projections against the same quorum and the current Linux recovery point."""
    policy = config.coordination
    if (
        not policy
        or policy.node != host
        or policy.preferred_node != "lugos-host"
        or policy.standby_node != "intelmac"
        or not config.retired_gitlab
        or set(config.routes) != {"cirra-github"}
        or config.routes["cirra-github"].repository != "mdn87/cirra"
        or not config.routes["cirra-github"].review_enabled
        or not config.routes["cirra-github"].observer
        or config.retired_gitlab[0] != "cirra-gitlab"
    ):
        raise CirraError("unexpected installation for GitLab retirement")
    state = Path(state)
    check_legacy_work(state, keep_github_imports=True)
    quorum = Quorum(policy)
    enrolled = quorum.get(CONFIG)
    authority = json.loads(quorum.get(AUTHORITY))
    lease = quorum.get(OWNER_KEY)
    if (
        not enrolled
        or not valid_authority(authority)
        or authority["target"] is not None
        or (paused and lease is not None)
        or (
            not paused and (not lease or digest(["private-session", lease]) != authority["session"])
        )
        or quorum.get(COUNT) != "0"
        or quorum.scan(PENDING, "") != ([], False)
    ):
        raise CirraError("retirement requires an empty inbox and a consistent worker lease")
    if host == policy.preferred_node:
        if json.loads((state / "data-authority.json").read_bytes()) != authority:
            raise CirraError("Linux does not have current authority")
        receipt = state / "data-backup.json"
    else:
        cache = policy.recovery_archive
        if not cache or not cache.is_file() or cache.is_symlink():
            raise CirraError("the standby has no recovery archive")
        receipt = cache.with_name(cache.name + ".receipt.json")
    backup = json.loads(receipt.read_bytes())
    if host == policy.standby_node and archive_digest(cache) != backup["archive_digest"]:
        raise CirraError("the standby cache no longer matches its receipt")
    if (
        not HEX.fullmatch(backup["snapshot_id"])
        or not _fresh(backup)
        or any(backup[k] != authority[k] for k in ("host", "epoch"))
    ):
        raise CirraError("missing current Linux backup or standby recovery cache")
    github = config.routes["cirra-github"]
    return digest(
        [
            enrolled,
            authority["host"],
            authority["epoch"],
            backup["snapshot_id"],
            github.name,
            github.repository_id,
            intake_digest(github),
            config.retired_gitlab,
            config.max_jobs,
            config.max_jobs_per_day,
            config.max_attempts,
        ]
    )
