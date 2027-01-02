"""Tie a publisher lease to recoverable, current private state on a data host."""

import json
import re
import uuid
from datetime import UTC, datetime

from cirra.domain import CirraError, canonical, digest
from cirra.publish import write_receipt
from cirra.quorum import QuorumUnavailable

AUTHORITY = "data/authority"
FAILBACK_READY = "data/failback-ready"
FAILBACK_HANDOFF = "data/failback-handoff"
FAILBACK_LAST = "data/failback-last"
FAILBACK_READY_TTL = 60
FAILBACK_MISSING_GRACE = 60
DEFAULT_FAILBACK_SOAK = 300
DEFAULT_FAILBACK_COOLDOWN = 1800
DEFAULT_FAILBACK_HANDOFF_TIMEOUT = 1800
DAY = 24 * 60 * 60
HEX = re.compile(r"[0-9a-f]{64}")


def _compare(owner, checks, puts, deletes=()):
    if deletes:
        return owner.compare(checks, puts, deletes=deletes)
    return owner.compare(checks, puts)


def valid_failback_ready(record):
    return (
        isinstance(record, dict)
        and set(record) == {"host", "epoch", "ready_since"}
        and all(isinstance(record[k], str) and HEX.fullmatch(record[k]) for k in ("host", "epoch"))
        and type(record["ready_since"]) is int
    )


def valid_failback_handoff(record):
    return (
        isinstance(record, dict)
        and set(record)
        == {"host", "target", "epoch", "tip", "started_at", "deadline", "backup_ready"}
        and all(
            isinstance(record[k], str) and HEX.fullmatch(record[k])
            for k in ("host", "target", "epoch", "tip")
        )
        and type(record["started_at"]) is int
        and type(record["deadline"]) is int
        and record["deadline"] >= record["started_at"]
        and type(record["backup_ready"]) is bool
    )


def valid_failback_last(record):
    return (
        isinstance(record, dict)
        and set(record) == {"at", "epoch", "from_epoch"}
        and type(record["at"]) is int
        and all(
            isinstance(record[k], str) and HEX.fullmatch(record[k]) for k in ("epoch", "from_epoch")
        )
    )


