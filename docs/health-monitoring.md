# Health and recovery monitoring

Cirra exposes different checks for accepting deliveries, processing work and
maintaining a recoverable private state. A successful receiver probe alone does
not prove that an audit has finished or that another host can take over.

## Public receiver readiness

`GET /healthz` on the webhook receiver answers HTTP 200 when the receiver can
confirm admission readiness, and HTTP 503 with a generic status when it cannot.

The managed deployment uses `/startupz` before moving a connector. It still
requires the matching quorum policy and a valid counter. A queue exactly at
capacity may pass startup so paused workers can return and drain it. Older
receivers return 404 on that path and are checked using `/healthz` instead.

In standalone mode, the receiver checks the bounded queue-slot count and probes
writes in the state, queue and existing delivery-receipt directories. It waits at
most 0.2 seconds for the admission lock. It does not enqueue a test job, scan all
job records or reclaim completed work. A full queue, pending legacy census,
invalid capacity record or failed storage probe produces 503. A later successful
check returns 200 without restarting the receiver.

Coordinated mode checks the shared policy and pending count in quorum. A
missing, invalid or full counter returns 503. The check neither reserves a slot
nor prevents the worker from draining a full queue. A receiver with capacity
can accept work while its local worker is on standby or paused.

Use `GET /livez` for process liveness during deployment. It can succeed while
admission is unavailable. Keep the public readiness probe on `/healthz` and
monitor [both receivers' traffic](worker-operations.md#scheduled-traffic-report),
worker progress and recovery evidence separately.

## Worker health and audit warnings

`cirra health --state-dir <selected-state>` returns JSON. `healthy` and `problems`
continue to determine its exit code: 0 for healthy, 1 for an operational problem.
The additional `warnings` array does not change the exit code. Existing audit
failures and unreadable queue records remain operational problems.

Audit requests in `awaiting_import` or `deferred` warn when their original request
is more than 48 hours old. `audit_metrics.waiting` reports each state's count and
oldest request age. A worker poll that updates the record does not reset that
age. Cancelled or superseded work is excluded. The metric measures request age,
not the exact time spent in the current state.

Supply `--service-config <service.yaml>` to evaluate repository full-audit ages
against each configured route's `audit.full.max_age_days`. A missing or overdue
baseline produces an `audit-baseline` warning. Structural full audits of a pull
request do not replace the repository baseline. If two routes describe the
same repository, the stricter configured age is used.

Without service configuration, existing baseline ages are still reported, but
`baseline_policy_known` is false and `overdue` is null. No policy expiry is
inferred. The health check opens existing audit state read-only and never creates
or upgrades a database for this visibility. An unreadable baseline or a bounded
query limit produces a warning rather than a false service outage.

Use the availability exit code for an operational heartbeat. Route audit warnings
to a separate work-status notification if desired; they are not an empty-queue
release requirement.

## Backup and standby freshness

On a coordinated active worker, a missing, mismatched or 23-hour-old backup is an
operational problem. A new authority retains the existing one-hour grace period
to replace its donor's backup. A frozen transfer is checked through coordination.

On a coordinated standby worker, health accepts either a matching installed
restore or the verified promotion archive selected by the supplied service
configuration's `coordination.recovery_archive`. Refresh downloads and verifies
that cache without replacing an eligible installed restore. The installed copy
can therefore age while a newer recovery point remains available for promotion.

The installed restore must match the local donor authority's host, epoch and tip.
The cache's native `.receipt.json` must match the same local donor host and epoch;
its tip can have advanced. Health requires the native `fetched` receipt, valid
snapshot identifiers and a SHA-256 match against the archive's current bytes.
Both paths reject captures 23 hours old, more than one minute in the future or
without a timezone. These checks alert before the 24-hour promotion freshness
limit. A recent file modification time does not refresh a capture's age.

Cache checks refuse symlinks, hardlinks, nonregular files, replacements during
verification and, on Unix, files owned by neither the running user nor root or
readable by a group or others. The receipt is limited to 4 KiB; hashing reads at
most 2 GiB in 1 MiB chunks and checks a ten-second deadline between reads. Health
does not unpack archives, contact quorum or load transfer credentials. It relies
on the protected receipt written by the native archive verifier. An unavailable
or rejected cache leaves a fresh installed restore eligible. Without service
configuration, only installed evidence is considered.

`recovery_metrics` reports the worker state, the 23-hour warning threshold and
each local backup/restore capture time and age. `restore.eligible` describes the
installed evidence; `restore_cache` reports whether a configured cache was
checked, its capture age, eligibility and sanitized validation status.
`standby_source` is `installed`, `cached` or null. The active role requires its
backup and does not hash the standby cache. The other receipt can belong to a
previous tenure and its age alone is not an availability verdict. These are local
recovery checks: they do not independently prove the donor still owns quorum,
that a current promotion would succeed or that an external notification arrived.

Run health monitoring on both data hosts and route alerts through a path that
survives loss of either host. Monitor receiver reachability and missing host
heartbeats externally as well: a stopped host cannot emit its own failed check.

## Independent heartbeat publisher

`scripts/report-health.py` runs the native health check and sends its result to
Uptime Kuma directly. Each host has its own push monitor. A separate shared
active-worker monitor receives updates only from a worker reporting `running`
with a current heartbeat and no coordination failure. A standby or stale running
record never refreshes that shared monitor.

```text
python scripts/report-health.py --state-dir <selected-state> --service-config <service.yaml> --host-heartbeat-file <private-host-url-file> --active-heartbeat-file <private-active-url-file>
```

Each credential file contains one base URL ending in `/api/push/<token>`, without
query parameters or a fragment. Keep it private (mode 0600 or 0400 on Unix).
The Linux service also accepts systemd's root-owned 0440 ACL credentials,
only inside its declared `/run/credentials/<unit>.service` mount. Ordinary
group-readable URL files remain refused.
Symlinks, nonregular files, oversized files, URL credentials and redirects are
refused. Non-loopback URLs require HTTPS with server identity verification.
The publisher uses the system trust store unless the service configuration
directory contains `monitoring-ca.pem`. That public certificate bundle applies
only to heartbeat requests. Plain HTTP is limited to loopback IPs.
Secret URLs and receiver error
bodies are never logged. No automatic retry can amplify a failing receiver.
For the dedicated relay, `destination_refused` means the path or token was
refused (404). `upstream_failed` means the relay could not confirm the update
with Kuma (502). Other non-success responses use `http`.

For the dedicated LAN relay, install `scripts/kuma-relay.py` as the root-owned
`/usr/local/libexec/cirra-kuma-relay.py` on the monitoring host. Render
`examples/systemd/ha/cirra-kuma-relay.service` with the relay's LAN address
and both reporter source addresses. Provision a dedicated server key, a
certificate with the relay IP subject alternative name, and an allowlist
containing one SHA-256 digest per authorized push token under the unit's
credential paths. Keep these files private. Only the public certificate or its
issuing CA belongs on the reporters. Verify the certificate from each reporter
with a direct HTTPS GET to `/healthz` on port 18443 before switching over.
The relay accepts exact Cirra pushes from those sources and forwards to the
loopback Kuma listener. Check certificate expiry during monthly maintenance.
Distribute overlapping trust before renewal, verify both timers and keep the
previous trust until both hosts acknowledge the change.

The publisher sends `status=up` or `status=down` and requires the receiver's
successful acknowledgement. This follows [Kuma's push endpoint](https://github.com/louislam/uptime-kuma/blob/master/server/routers/api-router.js).
The default network timeout is five seconds per update, including a response-body
deadline, with a 4 KiB response limit. A health or notification failure produces
a nonzero exit code and a sanitized result. Audit warnings alone still send `up`.
An unavailable native health check sends the host monitor `down` and leaves the
shared active monitor untouched.

The site examples are `examples/launchd/foo.newman.cirra-health.plist` (every five
minutes) and `examples/systemd/ha/cirra-health.service.d/zzz-kuma-push.conf` (using
the existing Linux timer). Linux reads the URL files through systemd credentials;
the Mac reads private files under its HA configuration directory. Configure
Kuma's missing-heartbeat window longer than the five-minute schedule and verify
both notification and recovery delivery before counting the monitors as live.
The publisher does not depend on lugos-host's local event-ingest service.
