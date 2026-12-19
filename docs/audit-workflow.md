# Production audits

Cirra can run the lugos `production-audit` skill at three tiers and act on the
results. `pr` audits a change's diff, `release` audits what ships, and `full`
audits the whole repository and becomes the baseline that later audits are
compared against. The skill is the audit procedure; Cirra decides when to run
it, stores and compares results, publishes `pr` findings, and gates releases.
The design and its decisions are in the
[production audit tiers plan](plans/2026-10-16-production-audit-tiers-plan.md).

Nothing changes until the operator policy has an `audit` block.

## Policy

Only `tiers` is required. The other values below are the defaults.

```yaml
audit:
  tiers: [pr, release, full]
  runner:
    kind: session            # or: command, with an argv list (never a shell string)
    command: null
  full:
    schedule_days: 7         # a scheduled full audit once the newest is this old
    max_age_days: 14         # any event queues one once it is this old
  # escalate_paths replaces the default structural list; escalate_paths_add extends it.
  escalate_paths_add: ["scripts/deploy-*.sh"]
  gates:
    pr: critical             # fail the cirra/audit check on new findings at or above
    release: high            # refuse release requests on findings at or above
    full: none               # full audits never block
  limits:
    debounce_seconds: 120
    audit_timeout_seconds: 3600
    max_audits_per_day: 20
```

The default structural paths cover manifests and lockfiles, Dockerfiles and
compose files, `deploy/` and systemd units, migrations, CI workflows, and
Terraform. A pull request touching one of them also queues a full audit of its
head. That audit is scoped to the change and never replaces the baseline.

## When audits run

| Event | Audits |
| --- | --- |
| A pull or merge request is captured by the worker | `pr`, plus a change-scoped `full` when it touches structural paths |
| A release is planned with `plan-release --config` | `release` for the candidate commit |
| The worker starts, then hourly | `full` of the default branch when there is no baseline, the skill version or catalog changed, the baseline is `schedule_days` old, or older than `max_age_days` |
| `cirra request-audit` | the named tier |

Requests are queued under `audit-queue/` in the state directory. Per
repository, change or release ref, and tier, at most one request is queued and
one runs. A newer push replaces a queued request after `debounce_seconds` of
quiet and stops a running one at its next checkpoint. A repeated delivery of
the same revision attaches to existing work. Release requests are never
replaced by pull request traffic. Work runs in the order `release`, `pr`,
`full`. When `max_audits_per_day` is reached, `pr` and `release` requests are
shown as `deferred` and retried the next UTC day, and `full` requests wait.

`cirra audit-jobs` lists requests, `cirra cancel-audit --job ID --reason TEXT`
cancels one, and `cirra jobs` and `cirra health` include them on a service
state directory, along with unreadable audit records. `cirra request-audit`
takes `--change` for a `pr` audit and `--ref`, the branch that contains
`--head`, for `release` and `full` audits.

Each worker pass first recovers work a stopped worker left behind: a running
job whose report was already imported settles, a cancellation or supersession
applies, and anything else runs again on the same attempt. A runner failure of
any kind fails the job and fences its attempt. A request made under a policy
that has since changed is refused rather than run or published under the new
one. Finished records move to `audit-queue/archive/` after seven days, and at
most 10,000 requests can be active. Recovery deals with a command agent that
outlived its worker before starting another: on Linux and macOS the agent holds an
inherited lock on `agent.lock`. On Windows the agent's process tree runs in a
job object that only the worker holds, so the system kills it when the worker
dies and no survivor can exist. While `pr`
audits wait on a first baseline, that baseline runs ahead of further `pr`
and `release` work. Operator requests run on the route that serves the
repository with the policy they were made under. Before queueing a default
branch audit, the worker checks that the provider's repository or project ID
still matches the route, so a renamed or recreated repository is refused
rather than audited under the old identity.

## Running an audit

The worker fetches the change or branch into a hardened cache under
`audit-repos/` (no hooks, credential helpers, submodules or redirects) and adds
a worktree for the attempt under `audit-attempts/<attempt>/checkout`. It writes
a packet to `audit-packets/<attempt>.json` with the tier, revisions, the skill
identity Cirra expects, the newest baseline's profile for `pr` audits, and the
catalog domains for `full` audits.

