"""Optional, off-path ranking for new relay selections. No provider or account I/O."""
import math

HOUR = 3600
WEEK = 168 * HOUR


def number(v):
    return type(v) in (int, float) and math.isfinite(v)


def project(item, now):
    """Only the general quota, busy count and health bit may leave management."""
    host, sub = item["runtime"], item["sub"]
    plan = host.get("plan_usage") or {}
    seat = item.get("seat_quota") or {}
    guard = item["guard"]
    busy = max(host.get("active_requests", 0), (host.get("pool") or {}).get("busy", 0))
    if not (number(item["observed_at"]) and -5 <= now - item["observed_at"] <= 90
            and guard.get("ready") is True and not guard.get("latched")
            and sub.get("schedulable") is True and sub.get("status") == "active"
            and sub.get("shared_policy_matches", True) is True and not item["authorization_latched"]
            and not item["seat_quota_paused"] and not (item.get("upstream_swap") or {}).get("active")
            and host.get("ok") is True and host.get("http_ready") is True
            and not any(host.get(k) for k in ("management_paused", "revoked", "failed_checks", "auth_latched"))
            and plan.get("stale") is False and type(busy) is int and 0 <= busy <= 1000):
        return None
    limit = seat.get("remaining", 1)
    if not number(limit) or not 0.15 <= limit <= 1:
        return None
    result = {"busy": busy, "remaining": limit}
    for w in plan["windows"]:
        k = w["key"]
        if k not in ("five_hour", "seven_day"):
            continue  # Narrow model windows are enforced by the model-specific admission gate.
        used, at, end = w["used_percent"], w["observed_at_ms"], w["resets_at_ms"]
        if k in result or not number(used) or not 0 <= used <= 100 or not number(at):
            return None
        if k == "five_hour" and not used and end is None:
            continue  # An unopened short window has no deadline.
        if not number(end):
            return None
        result[k] = [used, int(at / 1000), int(end / 1000)]
    return result if "seven_day" in result else None


def pressure(row, now):
    """Return relative spend rate needed to use the remaining quota before reset."""
    if not row or "seven_day" not in row or not number(row.get("remaining")):
        return 0
    if not 0.15 <= row["remaining"] <= 1 or type(row.get("busy")) is not int or not 0 <= row["busy"] < 4:
        return 0
    best = 0
    for k, period, near in (("seven_day", WEEK, 36 * HOUR), ("five_hour", 5 * HOUR, 1.5 * HOUR)):
        if k not in row:
            continue
        triplet = row[k]
        if not isinstance(triplet, list) or len(triplet) != 3 or not all(map(number, triplet)):
            return 0
        used, at, end = triplet
        left = end - now
        # Never infer a fresh balance by advancing a timestamp past the deadline.
        if not (-5 <= now - at <= 2100 and 90 < left <= period + 120 and 0 <= used <= 85):
            return 0
        remaining = min(row["remaining"], (100 - used) / 100)
        # A weekly boost must not consume a scarce short window early. Reserve
        # at least 30%, or 80% of the time-proportional balance when higher.
        if remaining < max(0.30, 0.8 * left / period):
            return 0
        if left <= near:
            best = max(best, remaining * period / max(left, period / 100))
    return best if best >= 2 else 0


def paced(goal, owned, now, *, base=10):
    """Limit uninterrupted preference, including when there are no completed turns yet."""
    for seat, rank in goal.items():
        if rank == base:
            continue
        rec = owned[str(seat)]
        if rec.get("flat_until", 0) > now:
            return dict.fromkeys(goal, base)
        if rec["rank"] != base and not 0 <= now - rec.get("boosted_at", 0) < 70:
            return dict.fromkeys(goal, base)
    return goal


def priorities(seats, snapshot, traffic, now, *, fixed, base=10):
    """One step of preference, with feedback from *new* assignments and live load.

    Fixed-profile peers stay at baseline. Return to equal priority in degraded
    conditions. The caller is responsible for binding/ownership and release locks.
    """
    goal = dict.fromkeys(seats, base)
    stamp = snapshot.get("at")
    if not number(stamp) or not -5 <= now - stamp <= 60:
        return goal
    rows = snapshot.get("seats") or {}
    available = {s: rows[str(s)] for s in seats if traffic[s]["ready"] and rows.get(str(s))}
    if len(available) < 3 or any(t["errors"] for t in traffic.values() if t["ready"]):
        return goal
    total = sum(traffic[s]["new"] for s in available)
    scores = {s: pressure(row, now) for s, row in available.items()}
    high = max(scores.values())
    if high <= 0:
        return goal
    # Never extrapolate a large share from a tiny sample into a long burst.
    winners = {s for s in available if scores[s] >= 0.8 * high and traffic[s]["active"] < 4
               and not traffic[s]["waiting"]
               and (traffic[s]["new"] == 0 or 2 * traffic[s]["new"] < total)
               and (total >= 6 or traffic[s]["new"] < 2)}
    if not winners or len(winners) == len(available):
        return goal
    if fixed in winners:
        # An unknown or overloaded peer must not be demoted on incomplete data.
        if any(t["ready"] and s not in available for s, t in traffic.items()):
            return goal
        for s in available.keys() - winners:
            goal[s] = base + 1
    else:
        for s in winners:
            goal[s] = base - 1
    return goal
