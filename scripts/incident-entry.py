"""Entrypoint for the self-contained Cirra notification bundle on the Linux host."""

import json
import os
import sys

from cirra import backup_observation, health_notify, incidents, release_readiness


def main(args):
    if args == ["preflight"]:
        print(release_readiness.native_probe())
        return 0
    if args[:1] == ["backup"]:
        return backup_observation.main(args[1:])
    if len(args) == 2 and args[0] in {"alert", "resolve", "deliver", "replay", "status"}:
        return incidents.main()
    if len(args) == 2 and args[0] == "post" and args[1] in {"alert", "resolve"}:
        event = json.loads(sys.stdin.buffer.read(8193))
        expected = "requested" if args[1] == "alert" else "resolved"
        if (
            event.get("source") != "cirra-health"
            or event.get("type") != "operator_attention." + expected
            or event.get("dedupe_key") not in {f"cirra-{s}-lugos-host" for s in incidents.UNITS}
        ):
            raise ValueError("invalid managed incident")
        try:
            health_notify.post_event(event, os.environ.get("LUGOS_EVENT_AUTH_TOKEN"))
        except health_notify.PermanentRejection:
            return incidents.QUARANTINE_EXIT
        return 0
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        print("Cirra notification operation failed", file=sys.stderr)
        sys.exit(1)
