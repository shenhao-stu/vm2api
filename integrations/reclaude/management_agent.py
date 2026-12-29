"""Fixed-target NAS agent. Stops only the HTTP worker; native OAuth stays alive."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request

from management import guard_status, read_tail
from native_health import NativeHealth, unanswered_sync
from official_windows import normalize_windows


def run(args, timeout=15):
    return subprocess.check_output(args, text=True, timeout=timeout).strip()


# What systemd says of a unit that runs, and of one that has stopped. One that is starting or
# stopping, and an answer systemd did not give, are neither: the caller is told None.
UNIT_STATES = {"active": True, "reloading": True, "inactive": False, "failed": False}


def unit_active(unit):
    # The exit code is no answer: it is not 0 either when systemd cannot be asked.
    try:
        answer = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return UNIT_STATES.get(answer.stdout.strip())


def health(config):
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(config["health_url"], timeout=5) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        return json.load(exc)
    except (OSError, ValueError):
        return {"ok": False}


def account_windows(config):
    source = config.get("account_windows")
    if not source:
        return None
    try:
        with Path(source["path"]).open() as stream:
            data = json.loads(stream.read(2048))
        return normalize_windows(config, data, time.time() * 1000)
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return None


# What the worker reports about itself and is passed on as it is: bounded figures only.
WORKER_REPORTS = ("plan_usage", "performance", "pool", "launch_backoff", "provider_refusal")


def exit_addresses(config):
    """The exit as two independent services see it, from inside the relay's container."""
    found = []
    for url in ("https://ifconfig.me/ip", "https://www.reclaude.ai/cdn-cgi/trace"):
        value = run(["docker", "exec", config["container"], "curl", "--noproxy", "*", "-fsS",
                     "--max-time", "18", url], 20)
        if url.endswith("/trace"):
            value = next((line[3:] for line in value.splitlines() if line.startswith("ip=")), "")
        found.append(str(ipaddress.ip_address(value.strip())))
    return found


def sync_usage(config):
    """Ask the worker for a /usage reading now and wait until it has tried."""
    before = health(config).get("plan_usage")
    if not isinstance(before, dict):
        raise ValueError("usage_sync_unsupported")
    previous = before.get("sync", {}).get("last_attempt_at_ms")
    (Path(config["state_dir"]) / "usage-sync.request").touch(mode=0o600)
    until = time.monotonic() + 70
    while time.monotonic() < until:
        time.sleep(1)
        sync = (health(config).get("plan_usage") or {}).get("sync") or {}
        if sync.get("last_attempt_at_ms") != previous and sync.get("in_progress") is False:
            return
    raise ValueError("usage_sync_pending")


def account(config):
    """Plan and a digest of the organization behind the seat; never an address or a token."""
    profile = Path(config["home"]) / ".rec/claude/accounts" / str(config["binding"]) / "config"
    try:
        organization = json.loads((profile / ".claude.json").read_bytes())["oauthAccount"]["organizationUuid"]
        oauth = json.loads((profile / ".credentials.json").read_bytes())["claudeAiOauth"]
        text = lambda value: value if isinstance(value, str) and 0 < len(value) <= 64 else None
        return {"org": hashlib.sha256(organization.lower().encode()).hexdigest()[:16],
                "subscription": text(oauth.get("subscriptionType")), "tier": text(oauth.get("rateLimitTier"))}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def account_sync_status(state, failed, worker):
    """Describe a missed reply without relaxing a management or scheduling check.

    This agent runs once per read. Only the long-lived worker knows whether
    consecutive unanswered syncs still fall within its grace period.
    """
    if "native_identity_error" not in failed or set(failed) - {"native_unavailable", "native_identity_error"}:
        return None
    daemon = state.get("daemon") or {}
    error = ((state.get("identities") or {}).get("claude") or {}).get("last_error")
    if not daemon.get("running") or not unanswered_sync(error):
        return None
    started, at = daemon.get("started_at_ms"), error.get("at_ms")
    if type(started) is not int or type(at) is not int or at < started:
        return None
    if worker.get("ok") is True and worker.get("failed") == []:
        return "retrying"
    if worker.get("ok") is False and worker.get("failed") == failed:
        return "unanswered"
    return None


def daemon_observation(state):
    """Only bounded diagnostics, never the provider response or the user's identity."""
    daemon = state.get("daemon") or {}
    identity = (state.get("identities") or {}).get("claude") or {}
    gateway = identity.get("gateway") or {}
    version = daemon.get("version")
    detail = str(identity.get("last_error") or "")[:4096]
    return {"version": version if isinstance(version, str) and len(version) < 32 else None,
            "alive_ms": daemon.get("last_alive_at_ms"), "gateway_ms": gateway.get("last_check_at_ms"),
            "upgrade_required": "client_upgrade_required" in detail or "unexpected status 426" in detail}


