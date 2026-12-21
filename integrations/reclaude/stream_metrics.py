"""Observe native stream delays off the request path. Emit counts and timings only."""
from collections import Counter
import json
import math
from pathlib import Path
import sys
import time

MAX_BYTES = 4 * 1024 * 1024
MAX_LINE = 65536


def positive(n):
    return type(n) in (int, float) and 0 < n <= 86_400_000


def distribution(values):
    valid = sorted(x for x in values if positive(x))
    return {
        "n": len(valid),
        "p50": valid[math.ceil(len(valid) / 2) - 1] if valid else None,
        "p95": valid[math.ceil(len(valid) * .95) - 1] if valid else None,
    }


def sample(path, now):
    counts = Counter()
    events, deltas, texts, leases, slow_thinking, other_thinking = [], [], [], [], [], []
    with path.open("rb") as f:
        size = f.seek(0, 2)
        start = max(size - MAX_BYTES, 0)
        f.seek(start)
        buf = f.read(MAX_BYTES)
    # A concurrent partial append is left to the next observation.
    lines = buf.split(b"\n")[int(start > 0):-1]
    for line in lines:
        if len(line) > MAX_LINE:
            counts["invalid"] += 1
            continue
        try:
            r = json.loads(line)
            if not isinstance(r, dict) or type(r.get("at")) not in (int, float):
                raise ValueError()
        except (ValueError, RecursionError):
            counts["invalid"] += 1
            continue
        if not 0 <= now - r["at"] < 3600 or r.get("operation") != "messages":
            continue
        if r.get("status") == 426:
            counts["upgrade_required"] += 1
        if r.get("stream") is not True:
            continue
        if r.get("status") != 200 or r.get("complete") is not True:
            counts["incomplete"] += 1
            continue
        counts["completed"] += 1
        events.append(r.get("first_event_ms"))
        texts.append(r.get("first_content_ms"))
        leases.append(r.get("pool_lease_ms"))
        delta = r.get("first_delta_ms")
        if not positive(delta):
            continue
        deltas.append(delta)
        field = r.get("first_delta_field")
        counts[field if field in ("text", "thinking", "partial_json") else "other"] += 1
        slow = delta > 20_000
        counts["over_20s"] += int(slow)
        usage = r.get("usage")
        detail = usage.get("output_tokens_details") if isinstance(usage, dict) else None
        if isinstance(detail, dict):
            (slow_thinking if slow else other_thinking).append(detail.get("thinking_tokens"))
    return dict(truncated=bool(start), completed=counts["completed"], invalid=counts["invalid"],
                incomplete=counts["incomplete"], upgrade_required=counts["upgrade_required"],
                first_event_ms=distribution(events), first_nonblank_ms=distribution(deltas),
                first_text_ms=distribution(texts), pool_lease_ms=distribution(leases),
                first_fields={k: counts[k] for k in ("text", "thinking", "partial_json", "other")},
                over_20s=counts["over_20s"], slow_positive_thinking_tokens=distribution(slow_thinking),
                other_positive_thinking_tokens=distribution(other_thinking))


def main(config):
    now = time.time()
    for seat, path in config.items():
        if not seat.isdecimal():
            raise ValueError("invalid_seat")
        try:
            audit = Path(path)
            if now - audit.stat().st_mtime >= 3600:
                stats = {"idle": True}
            else:
                stats = sample(audit, now)
        except OSError:
            stats = {"unavailable": True}
        print(json.dumps({"seat": int(seat), **stats}, allow_nan=False))


if __name__ == "__main__":
    main(json.loads(Path(sys.argv[1]).read_bytes()))
