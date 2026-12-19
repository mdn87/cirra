# Worker operations

The operator who owns the Cirra service on `lugos-host` is Matt. The five-minute
`cirra-health.timer` sends failures through Lugos operator attention. Use
`cirra health --state-dir "$STATE"` for the current alert and
`cirra jobs --state-dir "$STATE"` for the queue, worker, and publication records.
On `lugos-host`, `STATE=/srv/lugos/state/cirra-ha/current`; on Intel Mac,
`STATE=/Users/matt/.local/share/cirra-standby/state/current`. Resolve the current
authority before changing either queue. Linux runs `cirra-ha-worker.service`
and `cirra-ha-webhook.service`; the original worker remains fenced. Use the
[HA deployment and rollback procedure](ha-deployment.md) for this topology.

## Service objectives

| Indicator | Calculation | Objective |
| --- | --- | --- |
| Webhook queue admission | Successful new submissions plus acknowledged duplicates divided by eligible submissions across both receivers in the same UTC day. Use `webhook_traffic.previous_day` in the scheduled report. | At least 99%. |
| Useful result within 30 minutes | Accepted webhook changes reaching `done` within 30 minutes divided by accepted changes at least 30 minutes old, accepted in the trailing 24 hours. See `eligible_webhooks_24h`, `completed_within_30m`, and `on_time_percent`. | At least 95%. |

These objectives allow up to 1% of eligible submissions to be refused and up to
5% of eligible changes to miss the 30-minute target. When a measured window
exceeds either allowance, Matt defers feature releases affecting that path and
prioritizes repairs. Recovery and security fixes can proceed. Resume routine
releases when both affected indicators meet their targets over their stated
windows with eligible traffic. Record the counts and recovery time in the incident.

Admission counts authenticated requests for an enabled event from a trusted author
that reached the queue. The journal records `admission` as `accepted`, `duplicate`
or `refused`, including eligible submissions that encountered a lock or storage
failure. Count HTTP 202 with an accepted or duplicate outcome in the numerator.
The local `admissions_today` and `acceptance_percent_today` metrics diagnose the
durable queue's new submissions, duplicates and capacity refusals. Authentication
failures, conflicting delivery identities, ignored events and reads are outside
the objective. Inspect the proxy separately for connections lost before the
receiver can classify a request.
Success on the second indicator means a usable result
was saved, including an actionable failing check. Closed or draft changes that
the worker skips, manual and reconciliation requests, and human audit sessions
are excluded. Admission counters begin on the first delivery after upgrade.
An empty denominator produces JSON `null`. Counts of arrivals
and completions over the last 24 hours reveal volume and changes in throughput.
Rerunning a terminal delivery explicitly updates its current completion record.

## Scheduled traffic report

The five-minute health services on Linux and Mac run `scripts/report-health.py`
with the HA service config. Read their private JSON in the Linux journal or
`~/Library/Logs/cirra-health.log` on the Mac. For example, on Linux run

```sh
journalctl -u cirra-health.service --since '20 minutes ago' -o cat |
  jq -Rc 'fromjson? | select(.host_heartbeat) | {warnings,problems,webhook_traffic,audit_read_latency}' |
  tail -n 1
```

Both receivers publish completed five-minute UTC intervals, including empty
ones. The report waits one minute after each boundary. It uses the same start
(inclusive) and end (exclusive) on both hosts for `previous_day` and `today`
and counts each request ID once per window. A separate retry gets its own ID.
`missing_intervals` lists the preferred and standby gaps, in that order.
A gap or an empty denominator gives `percent: null`. Only a complete previous
day with traffic can demonstrate compliance. The current day is provisional.

The receivers use 48 rotating hourly quorum keys per origin under `traffic/v1/`.
The keys hold only interval numbers, random request IDs, opaque route IDs,
success flags and durations. They roll over on reuse. A receiver skips its
partial startup interval. A missed write or more than 192 observations per
origin per hour leaves an explicit gap in the report. Investigate
`webhook_metrics_incomplete` or `webhook_metrics_unavailable` using both receiver
logs, voter connectivity and the proxy. Compare the same UTC window on both
hosts and deduplicate `webhook_request` records by `request_id`.

