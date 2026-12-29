"""Set aside the registry of conversations whose channel directories are gone.

A registry that names a channel without a directory makes the relay refuse the
conversation for good (`400 native_session_incomplete_no_replay`), although the
request would run on any seat that had never seen it. Set aside, it is served
as a new conversation: its history is imported from the request.

    python3 native_lost_conversations.py --root <state>                  counts only
    python3 native_lost_conversations.py --root <state> --apply
    python3 native_lost_conversations.py --root <state> --restore <name>

The grants went with the directories, so an exact repeat of the last request is
no longer known and would run again. Only a conversation without a dispatch for
a day is moved. In 65,700 audited requests of all seats (2026-11-03 to 12-28)
the same request came again after 7.9 hours at the latest, and within one hour
but for two of about 940 times. An answer is kept for 30 minutes to serve a
repeat, and a request runs for 10 at most.

The worker must be stopped: the lock it holds on its state is taken here, so no
request can be running. The registries move to a folder of their own under
<state> and nothing is deleted. Output is counts, never a conversation's name.
"""
import argparse
from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import re
import time

from native_bridge_session import ContractError
from native_retention import REGISTRY, Retention, lost_channels


QUIET_SECONDS = 24 * 3600
ASIDE = "lost-conversations"
SUFFIXES = (".json", ".no-branch")


def last_dispatches(root):
    """When each conversation last had a request sent, and since when the audit files tell."""
    sent, since = {}, float("inf")
    for path in root.glob("audit.jsonl*"):
        with path.open(errors="replace") as lines:
            for line in lines:
                try:
                    row = json.loads(line)
                    at, ended = row["at"], row["at"] + (row.get("duration_ms") or 0) / 1000
                except (ValueError, KeyError, TypeError):
                    continue
                since = min(since, at)
                if row.get("attempts") and row.get("session_pool_key"):
                    key = row["session_pool_key"]
                    sent[key] = max(ended, sent.get(key, 0))
    return sent, since


def survey(root, now):
    """What there is, as counts, and the conversations that may be moved."""
    sessions = root / "sessions"
    lost = lost_channels(sessions)
    whole = [logical for logical, (gone, named) in lost.items() if gone == named]
    sent, since = last_dispatches(root)
    used = {}
    for logical in whole:
        written = [p.stat().st_mtime for s in SUFFIXES
                   if (p := sessions / REGISTRY / (logical + s)).exists()]
        used[logical] = max(sent.get(logical, 0), *written)
    limit = now - QUIET_SECONDS
    # An audit that does not reach back a day cannot say that nothing was sent.
    movable = sorted(k for k in whole if since <= limit and used[k] <= limit)
    return {"conversations": len(Retention.conversations(sessions)), "lost": len(whole),
            "partly_lost": len(lost) - len(whole), "movable": len(movable),
            "last_dispatch_by_day": dict(sorted(Counter(
                time.strftime("%Y-%m-%d", time.gmtime(at)) for at in used.values()).items()))}, movable


def worker_lock(root):
    """The lock a running worker holds on its sessions for as long as it lives."""
    lease = (root / "sessions" / REGISTRY / "pool.lock").open("a")
    try:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lease.close()
        raise ContractError("native_pool_already_running") from None
    return lease


def set_aside(root, now):
    with worker_lock(root):
        report, movable = survey(root, now)
        name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
        if movable:
            (root / ASIDE).mkdir(mode=0o700, exist_ok=True)
            (root / ASIDE / name).mkdir(mode=0o700)
        for logical in movable:
            for suffix in SUFFIXES:
                path = root / "sessions" / REGISTRY / (logical + suffix)
                if path.exists():
                    os.rename(path, root / ASIDE / name / path.name)
        return {**report, "moved": len(movable), "set_aside_in": name if movable else None}


def restore(root, name):
    """Put back what one run moved, but for conversations that have started anew."""
    if not re.fullmatch(r"\d{8}T\d{6}Z", name):
        raise ValueError("invalid_folder_name")
    with worker_lock(root):
        registry, aside = root / "sessions" / REGISTRY, root / ASIDE / name
        done = Counter()
        for path in sorted(aside.glob("*.json")):
            if any((registry / (path.stem + suffix)).exists() for suffix in SUFFIXES):
                done["in_use"] += 1
                continue
            for suffix in reversed(SUFFIXES):
                if path.with_suffix(suffix).exists():
                    os.rename(path.with_suffix(suffix), registry / (path.stem + suffix))
            done["restored"] += 1
        if not any(aside.iterdir()):
            aside.rmdir()
            if not any(aside.parent.iterdir()):
                aside.parent.rmdir()
        return {"restored": done["restored"], "in_use": done["in_use"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--root", type=Path, required=True, help="the worker's --root")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true")
    action.add_argument("--restore", metavar="NAME")
    args = parser.parse_args(argv)
    report = (restore(args.root, args.restore) if args.restore
              else set_aside(args.root, time.time()) if args.apply
              else survey(args.root, time.time())[0])
    print(json.dumps(report))


if __name__ == "__main__":
    main()
