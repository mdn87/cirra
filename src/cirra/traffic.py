"""Closed UTC traffic windows. Only bounded, opaque webhook observations reach voters."""

import json
import math
import re
import threading
import time
from collections import defaultdict
from datetime import UTC, datetime

from cirra.domain import CirraError, canonical

PREFIX = "traffic/v1/"
STEP = 300
HOUR = 3600 // STEP
DAY = HOUR * 24
MAX_ROWS = 192  # Per origin-hour. The entire 48h ring fits in one 2 MiB voter page.
MIN_SAMPLES = 100


class Windows:
    """Swap local batches off the request path. Never attest a partial startup window."""

    def __init__(self, seconds, limit):
        self.seconds, self.limit = seconds, limit
        self.lock = threading.Lock()
        self.start = self.current = int(time.time()) // seconds
        self.samples = {}

    def record(self, sample):
        with self.lock:
            slot = int(time.time()) // self.seconds
            if self.start < slot <= self.current + 1:
                rows = self.samples.setdefault(slot, [])
                if rows is not None:
                    if len(rows) >= self.limit:
                        self.samples[slot] = None
                    else:
                        rows.append(sample)

    def close(self):
        with self.lock:
            now = int(time.time()) // self.seconds
            if now == self.current:
                return None
            old, self.current = self.current, now
            if now != old + 1:
                self.samples.clear()
                self.start = now
            elif old > self.start:
                return old, self.samples.pop(old, [])


def percentiles(rows):
    """Nearest-rank p99, with the sample count visible even below the alert floor."""
    groups = defaultdict(list)
    for route, duration in rows:
        groups[route].append(duration)
    return {
        route: {"samples": len(values), "p99_ms": sorted(values)[math.ceil(len(values) * 0.99) - 1]}
        for route, values in groups.items()
    }


def sustained(previous, latest, threshold):
    def slow(window, route):
        row = window.get(route)
        return row and row["samples"] >= MIN_SAMPLES and row["p99_ms"] > threshold

    return sorted(key for key in latest if slow(previous, key) and slow(latest, key))


def bucket(origin, hour):
    return f"{PREFIX}{origin}/{hour % 48}"


def publish(quorum, origin, slot, rows):
    """One writer per origin, one conditional write. A failed flush leaves a gap."""
    hour, part = divmod(slot, HOUR)
    key = bucket(origin, hour)
    old = quorum.get(key)
    prior, parts = json.loads(old) if old is not None else (-1, {})
    if prior > hour:
        raise ValueError("clock moved behind recorded traffic")
    if prior < hour:
        parts = {}
    if str(part) in parts:
        raise ValueError("traffic interval already reported")
    if rows and sum(len(r or ()) for r in parts.values()) + len(rows) > MAX_ROWS:
        rows = None
    parts[str(part)] = rows
    value = canonical([hour, parts])
    if len(value) > 15000 or not quorum.compare({key: old}, {key: value}):
        raise CirraError("traffic interval not committed")


def decode(page):
    windows = {}
    for key, value in page:
        origin = key.removeprefix(PREFIX).split("/")[0]
        hour, parts = json.loads(value)
        if (
            origin not in ("0", "1")
            or type(hour) is not int
            or key != bucket(origin, hour)
            or not isinstance(parts, dict)
            or len(value) > 15000
        ):
            raise ValueError("invalid traffic bucket")
        for part, rows in parts.items():
            if part not in {str(n) for n in range(HOUR)}:
                raise ValueError("invalid traffic window")
            if rows is None:
                continue  # Explicit overflow, never an implicit zero.
            if not isinstance(rows, list) or len(rows) > MAX_ROWS:
                raise ValueError("invalid traffic observations")
            for request, route, ok, ms in rows:
                if not (
                    re.fullmatch("[a-f0-9]{32}", request)
                    and re.fullmatch("[a-f0-9]{16}", route)
                    and type(ok) is int
                    and ok in (0, 1)
                    and type(ms) is int
                    and 0 <= ms <= 999999
                ):
                    raise ValueError("invalid traffic observation")
            windows[int(origin), hour * HOUR + int(part)] = rows
    return windows


def window(windows, start, stop, *, latency=False):
    samples = {}
    missing = [0, 0]
    for slot in range(start, stop):
        for origin in range(2):
            rows = windows.get((origin, slot))
            if rows is None:
                missing[origin] += 1
                continue
            for request, route, ok, ms in rows:
                item = route, ok, ms
                if samples.setdefault(request, item) != item:
                    raise ValueError("conflicting traffic identity")
    complete = not any(missing)
    count = len(samples)
    accepted = sum(row[1] for row in samples.values())
    result = {
        "start": datetime.fromtimestamp(start * STEP, UTC).isoformat(),
        "end": datetime.fromtimestamp(stop * STEP, UTC).isoformat(),
        "missing_intervals": missing,
        "observed": count,
        "accepted": accepted,
        "percent": round(100 * accepted / count, 2) if complete and count else None,
    }
    if latency:
        result["routes"] = percentiles((r, ms) for r, _, ms in samples.values()) if complete else {}
    return result


def summarize(page, now):
    windows = decode(page)
    end = int(now - 60) // STEP  # Allow both origins to finish publishing.
    day, hour = end - end % DAY, end - end % HOUR
    prior = window(windows, hour - 2 * HOUR, hour - HOUR, latency=True)
    latest = window(windows, hour - HOUR, hour, latency=True)
    return {
        "previous_day": window(windows, day - DAY, day),
        "today": window(windows, day, end),
        "hours": [prior, latest],
        "slow_routes": sustained(prior["routes"], latest["routes"], 2000),
    }
