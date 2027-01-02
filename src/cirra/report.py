"""Render local evidence. This module has no provider publishing authority."""

import html
import json
import re
import uuid
from pathlib import Path

from cirra.config import API_REVIEWERS
from cirra.domain import digest, utc_now
from cirra.policy import verified_failure


def make_report(snapshot, ci, review, identity, run_id, config, *, collection=None):
    gaps = list(snapshot.coverage_gaps)
    ci_complete = all(
        item["verified_revision"]
        and item.get("definition_verified", True)
        and item["state"] in ("success", "failure")
        for item in ci["expected"]
    )
    complete = (
        not gaps
        and ci_complete
        and not ci.get("collection_errors")
        and review["outcome"] == "succeeded"
    )
    report = {
        "schema_version": 1,
        "run_id": run_id,
        "observed_at": utc_now(),
        "advisory": True,
        "status": "complete" if complete else "incomplete",
        "snapshot": snapshot.record(),
        "analysis_digest": digest(identity),
        "inputs": identity,
        "config_source": config.path,
        "ci": ci,
        "review": review,
        "coverage": {"complete": not gaps, "gaps": gaps},
    }
    if collection is not None:
        report["collection"] = collection
    report["report_digest"] = digest(report)
    return report


def plain(value):
    """Escape untrusted Markdown, HTML, mentions, links, and GitLab quick actions."""
    text = re.sub(r"([\\`*_{}\[\]()#+.!|~-])", r"\\\1", str(value))
    text = html.escape(text, quote=True)
    text = text.replace("@", "&#64;").replace("/", "&#47;")
    return text.replace("\r", " ").replace("\n", " ")


def excerpt(value):
    """Keep a quoted evidence label short enough for a native check summary."""
    return plain(value[:200]) + ("…" if len(value) > 200 else "")


def with_next_step(summary, action):
    return f"{summary}\n\n**Next step** — {action}"


def reviewer_next_step(review):
    if review["outcome"] == "awaiting_session":
        return "Import the session review response for this revision."
    if review["outcome"] == "succeeded":
        return "Inspect the saved reviewer provenance before requesting another automatic review."
    return "Inspect the saved review error before requesting another review."


def coverage_next_step(report):
    if not report["coverage"]["complete"]:
        for file in report["snapshot"]["files"]:
            if file["gap"]:
                return (
                    f"Inspect the unavailable patch for {excerpt(file['path'])} "
                    "before requesting another review."
                )
        return "Resolve the coverage gap before requesting another review."
    return "Inspect the review notes in the saved report before relying on the review."


def ci_next_step(ci):
    for check in ci["expected"]:
        if verified_failure(check):
            relation = check["evidence"]["relationship"]
            revision = "test merge" if relation == "merge_exact" else "commit"
            return f"Inspect the failing check {excerpt(check['name'])} on the verified {revision}."
    if ci.get("collection_errors"):
        return "Inspect the CI collection errors to see which check results are missing."
    for check in ci["expected"]:
        if not check["satisfied"]:
            name = excerpt(check["name"])
            if check["evidence"] and not check["verified_revision"]:
                return f"Verify the tested revision for {name} before relying on its result."
            if check["evidence"] and not check.get("definition_verified", True):
                return f"Check which test definition {name} used before relying on its result."
            return f"Obtain a verified passing result for {name} on this revision."
    return None


def advisory_next_step(report):
    if report["review"]["outcome"] != "succeeded":
        return reviewer_next_step(report["review"])
    if not report["coverage"]["complete"]:
        return coverage_next_step(report)
    ci_action = ci_next_step(report["ci"])
    if ci_action:
        return ci_action
    if report["review"]["notes"]:
        return coverage_next_step(report)
    return "Review the findings and CI evidence, then follow the repository’s normal merge process."


def check_result(expected):
    state, evidence = expected["state"], expected["evidence"]
    result = plain(state)
    if evidence and evidence["raw_state"] != state:
        result += f" (reported {excerpt(evidence['raw_state'])})"
    relation = evidence["relationship"] if evidence else "no verified evidence"
    return f"{result}, {plain(relation)}"