def _read(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return None


def _stamp():
    return int(datetime.now(UTC).timestamp())


def _fresh(timestamp, now):
    return type(timestamp) is int and -60 <= now - timestamp < DAY


def valid_authority(record):
    return (
        isinstance(record, dict)
        and set(record) == {"host", "epoch", "tip", "session", "floor", "target"}
        and all(
            isinstance(record[key], str) and HEX.fullmatch(record[key])
            for key in ("host", "epoch", "tip", "session")
        )
        and type(record["floor"]) is int
        and (
            record["target"] is None
            or (isinstance(record["target"], str) and HEX.fullmatch(record["target"]) is not None)
        )
    )


class DataAuthority:
    def __init__(self, inbox):
        self.quorum = inbox.quorum
        self.root = inbox.queue.directory.parent
        self.config = inbox.quorum.config
        self.host = inbox.opaque(["data-host", self.config.node])
        self.primary = inbox.opaque(["data-host", self.config.preferred_node])
        self.secondary = inbox.opaque(["data-host", self.config.standby_node])

    def _current(self, client):
        raw = client.get(AUTHORITY)
        if raw is None:
            return None
        try:
            record = json.loads(raw)
        except (ValueError, TypeError):
            raise CirraError("invalid data-host authority") from None
        if (
            not valid_authority(record)
            or raw != canonical(record)
            or record["host"] not in (self.primary, self.secondary)
            or record["target"] not in (None, self.primary, self.secondary)
        ):
            raise CirraError("invalid data-host authority")
        return record

    def _local(self, current):
        local = _read(self.root / "data-authority.json")
        intent = _read(self.root / "data-authority-intent.json")
        # A process can lose the successful CAS reply or crash before writing
        # the local copy. A prepared transition is evidence only if quorum committed it.
        if (
            current is not None
            and isinstance(intent, dict)
            and current == intent.get("after")
            and local == intent.get("before_local")
        ):
            return current
        return local

    def _receipt_time(self, filename, expected, now, *, exact):
        receipt = _read(self.root / filename)
        if not expected or not isinstance(receipt, dict):
            return None
        if not all(
            isinstance(receipt.get(key), str) and HEX.fullmatch(receipt[key])
            for key in ("snapshot_id", "epoch", "tip", "host")
        ):
            return None
        keys = ("host", "epoch", "tip") if exact else ("host", "epoch")
        if any(receipt[key] != expected[key] for key in keys):
            return None
        try:
            captured = datetime.fromisoformat(receipt["captured_at"])
            if captured.utcoffset() is None:
                return None
            stamp = int(captured.timestamp())
        except (KeyError, ValueError, TypeError, OverflowError):
            return None
        return stamp if _fresh(stamp, now) else None

    def _restored_own_tenure(self, current):
        restored = _read(self.root / "data-restored.json")
        return isinstance(restored, dict) and restored.get("epoch") == current["epoch"]

    def _original(self, current, local):
        return bool(
            current
            and current["host"] == self.host
            and current["target"] is None
            and local == current
            and not self._restored_own_tenure(current)
        )

    def _candidate(self, current):
        if not current:
            return False
        local = self._local(current)
        if not valid_authority(local):
            return False
        now = _stamp()
        if current["target"] is None and current["host"] == self.host:
            # A restored copy of this host's own tenure cannot substitute for
            # the original state, even if it was captured in the middle of a pass.
            return self._original(current, local) and (
                _fresh(current["floor"], now)
                or self._receipt_time("data-backup.json", current, now, exact=False) is not None
            )
        if current["target"] is not None:
            allowed = current["target"] == self.host and local == current
        else:
            allowed = (
                current["host"] != self.host
                and local["host"] == current["host"]
                and local["epoch"] == current["epoch"]
                and local["target"] is None
            )
        return (
            allowed and self._receipt_time("data-restored.json", local, now, exact=True) is not None
        )

    def eligible(self):
        return self._candidate(self._current(self.quorum))

    def can_recover_backup(self):
        """Allow a backup on the original current tree even after its recovery point expires."""
        current = self._current(self.quorum)
        return self._original(current, self._local(current))

    def activate_backup(self, owner):
        """Bind a backup pass to the original tenure without refreshing its deadline."""
        current = self._current(owner)
        if not self._original(current, self._local(current)):
            raise QuorumUnavailable(
                "backup requires the original unfrozen authoritative private state"
            )
        self._finish_local(current)
        self._bind_session(owner, current)

    def accepts_restore(self):
        current = self._current(self.quorum)
        return bool(current and current["host"] != self.host and self._candidate(current))

    def expected_donor(self):
        current = self._current(self.quorum)
        if (
            current
            and current["host"] != self.host
            and (current["target"] == self.host or current["target"] is None)
        ):
            return current["host"]
        return None

    def _optional_record(self, client, key, validator):
        raw = client.get(key)
        if raw is None:
            return None
        try:
            record = json.loads(raw)
        except (ValueError, TypeError):
            return None
        if not validator(record) or raw != canonical(record):
            return None
        return record

    def failback_ready(self, client=None):
        return self._optional_record(client or self.quorum, FAILBACK_READY, valid_failback_ready)

    def failback_handoff(self, client=None):
        return self._optional_record(
            client or self.quorum, FAILBACK_HANDOFF, valid_failback_handoff
        )

    def failback_last(self, client=None):
        return self._optional_record(client or self.quorum, FAILBACK_LAST, valid_failback_last)

    def _auto_failback_enabled(self):
        return getattr(self.config, "auto_failback", True) is True

    def _cooldown_satisfied(self, client, now):
        cooldown = getattr(self.config, "failback_cooldown_seconds", DEFAULT_FAILBACK_COOLDOWN)
        last = self.failback_last(client)
        return last is None or now - last["at"] >= cooldown

    def failback_target_epoch(self, now=None):
        """Return the active secondary epoch when preferred primary should advertise readiness."""
        if (
            not self._auto_failback_enabled()
            or self.host != self.primary
            or getattr(self.config, "recovery_archive", None) is None
        ):
            return None
        current = self._current(self.quorum)
        if not current or current["host"] != self.secondary:
            return None
        if current["target"] == self.primary:
            return current["epoch"]
        if current["target"] is not None:
            return None
        now = _stamp() if now is None else now
        if not self._cooldown_satisfied(self.quorum, now):
            return None
        return current["epoch"]

    def should_begin_failback(self, now=None):
        """Return True on the active secondary once the preferred primary soaked cleanly."""
        if not self._auto_failback_enabled() or self.host != self.secondary:
            return False
        current = self._current(self.quorum)
        if not self._original(current, self._local(current)):
            return False
        ready = self.failback_ready(self.quorum)
        if not ready or ready["host"] != self.primary or ready["epoch"] != current["epoch"]:
            return False
        now = _stamp() if now is None else now
        soak = getattr(self.config, "failback_soak_seconds", DEFAULT_FAILBACK_SOAK)
        if now - ready["ready_since"] < soak:
            return False
        return self._cooldown_satisfied(self.quorum, now)

    def begin_failback_handoff(self, owner, *, timeout_seconds=None, now=None):
        """Atomically freeze secondary authority for preferred primary with a bounded deadline."""
        if self.host != self.secondary:
            raise CirraError("only the active standby host can begin automatic failback")
        current = self._current(owner)
        if not self._original(current, self._local(current)):
            raise QuorumUnavailable(
                "automatic failback requires the original unfrozen secondary state"
            )
        self._finish_local(current)
        now = _stamp() if now is None else now
        timeout = (
            getattr(
                self.config,
                "failback_handoff_timeout_seconds",
                DEFAULT_FAILBACK_HANDOFF_TIMEOUT,
            )
            if timeout_seconds is None
            else timeout_seconds
        )
        frozen = {
            **current,
            "tip": self._token(),
            "session": digest(["private-session", owner.token]),
            "target": self.primary,
        }
        handoff = {
            "host": self.secondary,
            "target": self.primary,
            "epoch": current["epoch"],
            "tip": frozen["tip"],
            "started_at": now,
            "deadline": now + timeout,
            "backup_ready": False,
        }
        self._commit(
            owner,
            current,
            frozen,
            extra_puts={FAILBACK_HANDOFF: canonical(handoff)},
        )
        return handoff

    def handoff_backup_complete(self, now=None):
        """Return True once data-backup.json matches this host's exact frozen handoff tip."""
        local = _read(self.root / "data-authority.json")
        if (
            not valid_authority(local)
            or local["host"] != self.host
            or local["target"] != self.primary
        ):
            return False
        now = _stamp() if now is None else now
        return self._receipt_time("data-backup.json", local, now, exact=True) is not None

    def mark_failback_backup_ready(self, owner):
        current = self._current(owner)
        handoff = self.failback_handoff(owner)
        if (
            not current
            or not handoff
            or current["host"] != self.host
            or current["target"] != self.primary
            or handoff["epoch"] != current["epoch"]
            or handoff["tip"] != current["tip"]
        ):
            raise QuorumUnavailable("failback handoff changed before backup publication")
        updated = {**handoff, "backup_ready": True}
        if not owner.compare(
            {AUTHORITY: canonical(current), FAILBACK_HANDOFF: canonical(handoff)},
            {FAILBACK_HANDOFF: canonical(updated)},
        ):
            raise QuorumUnavailable("failback handoff changed during backup completion")
        return updated

    def handoff_timed_out_or_target_gone(self, handoff, now=None):
        now = _stamp() if now is None else now
        if now >= handoff["deadline"]:
            return True
        ready = self.failback_ready(self.quorum)
        if ready is None or ready["host"] != self.primary or ready["epoch"] != handoff["epoch"]:
            return now - handoff["started_at"] >= FAILBACK_MISSING_GRACE
        return False

    def should_abort_stale_handoff(self, now=None):
        """Return True on secondary if an automatic failback handoff expired or target vanished."""
        if self.host != self.secondary:
            return False
        current = self._current(self.quorum)
        if (
            not current
            or current["host"] != self.host
            or current["target"] != self.primary
            or self._local(current) != current
            or self._restored_own_tenure(current)
        ):
            return False
        handoff = self.failback_handoff(self.quorum)
        if (
            not handoff
            or handoff["host"] != self.host
            or handoff["target"] != self.primary
            or handoff["epoch"] != current["epoch"]
            or handoff["tip"] != current["tip"]
        ):
            return False
        return self.handoff_timed_out_or_target_gone(handoff, now=now)

    def abort_failback_handoff(self, owner, *, now=None):
        """Atomically unfreeze an automatic failback handoff back to this untouched secondary."""
        if self.host != self.secondary:
            raise CirraError("only the frozen secondary host can abort automatic failback")
        current = self._current(owner)
        if (
            not current
            or current["host"] != self.host
            or current["target"] != self.primary
            or self._local(current) != current
            or self._restored_own_tenure(current)
        ):
            raise QuorumUnavailable("failback handoff is no longer active on this host")
        self._finish_local(current)
        now = _stamp() if now is None else now
        unfrozen = {
            **current,
            "tip": self._token(),
            "session": digest(["private-session", owner.token]),
            "target": None,
        }
        # Record cooldown backoff so persistent backup/network faults do not immediately re-freeze.
        backoff = {
            "at": now,
            "epoch": current["epoch"],
            "from_epoch": current["epoch"],
        }
        deletes = (FAILBACK_HANDOFF,) if owner.get(FAILBACK_HANDOFF) is not None else ()
        self._commit(
            owner,
            current,
            unfrozen,
            extra_puts={FAILBACK_LAST: canonical(backoff)},
            deletes=deletes,
        )
        return unfrozen

    def failback_status(self):
        return {
            "auto_failback": self._auto_failback_enabled(),
            "ready": self.failback_ready(self.quorum),
            "handoff": self.failback_handoff(self.quorum),
            "last": self.failback_last(self.quorum),
        }

    def _commit(self, owner, old, new, *, extra_puts=None, deletes=()):
        local = _read(self.root / "data-authority.json")
        write_receipt(
            self.root / "data-authority-intent.json",
            {"before_local": local, "after": new},
            history=False,
        )
        puts = {AUTHORITY: canonical(new), **(extra_puts or {})}
        if not _compare(owner, {AUTHORITY: canonical(old) if old else None}, puts, deletes=deletes):
            raise QuorumUnavailable("data-host authority changed during the transition")
        write_receipt(self.root / "data-authority.json", new, history=False)

    def _finish_local(self, current):
        if _read(self.root / "data-authority.json") != current and self._local(current) == current:
            write_receipt(self.root / "data-authority.json", current, history=False)

    @staticmethod
    def _token():
        return digest(["private-state-version", uuid.uuid4().hex])

    def _new(self, owner, floor):
        return {
            "host": self.host,
            "epoch": self._token(),
            "tip": self._token(),
            "session": digest(["private-session", owner.token]),
            "floor": floor,
            "target": None,
        }

    def initialize(self, owner):
        if self.host != self.primary:
            raise CirraError("only the preferred data host can initialize private authority")
        current = self._current(owner)
        if current is None:
            if _read(self.root / "data-authority.json") is not None:
                raise CirraError("private state already belongs to a different authority")
            self._commit(owner, None, self._new(owner, _stamp()))
        elif (
            current["host"] != self.host
            or current != self._local(current)
            or self._restored_own_tenure(current)
        ):
            raise CirraError("existing authority differs from this primary's private state")
        else:
            self._finish_local(current)

    def activate(self, owner):
        current = self._current(owner)
        if not self._candidate(current):
            raise QuorumUnavailable(
                "worker needs a current verified copy of authoritative private state"
            )
        self._finish_local(current)
        if current["host"] != self.host:
            local = self._local(current)
            now = _stamp()
            captured = self._receipt_time("data-restored.json", local, now, exact=True)
            if captured is None:
                raise QuorumUnavailable("the restored private state expired during promotion")
            new = self._new(owner, captured)
            handoff = self.failback_handoff(owner)
            extra_puts = {}
            deletes = ()
            if handoff is not None:
                deletes = (FAILBACK_HANDOFF,)
                if self.host == self.primary and handoff["epoch"] == current["epoch"]:
                    extra_puts[FAILBACK_LAST] = canonical(
                        {"at": now, "epoch": new["epoch"], "from_epoch": current["epoch"]}
                    )
            self._commit(owner, current, new, extra_puts=extra_puts, deletes=deletes)
        else:
            self._bind_session(owner, current)

    def _bind_session(self, owner, current):
        if current["session"] != digest(["private-session", owner.token]):
            self._advance(owner, current)
        elif not owner.compare({AUTHORITY: canonical(current)}, {}):
            raise QuorumUnavailable("another host owns this private state")

    def _advance(self, owner, current):
        self._commit(
            owner,
            current,
            {**current, "tip": self._token(), "session": digest(["private-session", owner.token])},
        )

    def checkpoint(self, owner):
        current = self._current(owner)
        if (
            not current
            or current["host"] != self.host
            or current["target"]
            or current["session"] != digest(["private-session", owner.token])
            or self._restored_own_tenure(current)
            or self._local(current) != current
        ):
            raise QuorumUnavailable("cannot checkpoint a different private state")
        self._finish_local(current)
        self._advance(owner, current)

    def freeze(self, owner, target_node):
        hosts = {self.config.preferred_node: self.primary, self.config.standby_node: self.secondary}
        target = hosts.get(target_node)
        if target is None or target == self.host:
            raise CirraError("transfer must select the other configured data host")
        current = self._current(owner)
        if (
            not current
            or current["host"] != self.host
            or self._restored_own_tenure(current)
            or self._local(current) != current
        ):
            raise CirraError("transfer requires the current authoritative private state")
        self._finish_local(current)
        if current["target"] != target:
            self._commit(owner, current, {**current, "tip": self._token(), "target": target})
        return {"frozen": self.config.node, "target": target_node}