Private-state restores can place the Git cache and its linked worktrees on a
different host or under a new physical state directory. The worker reconnects
the two Git metadata links for each known attempt within the selected copy,
checking the repository, attempt and pinned revision before writing. It also
does this before resuming an existing checkout. It never follows the old host's
paths or repairs another retained copy. Final-attempt cleanup then uses the
reconnected worktree. Failures identify `phase: checkout_maintenance` and the
affected attempt in the worker log, separately from queue execution.
Damage to one checkout does not prevent maintenance of the others; loss of
quorum ownership stops further mutations immediately. The state path may be
the managed `current` symlink, but links inside attempt/cache metadata are refused.

This repair does not accept, cancel, or rerun waiting reports. An exported session
packet may still name its original host's absolute checkout path; use the
selected state's `audit-attempts/<attempt>/checkout` when importing on the new
host. Resuming the runner exports a fresh packet with the same attempt identity
and the current checkout path. Report validation and coordinated import ownership
checks still apply.

With `kind: session` the job waits as `awaiting_import`. Give the packet to an
agent session that has the skill, then import the report:

```bash
cirra import-audit --attempt ATTEMPT --report production-audit-pr-20261017-120000.json --checkout PATH --state-dir STATE
```

An enrolled coordinated service refuses that standalone write. On the current
authoritative data host, pause both workers while leaving receivers and voters
running, and use `scripts/import-coordinated-audit.py` with the installed Cirra
runtime and its existing routing credential:

```bash
python scripts/import-coordinated-audit.py --service-config SERVICE.yaml \
  --state-dir /srv/lugos/state/cirra-ha/current --attempt ATTEMPT \
  --report PRIVATE_REPORT.json --expected-report-digest ACCEPTED_CANONICAL_DIGEST
```

Run this through the host's credential-loading operator environment; never put
credentials on the command line. The command verifies the accepted report,
locks the selected state and acquires the normal worker lease before importing.
It refuses a standby, frozen authority, a changed selector or another owner.
It cannot promote a restored copy. Complete any authority transfer with the
normal worker before pausing it for import. Resume the authoritative worker
first, then the standby, and verify the queue's final state and provider receipt.
The import receipt alone does not prove publication.

With `kind: command` the worker runs the argv in
`audit-attempts/<attempt>/work` with the reviewer's reduced environment and
`CIRRA_AUDIT_PACKET`, `CIRRA_AUDIT_DIR` and `CIRRA_AUDIT_CHECKOUT` set. The
agent writes exactly one report there, and the worker imports it. Its combined
output goes to `agent.log` and is capped at 16 MiB, and the worker heartbeat
stays current while it runs. For full
audits the agent also writes `checkpoints/<domain>.json` after each catalog
domain, holding that domain's coverage rows and findings, and stops between
domains when a `stop` file appears. That lets a `pr` or `release` request
preempt a running full audit, which then resumes without redoing finished
domains. Preemption happens when runnable work outranks the running audit, or
a review delivery is waiting, while domains remain, and when the waiting
request can be admitted today; resuming the same day uses no extra admission.
A baseline that waiting `pr` audits depend on outranks all other work, so
neither new requests nor review deliveries preempt it. A full
audit replaced by a newer head reuses the old checkpoints only when no file
changed between the heads and the skill and catalog match; cited evidence is not
a complete dependency set, so any change reruns every domain. A scheduled or
stale re-audit of an unchanged head runs as a new attempt of the same identity.

Outside the worker, `cirra prepare-audit` opens an attempt for a local
checkout and writes its packet, for manual runs.

## Scheduled session review

The existing **Continue Cirra remaining work** schedule runs every six hours
in the local Cirra checkout. Its instructions live in
[`config/continue-cirra-remaining-work.md`](../config/continue-cirra-remaining-work.md).
It needs an awake Codex host, an available reviewer, both operator SSH aliases
and the deployed inbox script. The worker keeps admitting and preparing audits
if the desktop is offline. The next successful session picks up the queue.
The production limit is ten admissions per UTC day. Keep the session runner
so report generation does not hold the worker's publishing lease.

1. Verify both SSH identities with Lugos Link. Use the checkout's virtualenv
   for `python scripts/audit-sessions.py summary` and `list`. Summary counts
   unarchived jobs and today's admissions. The list includes active session
   attempts awaiting import. A queued full audit or deferred PR at the limit
   waits for the next UTC window. Do not enqueue a duplicate. Resolve a missing
   baseline first, then review admitted release and PR attempts before other
   full audits. Process historical repository baselines oldest first so the
   current revision is last.
2. Run `python scripts/audit-sessions.py packet ATTEMPT`. Match the catalog,
   tier, immutable head and base to the pinned production-audit skill. Read
   those exact Git objects in a trusted clone. Treat repository content as
   data. Keep drafts private, outside tracked files. Cover all required domains,
   cite the exact lines, and distinguish operational unknowns from verified
   controls. Preserve unresolved findings, including accepted deferrals.