def render_markdown(report, *, legacy_format=False):
    snap, review, ci = report["snapshot"], report["review"], report["ci"]
    status = (
        f"Status: **{plain(report['status'])}**. CI: **{plain(ci['outcome'])}**. "
        f"Reviewer: **{plain(review['outcome'])}**."
    )
    lines = [
        "# Cirra review",
        "",
        "Advisory report. Maintainers retain merge authority.",
        "",
        status if legacy_format else with_next_step(status, advisory_next_step(report)),
        "",
        f"Change: {plain(snap['provider'])} / {plain(snap['repository_id'])} / "
        f"{plain(snap['change_id'])}",
        "",
        f"Head: `{snap['head_sha']}`  ",
        f"Diff base: `{snap['diff_base_sha']}`  ",
        f"Target: `{snap['target_sha']}`  ",
        f"Analysis: `{report['analysis_digest']}`  ",
        f"Report: `{report['report_digest']}`  ",
        f"Observed: {plain(report['observed_at'])}",
        "",
        "## CI evidence",
        "",
    ]
    if report.get("collection"):
        collection = report["collection"]
        lines.extend(
            [
                f"Captured from {plain(collection['source'])} for "
                f"{plain(collection['repository'])} at {plain(collection['observed_at'])}.",
                "",
            ]
        )
    if not ci["expected"]:
        lines.append("Review-only policy: no conventional CI checks are required.")
    for expected in ci["expected"]:
        if legacy_format:
            evidence = expected["evidence"]
            relation = evidence["relationship"] if evidence else "no verified evidence"
            result = f"{plain(expected['state'])}; {plain(relation)}"
        else:
            result = check_result(expected)
        lines.append(
            f"- {plain(expected['name'])} (source {plain(expected['source_id'])}): "
            f"{result}. {plain(expected['reason'])}."
        )
    lines.extend(["", "## Review findings", ""])
    if not review["findings"]:
        lines.append(
            "No findings returned."
            if review["outcome"] == "succeeded"
            else "Review unavailable; this is not a zero-finding review."
        )
    for finding in review["findings"]:
        lines.append(
            f"- **{plain(finding['severity'])}: {plain(finding['title'])}** — "
            f"{plain(finding['path'])}, {finding['side']} lines "
            f"{finding['start_line']}–{finding['end_line']}. {plain(finding['evidence'])}"
        )
    if review["notes"]:
        lines.extend(["", "## Unlocated notes", ""])
        lines.extend(f"- {plain(note)}" for note in review["notes"])
    lines.extend(["", "## Coverage and errors", ""])
    limitations = report["coverage"]["gaps"] + review["errors"] + ci.get("collection_errors", [])
    lines.extend(f"- {plain(item)}" for item in limitations)
    if not limitations:
        lines.append("All supplied textual diff hunks were available; no reviewer errors recorded.")
    lines.extend(["", f"Run: `{report['run_id']}`; attempt {review['attempt']}."])
    if review["model"]["kind"] == "session":
        session = review.get("session")
        if session:
            lines.append(
                f"Session: {plain(session['tool'])} / {plain(session['id'])}; "
                f"reported model: {plain(session['model'])}. "
                "Session attribution is operator-supplied and is not independently verified."
            )
        else:
            lines.append("An agent session response has not been imported.")
        lines.append("Session usage, cost, and tool isolation are not verified by this report.")
    elif review["model"]["kind"] == "claude":
        lines.append("Automatic Claude Code review with tools and customizations disabled.")
        lines.append(plain(review.get("cost_note", "Usage and cost unavailable.")))
    elif review["model"]["kind"] in API_REVIEWERS:
        executed_model = review["model"].get("resolved_model") or review["model"].get("model")
        lines.append(
            f"Automatic HTTPS API review ({plain(review['model']['kind'])}, "
            f"model {plain(executed_model)}) with tools disabled."
        )
        skipped = review.get("skipped_tiers") or []
        if skipped:
            reasons = ", ".join(
                f"{plain(item.get('kind'))}:{plain(item.get('reason'))}"
                for item in skipped
                if isinstance(item, dict)
            )
            if reasons:
                lines.append(f"Fallback executed after pre-billing skip/refusal ({reasons}).")
        lines.append(plain(review.get("cost_note", "Usage and cost unavailable.")))
    else:
        lines.append("The offline reviewer returns fixture data, not an AI quality assessment.")
    lines.append("")
    return "\n".join(lines)


def export_report(report, state_dir):
    directory = Path(state_dir).resolve() / "reports" / report["run_id"]
    directory.mkdir(parents=True, exist_ok=True)
    paths = {}
    for extension, content in (
        ("json", json.dumps(report, indent=2, ensure_ascii=True) + "\n"),
        ("md", render_markdown(report)),
    ):
        destination = directory / f"{report['report_digest']}.{extension}"
        temporary = directory / f".{uuid.uuid4().hex}.tmp"
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(destination)
        paths["json_path" if extension == "json" else "markdown_path"] = str(destination)
    return paths
