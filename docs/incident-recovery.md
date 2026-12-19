# Recover managed Linux notifications

## Activate and inspect

The normal HA release selector does not update the host's incident bundle.
From the intended Cirra release on the Linux host, check the installed files
and render a rehearsal under a protected directory. The stage contains local
route settings. Keep it private.

```sh
sudo python3 scripts/install-incident-wiring.py --check
sudo python3 scripts/install-incident-wiring.py --stage /root/cirra-incident-stage
```

A mismatch exits 1. Investigate unexpected configuration changes first.
When an update is due, choose a fresh rollback directory under a private parent.
Apply verifies units and reloads the manager without restarting running services.
Recheck the bytes and the effective units separately.

```sh
sudo python3 scripts/install-incident-wiring.py --apply /root/cirra-incident-rollback
sudo python3 scripts/install-incident-wiring.py --check
systemctl show cirra-{health,standby-refresh,private-backup}.service cirra-private-backup@seed.service -p Id -p OnFailure -p TimeoutStartUSec
systemctl show cirra-health-{alert,resolve}@health.service -p Id -p OnSuccess
systemctl show cirra-incident-deliver@health.service -p LoadState -p NeedDaemonReload -p Restart -p RestartPreventExitStatus
```

Use Bash for brace expansion. Expect each producer's matching alert instance,
both backup units targeting private-backup, and a 25-minute backup payload.
Alert and resolve must trigger delivery for the same source. Check all three
sources. Expect loaded, no reload needed, restart on failure and no restart on 78.
If reverting, first ensure delivery is idle, queues are empty and no backup is
in flight. Older readers ignore lease and quarantine data. Use the saved
directory with `--restore` and recheck the effective units.

## Investigate delivery

Set `source` to `health`, `standby-refresh` or `private-backup`.
Inspect failed producer and delivery units even when the receiver is unavailable.

```sh
source=health
unit=cirra-incident-deliver@$source.service
bundle=/usr/local/libexec/cirra-ha/incident.pyz
sudo -u cirra-ha /usr/bin/python3 -I -B "$bundle" status "$source"
sudo journalctl -u "$unit" -n 30 --no-pager
```

A 45-second claim covers each 30-second send. Transient failures retry with
jitter over increasing delays of up to 10, 20, 40 and 80 seconds. Five claims
or a permanent rejection quarantine the head. Status exits 78. Later events
wait in order. Each new alert reserves its resolution within a 32-event limit.
If a producer reports `BacklogFull`, restore delivery and rerun the affected
check. No admitted event is evicted.

Correct the route or receiver first and check for prior acceptance. A lost
acknowledgement can cause duplicate delivery. Only for quarantine, rearm the
same events with `replay`. Then start delivery and inspect status again.

```sh
sudo -u cirra-ha /usr/bin/python3 -I -B "$bundle" replay "$source"
sudo systemctl reset-failed "$unit"
sudo systemctl start --no-block "$unit"
```

Keep all state files intact. After a backup client timeout at 26 minutes, the
next supervisor checks the prior generation's unit and job before retrying.
A finite `scripts/with-glas.py` command exits 124 at 30 minutes. Check the
command's outcome before repeating it. The built-in servers and continuous
worker run without this limit. Reserve `--supervised --exec` for a daemon.
