"""Publish one verified seat quota. No access to web credentials or schedule operations."""
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time

from management import command


def scope(config):
    root = Path(config["state_dir"])
    source = config["official_quota"]
    policy = json.loads((root / "verified-swap.json").read_bytes())
    if (source.get("follow_verified_swap") is not True
            or any(policy[k] != config[k] for k in ("binding", "sub_account"))
            or (root / "authorization-latch.json").exists()):
        raise ValueError("inactive_policy")
    runtime = command(config["runtime_command"], "status")
    account = runtime.get("account") or {}
    org = account.get("org")
    if (not re.fullmatch("[a-f0-9]{16}", org or "")
            or any(account.get(k) != policy[k] for k in ("tier", "subscription"))
            or any(runtime.get(k) is not False for k in ("revoked", "auth_latched", "management_paused"))
            or runtime.get("container_running") is not True or runtime.get("failed_checks") != []):
        raise ValueError("native_identity_unavailable")
    ticket = root / "swap-pending.json"
    if ticket.exists():
        before = json.loads(ticket.read_bytes())
        if (before["before"] == org or any(before[k] != policy[k] for k in ("binding", "sub_account"))):
            raise ValueError("waiting_for_replacement")
    return org


def publish(config, data):
    source = config["official_quota"]
    keys = {"org_id", "binding", "account_id", "current_account_id", "native_org",
            "observed_at_ms", "resets_at_ms", "used_usd", "quota_usd"}
    if (not isinstance(data, dict) or set(data) != keys
            or any(type(data[k]) is not int or data[k] <= 0 for k in
                   ("org_id", "binding", "account_id", "current_account_id", "observed_at_ms"))
            or (data["org_id"], data["binding"]) != (source["org_id"], config["binding"])
            or data["account_id"] != data["current_account_id"]
            or any(type(data[k]) not in (int, float) or not math.isfinite(data[k]) or data[k] < 0
                   for k in ("used_usd", "quota_usd")) or not data["quota_usd"]):
        raise ValueError("invalid_observation")
    if scope(config) != data["native_org"]:
        raise ValueError("identity_changed")
    now = int(time.time() * 1000)
    reset = data["resets_at_ms"]
    if (not 0 <= now - data["observed_at_ms"] < 120000
            or reset is not None and (type(reset) is not int or not now < reset < 8640000000000000)):
        raise ValueError("stale_observation")
    dst = Path(source["path"])
    if dst.exists() and json.loads(dst.read_bytes())["observed_at_ms"] >= data["observed_at_ms"]:
        raise ValueError("out_of_order")
    with tempfile.NamedTemporaryFile(dir=dst.parent, mode="w", delete=False) as out:
        json.dump(data, out, allow_nan=False)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, dst)


if __name__ == "__main__":
    conf = json.loads(Path(sys.argv[1]).read_bytes())
    if sys.argv[2] == "scope":
        print(scope(conf))
    elif sys.argv[2] == "publish":
        publish(conf, json.loads(sys.stdin.read(2048)))
    else:
        raise SystemExit(2)
