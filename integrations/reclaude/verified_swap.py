"""Opt-in replacement recovery. Runs only under the per-relay management lock."""
import json
import math
from pathlib import Path
import re
import time


def fresh(value, now, age):
    return type(value) is int and 0 <= now - value <= age


def usable_report(plan, after, now):
    """Require a complete CLI report begun after recovery, including plans without 5h."""
    sync = plan.get("sync") or {}
    start, end = sync.get("last_attempt_at_ms"), sync.get("last_success_at_ms")
    if (plan.get("stale") is not False or sync.get("in_progress") is not False
            or sync.get("last_error") is not None or not fresh(end, now, 600_000)
            or type(start) is not int or not after < start <= end):
        return False
    keys = set()
    for row in plan.get("windows") or []:
        used, reset, key = row.get("used_percent"), row.get("resets_at_ms"), row.get("key")
        observed = row.get("observed_at_ms")
        if (not key or key in keys or row.get("source") != "cli_usage"
                or type(observed) is not int or not start <= observed <= end
                or type(used) not in (int, float) or not math.isfinite(used) or not 0 <= used < 100
                or (reset is not None and (type(reset) is not int or reset <= now))
                or (used > 0 and reset is None)):
            return False
        keys.add(key)
    return "seven_day" in keys


def pair_time(path, seat, now):
    """Use the per-seat observation time. Another seat may have refreshed the file."""
    try:
        row = json.loads(Path(path).read_bytes())["seats"][str(seat)]
        if (fresh(row["at"], now // 1000, 12)
                and all(row[k] is True for k in ("verified", "armed", "idle"))
                and row["secondary"] is False and row["a"] == row["b"] == 200
                and all(type(row[k]) is int and 0 < row[k] <= 2350 for k in ("a_ms", "b_ms"))):
            return row["at"]
    except (KeyError, ValueError, OSError, TypeError):
        pass
    return None


class Recovery:
    """A ticket belongs to one confirmed provider pause, never to an arbitrary disabled seat."""

    def __init__(self, manager):
        self.manager = manager
        self.policy = manager.root / "verified-swap.json"
        self.pending = manager.root / "swap-pending.json"
        self.previous = None
        self.retry = 0
        self.reason = None
        self.faults = ()

    def monitor(self, state):
        """Report changes only, without provider messages, device IDs or request bodies."""
        if not self.policy.is_file():
            return
        runtime = state["runtime"]
        daemon = runtime.get("daemon_observation") or {}
        usage = (runtime.get("plan_usage") or {}).get("sync") or {}
        flags = []
        if daemon.get("upgrade_required"):
            flags.append("upgrade_required")
        if not fresh(daemon.get("alive_ms"), int(time.time() * 1000), 125_000):
            flags.append("daemon_stale")
        if (runtime.get("launch_backoff") or {}).get("failures"):
            flags.append("launch_backoff")
        if usage.get("last_error"):
            flags.append("usage_sync_failed")
        if runtime.get("account_sync"):
            flags.append("account_sync")
        if tuple(flags) != self.faults:
            self.manager.record("cli_health", faults=flags, version=daemon.get("version"))
            self.faults = tuple(flags)

    def policy_for_seat(self):
        cfg = self.manager.config
        policy = json.loads(self.policy.read_bytes())
        if not all(policy[k] == cfg[k] for k in ("sub_account", "binding")):
            raise ValueError("policy_mismatch")
        return policy

    def arm(self, swap, runtime):
        if not self.policy.is_file() or not swap["active"]:
            return
        if self.pending.exists():
            try:
                old = json.loads(self.pending.read_bytes())
                if old.get("since_ms") == swap["since_ms"]:
                    return
            except (ValueError, OSError, AttributeError):
                return
        before = (runtime.get("account") or {}).get("org")
        evidence = {k: self.manager.config[k] for k in ("sub_account", "binding")}
        evidence.update(since_ms=swap["since_ms"], before=before)
        tmp = self.pending.with_suffix(".tmp")
        tmp.write_text(json.dumps(evidence))
        tmp.replace(self.pending)
        self.previous, self.retry = None, 0
        self.note("waiting_for_replacement")

    def note(self, reason):
        if reason != self.reason:
            self.manager.record("verified_swap", stage=reason)
            self.reason = reason

    def cancel(self, reason):
        if self.pending.exists():
            self.pending.replace(self.pending.with_name("swap-closed.%d.json" % time.time_ns()))
            self.previous = None
            self.note(reason)

    def native(self, state, policy, ticket, now):
        r, s, x = state["runtime"], state["sub"], state["upstream_swap"]
        a, d = r.get("account") or {}, r.get("daemon_observation") or {}
        if (not all(ticket[k] == policy[k] for k in ("sub_account", "binding"))
                or ticket["since_ms"] != x["since_ms"]
                or not re.fullmatch("[0-9a-f]{16}", ticket["before"])
                or not re.fullmatch("[0-9a-f]{16}", a.get("org") or "")
                or a["org"] == ticket["before"] or a.get("tier") != policy["tier"]
                or a.get("subscription") != policy["subscription"]
                or s.get("id") != policy["sub_account"] or s.get("schedulable") is not False
                or s.get("swap_eligible") is not True or s.get("status") != "active"
                or state.get("authorization_latched") is not False
                or state["guard"].get("ready") is not True or state["guard"].get("latched") is not False
                or r.get("failed_checks") != [] or r.get("account_sync")
                or not all(r.get(k) is True for k in ("ok", "container_running"))
                or not all(r.get(k) is False for k in ("management_paused", "auth_latched", "revoked"))
                or not all(fresh(d.get(k), now, 125_000) for k in ("alive_ms", "gateway_ms"))
                or d.get("upgrade_required") is not False or not d.get("version")
                or not r.get("daemon_pid") or not r.get("daemon_started_at_ms")
                or r.get("active_requests") != 0):
            return None
        if self.manager.config.get("official_quota") or state.get("seat_quota_paused"):
            seat, official = state.get("seat_quota") or {}, state.get("official_quota") or {}
            if (official.get("stale") is not False or seat.get("source") != "official"
                    or not 0.05 <= seat.get("remaining", 0) <= 1):
                return None
        return (a["org"], d["version"], r["daemon_pid"], r["daemon_started_at_ms"], x["since_ms"])

    def ready(self, state, policy, ticket, now):
        key = self.native(state, policy, ticket, now)
        r, x = state["runtime"], state["upstream_swap"]
        pool, launch = r.get("pool") or {}, r.get("launch_backoff") or {}
        if (not key or x["active"] or x["replaced"] is not True or x["cleared_ms"] <= x["last_seen_ms"]
                or r.get("http_ready") is not True or r.get("http_active") is not True
                or pool.get("busy") != 0 or pool.get("pending_tools_sessions") != 0
                or launch.get("failures") != 0 or launch.get("retry_in_seconds") != 0
                or launch.get("probing") is not False):
            return None
        return pair_time(policy["links"], state["sub_account"], now)

    def observe(self, state):
        if not self.pending.exists():
            return
        if state["sub"].get("schedulable") is True:
            return self.cancel("already_scheduled")
        if not self.policy.is_file() or time.monotonic() < self.retry:
            self.previous = None
            return
        m = self.manager
        now = int(time.time() * 1000)
        policy = self.policy_for_seat()
        ticket = json.loads(self.pending.read_bytes())
        r, x = state["runtime"], state["upstream_swap"]
        identity = self.native(state, policy, ticket, now)
        previous, self.previous = self.previous, None
        if not identity:
            return self.note("native_or_quota_hold")
        if r.get("http_active") is False:
            # Never use the panel start operation here. It also resumes scheduling.
            self.retry = time.monotonic() + 300
            m.runtime("verify_exit")
            if self.policy_for_seat() != policy:
                return
            if not m.sub().get("swap_eligible"):
                return self.note("eligibility_changed")
            m.runtime("start")
            self.retry = 0
            self.note("started_while_paused")
            return
        at = self.ready(state, policy, ticket, now)
        if at is None:
            return self.note("worker_or_links_hold")
        plan = r.get("plan_usage") or {}
        sync = plan.get("sync") or {}
        if not usable_report(plan, x["cleared_ms"], now):
            self.note("usage_hold")
            # Give the worker its normal first read. Never poll through an error or cooldown.
            if (sync.get("in_progress") is False and not sync.get("last_error")
                    and (sync.get("last_attempt_at_ms") or 0) <= x["cleared_ms"] < now - 60_000):
                self.retry = time.monotonic() + 300
                m.runtime("sync_usage")
                self.retry = 0
            return
        self.previous = identity, at
        if not previous or previous[0] != identity or not 15 <= at - previous[1] <= 100:
            return self.note("confirming_links")
        self.previous = None
        self.retry = time.monotonic() + 300
        m.require_schedule_ready(state)
        m.runtime("verify_exit")
        # Re-read everything under the same lock after the potentially slow public exit check.
        latest = m._refresh()
        state.update(latest)
        now = int(time.time() * 1000)
        if (self.policy_for_seat() != policy or json.loads(self.pending.read_bytes()) != ticket
                or self.native(latest, policy, ticket, now) != identity
                or (self.ready(latest, policy, ticket, now) or 0) < at
                or not usable_report(latest["runtime"].get("plan_usage") or {}, x["cleared_ms"], now)):
            return self.note("final_check_failed")
        m.require_schedule_ready(latest)
        sub = m.sub("resume_verified")
        if sub.get("schedulable") is not True:
            return self.note("resume_unconfirmed")
        state["sub"] = sub
        if m.seat_pause.exists():
            m._end_seat_pause("seat_quota_resumed", reason="verified_swap")
            state["seat_quota_paused"] = False
        self.cancel("resumed")
