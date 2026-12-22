# Deploy and roll back the enrolled HA installation

Production runs on `lugos-host` and `intelmac`. Both receive webhooks through
`cirra-hooks.newman.foo`; quorum permits one worker to mutate private state.
The managed state selectors are `/srv/lugos/state/cirra-ha/current` on Linux
and `~/.local/share/cirra-standby/state/current` on the Mac.

Use `scripts/deploy-ha.py` from a trusted checkout with the configured operator
SSH identities. It targets these two hosts only. The standalone
`deploy-release.sh` refuses this topology. No database migration, enrollment,
quorum reset, credential change, or retained-state deletion is part of a release.

## Retiring a GitLab route

GitLab is deprecated. The new service rejects an old GitLab route during
configuration loading, before starting a worker or binding a receiver. New
installations use the GitHub-only service example.

For an existing HA pair, verify the shared pending count and each origin's
private review, audit and uncertain-publication records before retirement.
Keep old captures, signed witnesses, receipts and their backups. Record the
full release SHA, both private configuration revisions and the current owner.

The inbox binds the complete route set. Use the approved pair transition only
for the enrolled Cirra pair. It retains the original GitLab name, repository ID
and intake digest as inert `retired_gitlab` metadata. This preserves the
existing quorum policy and daily counters. Only the GitHub route can receive
or execute work. The transaction removes the old runtime bindings from the
two launchers and their runtime manifests. It leaves stored credentials alone.

The Mac verifies seven authorized IDs across the original webhook, worker and
witness grant manifests. Preserve those files and the native grant verifier.
Before and after switching, run the native `authorize-glas --scope` check in
the Glas interpreter under each service identity. All seven must be present.
The Mac launch agents use separate runtime manifests containing exactly the
approved GitHub and witness bindings for each role. The transaction checks
those subsets against the original grants before and after activation. A
missing grant stops the release.

First confirm Linux has the current worker lease and private authority under
the native worker identity. Verify the latest Linux backup, its independent
restore and its matching Mac recovery cache. Stage the same reviewed release
on both hosts as described below. For this one transition, replace the
ordinary previews and activations with these pair commands. Save both
returned transaction IDs.

```sh
python scripts/deploy-ha.py preview-retirement --sha <40-character-sha>
python scripts/deploy-ha.py worker-stop --host intelmac
python scripts/deploy-ha.py worker-stop --host lugos-host
python scripts/deploy-ha.py retire-gitlab --sha <40-character-sha>
```

Preview requires both workers loaded. The switch requires both paused. It
checks both plans, drains one origin at a time, checks the shared inbox again
and rolls back completed switches on failure. A failed prerequisite or an
interrupted command requires inspecting both journals, selectors, process
identities and authority before resuming. Resolve a mixed pair with the
rollback procedure below. Leave the voters and authority records intact.
Verify the enrolled policy and worker eligibility under the native identities
before restarting Linux, then confirm its lease before starting the Mac.
Preserve any GitHub audit imports awaiting operator action.

After a coordinated retirement, inspect scheduled reconciliation on the active
worker before and after the former reader retry deadline. Each pass must show
a completed GitHub result with a jobs list and no error, branch error or
deferred deadline. Verify that GitLab is absent, both receivers are ready and
the normal health command stays healthy. Use existing delivery and publication
records to check GitHub intake, recovery and local CI/review.

## Stage and check

Commit and validate the release, land its PR, then use its full immutable SHA:

```sh
python scripts/deploy-ha.py stage --host lugos-host --sha <40-character-sha>
python scripts/deploy-ha.py stage --host intelmac --sha <40-character-sha>
python scripts/deploy-ha.py preview --host lugos-host --sha <40-character-sha>
python scripts/deploy-ha.py preview --host intelmac --sha <40-character-sha>
```

Staging verifies the Git archive hash and installs hashed dependencies into a
release-local virtual environment. Existing releases are reused only with a
matching installation receipt. A partial installation is retained for inspection.
Preview checks the live SQLite schema and queue format without writing them.
Any schema change requires a separate migration plan.

Runtime paths resolve through `<service-root>/ha-current`. The transaction
updates the installed HA launchers, worker/webhook services, audit-reader mount,
health runtime, backup runtime, and donor-refresh runtime. Existing confinement,
credentials, state selectors, and voter membership remain in place.

An observer implementation change requires a new policy definition digest. The
tool retains the original policy as `intake-<route>.yaml`: admission uses that
original identity while execution uses the new observer pin. Compatibility is
limited to the `cirra/isolated-tests` definition digest; changing model, quotas,
repositories, check source, or other policy fields is refused. The quorum's
existing policy keys and daily counters are never reset.

**Deploy the Mac input staging fix on both hosts at the same exact revision.**
The observer digest includes the bytes of `observer.py` even on Linux. Stage,
preview and activate the same full commit SHA on both hosts and verify each
route's execution pin with that release. Copying the module onto the standby
alone would leave its pins stale and the worker would refuse those jobs.