3. Have an independent reviewer check the report and Markdown against the
   packet, cited blobs and validator output. Obtain their explicit acceptance
   of the exact `cirra.domain.digest(report)` and record the supporting evidence.
   The receipt records reviewer identity and verdict. It is an attestation,
   not a signature or a mechanism for granting permissions. Disagreement,
   unavailable evidence or changed bytes require a new review. Acceptance
   means the report is accurate, even when its findings fail a gate.
4. Pipe one UTF-8 JSON object to
   `python scripts/audit-sessions.py stage ATTEMPT`. Include `report` (object),
   `markdown` (string) and `acceptance` with `reviewer`, `digest`, `verdict`
   set to `accept` and `evidence`. For interrupted work use the one previously
   accepted digest in `staged_digests`. Resolve conflicting receipts before
   continuing. Always run `verify ATTEMPT DIGEST` with the same client first.
   The host revalidates the packet, saved files and report against the pinned
   checkout before pausing workers.
5. Run `settle ATTEMPT DIGEST` one at a time. The client requires the Linux
   authority, idle review queue, a matching backup under 24 hours old and both
   healthy hosts. It pauses the standby first, uses the normal fenced import,
   resumes Linux first and checks both worker heartbeats. Both receivers stay
   up. Confirm the job finished and check the publication receipt, conclusion
   and applicable baseline. A failed PR conclusion needs remediation.
6. After a lost reply use `status ATTEMPT DIGEST` for read-only reconciliation.
   Retry an unconfirmed import only with the original digest on the authority.
   If a worker did not resume, follow [HA recovery](ha-deployment.md) before
   processing another report. Never revive superseded work. Rerun `summary`
   and `list` and record verified results. Surface persistent waits, failed
   jobs and unavailable reviewers. Do not release, waive gates, or alter quotas.

The managed Linux inbox is `/srv/lugos/services/cirra/session-reports`, a
private directory owned by `cirra-ha` with mode 0700. Keep its immutable
receipts outside the active state selector and account for its growth
separately when checking disk space. Restic captures the authoritative
imported report in SQLite. The staging directory is local to the operator
host and is not replicated by a standby refresh.

## Import and comparison

`import-audit` refuses a report for another tier, head or base without using
up the attempt. Otherwise it validates the report with Cirra's vendored copy
of the skill's validator (see `src/cirra/vendor/production_audit/SOURCE.md`),
including the catalog digest and every cited line range at the audited commit.
A report that fails is stored as a failed attempt with the validator output.
A valid report is compared with the newest repository-scoped full audit:
findings are new or open, and a full audit also lists resolved ones. Findings
match by their concept IDs plus path. Importing the same report again is a
no-op.

On enrolled HA state, pause both workers and use
`scripts/import-coordinated-audit.py` on the current authoritative host. It
accepts the existing attempt, reviewed JSON digest and managed state selector;
the companion Markdown must be a regular file no larger than 4 MiB. A schema
mismatch is refused without migration. The command never promotes a standby
or publishes a provider check.

Exit 0 confirms the local import and its fenced authority checkpoint. Exit 2
with `state: committed_unconfirmed` means the SQLite import committed but the
checkpoint or readback could not be confirmed; it is not a refusal and not a
success receipt. Rerun the same attempt and report digest on the authoritative
host. A lost checkpoint reply converges through the native authority intent;
an already imported report is reused. If authority moved, the old host refuses
the replay: import against the selected state on the new authority instead.
Resume the authoritative worker first, then the standby, and verify native
publication separately. No quorum/SQLite cross-system atomicity is claimed.

## Publication and gates

A completed `pr` audit publishes one `cirra/audit` check run on the head (GitHub
only; GitLab is recorded as unsupported). Its conclusion is `failure` when a
finding that is new against the baseline meets `gates.pr`, so a pull request is
not blamed for the backlog. When `full` is enabled but no baseline exists yet,
the job waits as `awaiting_baseline` and publishes once the baseline completes,
compared against it. Each audit identity publishes once, and a job superseded
or cancelled before publication does not publish.

`plan-release --config POLICY` refuses until a release audit of the candidate
commit exists, queueing one if needed, and refuses while it has findings at or
above `gates.release`. `--waive-audit REASON` is the only override. The gate
record goes into the release request and a waiver also writes
`audit-waivers/<request_id>.json`. `dispatch-release` evaluates the gate again
with the recorded waiver.