The active worker's report raises `webhook_p99` above 2 seconds. The preferred
Linux host raises `audit_read_p99` above 1 second. Each requires the same route
to exceed its threshold in **both** previous complete UTC hours with at least
100 samples in each hour. Check `webhook_traffic.hours` and the Linux reader's
`audit_read_latency` log entries for sample counts and p99 in milliseconds.
Match each opaque route to `route_id` in the private receiver journal.
The reader tracks authenticated reads locally, skips the partial startup hour
and flags overflow above 10,000 reads per hour. Missing metrics warn without
failing a heartbeat. Check affected routes and restore service before resuming
routine releases.

The worker publishes the configured slot limit with its heartbeat. Admission
reclaims completed work under pressure. Unresolved jobs requiring attention and
unreadable records occupy a slot. The health timer alerts at 10% remaining
capacity, on a refusal in the past 15 minutes, or after eligible work has waited
over 30 minutes. Provider cooldowns delay eligibility until the stored reset
time. The disk reserve is the smaller of 1 GiB and 5% of volume capacity.

## Incident response

| Impact | Owner and response |
| --- | --- |
| Multiple routes are refusing deliveries, the worker is unavailable, or required checks cannot complete | Matt acknowledges the operator-attention alert within 15 minutes, identifies affected repositories, and informs their maintainers of merge impact. Provide an update every 30 minutes until service recovers. |
| One route has credential trouble, repeated audit-publication failures, or sustained backlog | Matt inspects the affected job and the named route within one hour. Escalate to its repository or provider administrator for access or quota changes. Promote to the first row if more routes fail or a release is blocked. |
| One window misses an objective without a current outage | Matt reviews arrivals, refusals, and completions the next working day and records any recurring cause. |

Look up the webhook journal's `request_id` or provider delivery ID. An
acknowledged enqueue includes its durable `job_id`. The worker records that ID,
the route, attempt timestamps and duration, result, and provider ID where
available. Receiver and audit records carry elapsed time in milliseconds.
An audit has a pass ID and, once selected, its job and attempt IDs.
These identifiers suffice for an incident update. Credentials, webhook bodies,
and command output belong outside incident messages.

Provider quota refusals before execution return the daily admission and defer
other jobs using the same configured reader until reset. A permission denial
goes to attention and pauses the reader for 15 minutes. Correct the credential or
target and inspect the saved job. On standalone state, use `cirra requeue` with
a reason. For a coordinated branch-CI job, pause both workers and run
`scripts/requeue-coordinated-branch.py` on the original authoritative host with
the inspected job's digest and a reason. Resume that worker before the standby.
This preserves history and the existing quota sequence. An interrupted branch
observer can recover under a fresh quota charge; uncertain model-review
executions still require their original execution to be reconciled.
SQL and JSON records for a completed PR audit survive an interrupted check
publication. The worker retries up to five times with increasing delays and
honors provider reset times. If a create may have reached GitHub, recovery reads
the check by App, head and audit identity and verifies the recorded result.
Once the provider recovers, restart publication with
`cirra retry-audit-publication --state-dir "$STATE" --job "$AUDIT_JOB" --reason "$REASON"`.
This uses the completed audit and its original admission. If GitHub continues
to return no matching check after an uncertain create, the job returns to
attention for investigation. Close the incident when health is green, a fresh
delivery reaches its expected result, and the affected repositories have been updated.

## Storage retention

The worker counts large pre-upgrade queues in batches and archives old jobs in
the background. Admission under pressure reads at most four indexed candidates
and archives at most one terminal job. A large pre-upgrade queue can briefly
return 503 for new admissions while its initial count finishes. Previously
acknowledged deliveries continue to deduplicate.