def status(config):
    native = NativeHealth(config["home"], config["binding"], account_state=config["state_dir"])
    inspection = json.loads(run(["docker", "inspect", config["container"]]))[0]
    active = unit_active(config["unit"])
    state = native.state()
    h = {"ok": False, "active_requests": 0} if active is False else health(config)
    failed = native.failed_health_checks()
    reports = {key: h[key] for key in WORKER_REPORTS if isinstance(h.get(key), dict)}
    for key in ("execution_slots", "lost_conversations"):
        if type(h.get(key)) is int:
            reports[key] = h[key]
    sync = account_sync_status(state, failed, h) if active else None
    if sync and state == native.state():
        reports["account_sync"] = sync
    return {**reports, "account": account(config),
            "ok": True, "exit_guard": guard_status(config) if config.get("guard_file") else None,
            "official_windows": account_windows(config), "container_running": inspection["State"]["Running"],
            "container_started_at": inspection["State"]["StartedAt"],
            "memory_limit_bytes": inspection["HostConfig"]["Memory"],
            "daemon_observation": daemon_observation(state),
            "daemon_pid": state.get("daemon", {}).get("pid"),
            "daemon_started_at_ms": state.get("daemon", {}).get("started_at_ms"),
            "failed_checks": failed, "revoked": native.authorization_revoked(),
            "auth_latched": any(Path(p).exists() for p in config["auth_latches"]),
            "http_active": active, "http_ready": h.get("ok") is True,
            "management_paused": (Path(config["state_dir"]) / "management-paused").exists(),
            "active_requests": h.get("active_requests")}


def execute(config, action):
    if action == "status":
        return status(config)
    if action == "logs":
        fields = {"at", "model", "status", "complete", "attempts", "error", "native_error",
                  "duration_ms", "usage", "message_id", "authentication_latched"}
        return {"ok": True, "items": [{k: v for k, v in row.items() if k in fields}
                                      for row in read_tail(Path(config["state_dir"]) / "audit.jsonl")]}
    if action == "verify_exit":
        ips = exit_addresses(config)
        if config.get("guard_mode") == "direct":
            # No pinned address on a home line: both services must agree on one exit.
            if len(set(ips)) != 1:
                raise ValueError("exit_mismatch")
        elif ips != [config["expected_ip"], config["expected_ip"]]:
            raise ValueError("exit_mismatch")
        return {"ok": True, "ips": ips}
    if action == "sync_usage":
        sync_usage(config)
        return status(config)
    if action not in ("start", "stop"):
        raise ValueError("unknown_action")
    before = status(config)
    pause = Path(config["state_dir"]) / "management-paused"
    if action == "stop":
        was_paused = pause.exists()
        pause.touch(mode=0o600)
        until = time.monotonic() + 55
        # A worker that answers is drained, whether or not systemd could say that it runs.
        while before["http_active"] or before["http_active"] is None and "pool" in before:
            h = health(config)
            pending = h.get("pool", {}).get("pending_tools_sessions")
            if type(pending) is not int or pending != 0:
                if not was_paused:
                    pause.unlink(missing_ok=True)
                raise ValueError("pending_tool_sessions_unknown" if type(pending) is not int
                                 else "pending_tool_sessions")
            if h.get("active_requests") == 0:
                break
            if time.monotonic() > until:
                raise ValueError("drain_pending")
            time.sleep(.5)
        run(["sudo", "-n", "systemctl", "stop", config["unit"]], 20)
    else:
        if (before["failed_checks"] or before["auth_latched"] or before["revoked"]
                or not before["container_running"]):
            raise ValueError("native_not_ready")
        pause.unlink(missing_ok=True)
        try:
            run(["sudo", "-n", "systemctl", "start", config["unit"]], 20)
            until = time.monotonic() + 15
            while not health(config).get("ok"):
                if time.monotonic() > until:
                    raise ValueError("http_not_ready")
                time.sleep(.2)
        except Exception:
            pause.touch(mode=0o600)
            raise
    after = status(config)
    if any(before[k] != after[k] for k in ("container_started_at", "daemon_pid", "daemon_started_at_ms")):
        raise ValueError("native_lifecycle_changed")
    return after


if __name__ == "__main__":
    os.umask(0o077)
    try:
        with open(sys.argv[1]) as file:
            config = json.load(file)
        request = json.loads(sys.stdin.read(256))
        if set(request) != {"action"}:
            raise ValueError("invalid_request")
        print(json.dumps(execute(config, request["action"])))
    except Exception:
        print(json.dumps({"ok": False, "error": "native_management_failed"}))
        sys.exit(1)