On `intelmac`, the dedicated Colima VM for `cirra-ha-observer` must see
`~/.local/share/cirra-standby/observer-work` at the same absolute path,
read-only. Keep the private state tree outside the VM. The Mac worker needs
write access to that existing directory to create a private temporary parent
for each run. Only `source.tar`, the verified `runner.py` and `commands.json`
enter the container's read-only `/input` mount. Test the pinned image with the
native worker account and confirm the temporary directory disappears after a
successful run and a timeout. Receipts and logs stay in private state.

## Roll out with one healthy origin

### Native Linux stop and restart

Install `scripts/drain-systemd-worker.py` as the root-owned, mode-0644 file
`/usr/local/libexec/cirra-ha/drain-worker.py`, and install
`examples/systemd/ha/cirra-ha-worker.service.d/90-graceful-stop.conf` in the
matching `/etc/systemd/system/` drop-in directory. Run `systemctl daemon-reload`;
the next stop uses the helper without restarting the running worker. Keep the
helper outside release directories so an application rollback retains it.

The Glas launcher is the service's main PID. Without the stop helper, systemd
sends SIGTERM to both the Cirra worker and its observer subprocess. An interrupted
observer consumes a retry and repeated stops can leave a branch job in
`attention`, making `cirra-health.service` fail even after later work succeeds.

The helper verifies the heartbeat's invocation, cgroup and worker command,
pins the worker with a Linux pidfd, and signals only that worker. It waits up to
20 minutes for the current pass to finish before systemd performs process-group
cleanup. The unit's stop timeout is 21 minutes. A failed identity check or expired
drain deadline is logged and falls back to systemd's normal stop cleanup; inspect
the job before retrying. This does not suppress health failures or reset retries.

Use the coordinated procedure below for maintenance and recovery: pause the Mac
standby first to prevent an unintended authority transfer while Linux is stopped.

### Coordinated release sequence

First verify a fresh recoverable backup and that Linux holds authority. If the
Mac is active, use the existing coordinated handback procedure first. Stop the
Mac standby, then drain Linux; webhook receivers remain running:

```sh
python scripts/deploy-ha.py worker-stop --host intelmac
python scripts/deploy-ha.py worker-stop --host lugos-host
python scripts/deploy-ha.py activate --host intelmac --sha <40-character-sha>
python scripts/deploy-ha.py activate --host lugos-host --sha <40-character-sha>
```

Each activation verifies the other origin's health and that both workers are
paused. When the dedicated Cirra tunnel connector is installed, it also checks
that both connectors are ready on the same tunnel. It gracefully stops this
host's connector while its receiver is still serving, switches the receiver,
then rejoins the connector and verifies readiness. Rollback uses the same
sequence. If the origin cannot recover, its connector stays disconnected so
traffic can use the healthy peer. The unrelated shared Cloudflare service is
never stopped.

It waits for scheduled backup/refresh work to finish, pauses their
schedulers during the switch, then restores the schedules. A host-local lock
rejects concurrent operators. The saved transaction contains the exact previous
files and pointer, and remains private on that host. Startup failure restores
the previous runtime and configuration automatically. Workers remain paused
until the operator resumes them.

If an inspected branch CI job requires reconciliation, use
`requeue-coordinated-branch.py` under the native role environment while both
workers are paused. It checks the exact job digest, original data authority,
selector, lease and worker lock. It preserves history and daily budget usage;
it cannot retry an uncertain model review.

```sh
python scripts/deploy-ha.py worker-start --host lugos-host
python scripts/deploy-ha.py worker-start --host intelmac
python scripts/deploy-ha.py probe --host lugos-host
python scripts/deploy-ha.py probe --host intelmac
```

Check running process revisions, observer pins, Linux `cirra health`, native
Git check readback, the public `/healthz`, a fresh verified backup, and the Mac
donor-refresh receipt. Health includes unresolved failures regardless of age;
a green receiver probe alone does not establish worker or backup health.
Once the HA route is verified, disable and stop the unused
`cirra-webhook.service` on port 8796. Keep the original `cirra-worker.service`
fenced and stopped. Pending session audits require explicit import or disposition;
deployment does not cancel or accept them.

## Rollback

Save the transaction ID returned by each activation. Pause both workers in the
same order, then roll back one host at a time:

```sh
python scripts/deploy-ha.py rollback --host intelmac --transaction <transaction-id>
python scripts/deploy-ha.py rollback --host lugos-host --transaction <transaction-id>
```

Rollback requires a healthy peer, checks that the old release supports the
current schema/queue format, restores the saved files and pointer, and verifies
receiver readiness. It does not revert private state or quotas. Files introduced
by the release are retained inside the deployment journal. Resume workers and
repeat the operational checks. If a transaction was interrupted, inspect its
on-host `ha-deployments/<id>/transaction.json` and roll it back before activating
another release; do not discard its journal.