The first new writer records the required file-backed queue format. The release
driver checks it before deployment, explicit rollback and automatic recovery.
Managed worker and webhook systemd drop-ins also run this check before startup,
including when an older operator script switches the release symlink. A rollback
refusal preserves the queue, its archived replay keys and outstanding publication
intents. Select a release that reads the recorded format or roll forward with a
fix. Restoring an older full-state backup requires reconciling provider writes and
deliveries since that backup. SQLite remains at schema version 3.

The review queue moves successful or skipped records to `queue/archive/` after
seven days, or earlier under pressure. Audit maintenance archives completed,
superseded or cancelled requests after seven days. Unresolved attention and
failed jobs stay visible until explicitly resolved, including records archived
by an older release. Health has no age cutoff for these failures by default;
`--attention-window` is an explicit historical filter, not an operational default.
Active coordinated hosts also report missing or invalid backup receipts and
backups older than 23 hours, with one hour to capture a new authority's first
backup. Current receipts and
compact delivery and completed-payload keys stay on the service volume for
the lifetime of the installation. Restore these from the same backup as the
worker state after disk recovery.

### Capacity planning for lifetime evidence

Each `cirra health` sample includes `storage_metrics` with the observation time,
volume size, free space, reserve, and SQLite database and write-ahead log sizes
in bytes. Missing files count as zero. A null size means it could not be read.
The routine timer avoids scanning lifetime records.

Weekly and before adding routes, run
`cirra health --state-dir "$STATE" --measure-storage` on the authority. Save
the `storage_metrics` object privately outside the replicated state with the
host and date. Its `retained` groups report counts and logical bytes for
delivery and completion keys, latest audit markers, current receipts,
observer logs and saved review and audit reports. A null `retained` with a
`storage` warning means the scan failed or ran out of time. Repeat off peak.
Compare complete samples from the same volume. Check `df -i "$STATE"` for
inode pressure and `du -sk "$STATE/"` for actual allocated space, including
history. The report bodies are already part of SQLite.

Estimate daily growth from the larger of the past week's and past month's
increase in allocated space divided by elapsed days. Also track any faster
decline in volume free space. Subtract the reserve and space needed for
[backup and restore scratch](private-state-transfer.md) on that volume from
free bytes, then divide by the higher positive daily rate. Forecast inode
exhaustion separately from remaining inodes and daily file growth. A flat
sample supplies no exhaustion date. If either estimate falls below 90 days,
plan extra capacity on both hosts and backup storage, verify a full restore,
and review the transfer manifest against its 64 MiB limit. Add space before
the reserve is reached. Keep replay markers, receipts, logs and reports intact.
Only the eligible history described below can move to cold storage.

### Cold evidence

During a monthly maintenance window, use the existing protected backup storage
or an operator-selected encrypted volume with adequate space for cold evidence.
Choose a **new** directory for each batch so multiple versions remain recoverable.
Keep 30 days on the service volume. The selector covers terminal queue archives,
immutable receipt history, source archives and Git objects of completed
observations, and closed audit-agent logs whose checkouts have been removed.
Current signed witnesses, observer container logs and the SQLite store
stay online. Retain cold evidence according to the repository's recovery policy.

On the Linux host, pause the worker and webhook during final transfer. Set
`ARCHIVE` to the new directory on the backup volume and `MANIFEST` to a
protected temporary file. Confirm the destination mount and sufficient space.
The following commands make a list, copy its exact files, then verify checksums.

```sh
cirra list-cold-evidence --state-dir "$STATE" --older-than-days 30 > "$MANIFEST"
rsync -a --from0 --files-from="$MANIFEST" "$STATE/" "$ARCHIVE/"
rsync -anic --from0 --files-from="$MANIFEST" "$STATE/" "$ARCHIVE/"
```

Proceed only if both transfers exited zero and the checksum comparison printed
no differences. This final pass removes source files only after rsync confirms
they exist at the destination. Keep the manifest with the batch and restart
the services.

```sh
rsync -ac --remove-source-files --from0 --files-from="$MANIFEST" "$STATE/" "$ARCHIVE/"
```

Restore an archived queue record under its original relative path before
explicitly requeuing it. Redelivered webhook payloads still match their compact
completion keys while the original record is in cold storage.
