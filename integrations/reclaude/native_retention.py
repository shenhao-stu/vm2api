"""Remove what a relay keeps of conversations nobody continued for the retention period.

A relay keeps, for every conversation it served: one directory per channel
(checkpoint, grants and receipts, the CLI's output), the registry of the
conversation's channels, and the CLI's own transcripts under the account
profile. Nothing removed them: one seat held 173 channel directories and 60 MB
of transcripts after six weeks (2026-12-14).

A conversation is removed whole, and only when every one of its channels has
been quiet for the whole period and none has a CLI. Its channel directories are
moved aside under the pool's lock, so no request can be given one of them, and
the registry goes last. A caller who returns later is served as a conversation
this relay has not seen: its history is imported from the request. An exact
repeat of a request older than the period is then no longer known as a repeat.

Searches are single requests in directories of their own and are removed alone.
"""

from __future__ import annotations
import json
import os
from pathlib import Path
import re
import shutil
import time


CHANNEL = re.compile(r"[0-9a-f]{64}")
SEARCH = re.compile(r"[0-9a-f]{32}")
REGISTRY = ".configuration-channels"
TRASH = ".retired"
STAGING = ".prepare-channel-"
# Where a turn leaves its newest files.
WRITTEN = ("caller-grants", "dispatch", "history-controls", "history-adoptions")


def newest(directory):
    """When anything of this directory was last written."""
    latest = directory.lstat().st_mtime
    for entry in os.scandir(directory):
        latest = max(latest, entry.stat(follow_symlinks=False).st_mtime)
        if entry.name in WRITTEN and entry.is_dir(follow_symlinks=False):
            for inner in os.scandir(entry.path):
                latest = max(latest, inner.stat(follow_symlinks=False).st_mtime)
    return latest


def project_directory(profile, directory):
    """Where the CLI keeps the transcripts of sessions started in `directory`."""
    key = re.sub(r"[^a-zA-Z0-9]", "-", str(directory))
    return Path(profile) / "projects" / key


def remove_tree(path):
    """Remove a directory this relay made. A link is never followed, nor removed."""
    if path.is_symlink() or not path.is_dir():
        return False
    shutil.rmtree(path)
    return True


def lost_channels(root):
    """Conversations whose registry names a channel without a directory: (gone, named) for each.

    The relay cannot tell what became of such a channel and refuses the whole
    conversation, on every request. 34050 has 35 since its channel directories
    disappeared on 2026-12-16 and the hidden registry did not.
    """
    root = Path(root)
    counts = {logical: (sum(not (root / key).is_dir() for key in keys), len(keys))
              for logical, keys in Retention.conversations(root).items()}
    return {logical: count for logical, count in counts.items() if count[0]}


class Retention:
    def __init__(self, pool, searches_root, profile, seconds, searching=lambda: (),
                 interval=3600, first_after=600, batch=20, clock=time.time):
        if seconds < 3600:
            raise ValueError("retention shorter than an hour")
        self.pool, self.seconds = pool, seconds
        self.root = Path(pool.root).resolve()
        self.searches_root = Path(searches_root).resolve() if searches_root else None
        self.profile = Path(profile).resolve() if profile else None
        self.searching = searching
        self.interval, self.batch, self.clock = interval, batch, clock
        self.due = clock() + first_after

    @staticmethod
    def conversations(root):
        """Channel directories by conversation, from the registry and each directory's own marker."""
        units, unreadable = {}, set()
        registry = root / REGISTRY
        for path in registry.glob("*.json") if registry.is_dir() else ():
            logical = path.stem
            if not CHANNEL.fullmatch(logical):
                continue
            try:
                if path.is_symlink():
                    raise ValueError
                document = json.loads(path.read_text())
                keys = set(document["channels"])
                if document.get("logical") != logical or not all(CHANNEL.fullmatch(k) for k in keys):
                    raise ValueError
            except (OSError, ValueError, KeyError, TypeError):
                unreadable.add(logical)
                continue
            units.setdefault(logical, set()).update(keys)
        for entry in os.scandir(root):
            if not CHANNEL.fullmatch(entry.name) or not entry.is_dir(follow_symlinks=False):
                continue
            logical = entry.name
            marker = Path(entry.path) / ".configuration-channel.json"
            if marker.exists():
                try:
                    if marker.is_symlink():
                        raise ValueError
                    logical = json.loads(marker.read_text())["logical"]
                    if not isinstance(logical, str) or not CHANNEL.fullmatch(logical):
                        raise ValueError
                except (OSError, ValueError, KeyError, TypeError):
                    # What cannot be read is kept, and so is the conversation it may belong to.
                    unreadable.add(entry.name)
                    continue
            units.setdefault(logical, set()).add(entry.name)
        return {logical: keys for logical, keys in units.items()
                if logical not in unreadable and not keys & unreadable}

    def quiet(self, logical, keys, now):
        """Every part of the conversation was last written before the period began."""
        limit = now - self.seconds
        try:
            for key in keys:
                directory = self.root / key
                if directory.is_symlink():
                    return False
                if directory.is_dir() and newest(directory) > limit:
                    return False
            for suffix in (".json", ".no-branch"):
                path = self.root / REGISTRY / (logical + suffix)
                if path.is_symlink() or (path.exists() and path.lstat().st_mtime > limit):
                    return False
            return True
        except OSError:
            return False

    def retire(self, logical, keys, now):
        """Move one conversation's directories aside. Returns those moved."""
        trash = self.root / TRASH
        trash.mkdir(mode=0o700, exist_ok=True)
        moved = []
        with self.pool.lock:
            # Decided again where no lease can start: a caller may just have returned.
            if any(key in self.pool.entries for key in keys | {logical}) or not self.quiet(logical, keys, now):
                return moved
            for key in sorted(keys):
                directory = self.root / key
                if directory.is_dir():
                    os.rename(directory, trash / key)
                    moved.append(key)
            # The registry last: without its directories it names nothing.
            for suffix in (".json", ".no-branch"):
                (self.root / REGISTRY / (logical + suffix)).unlink(missing_ok=True)
        return moved

    def empty_trash(self):
        """Delete what was moved aside, now or before a restart, with its transcripts."""
        trash = self.root / TRASH
        removed = 0
        for entry in list(os.scandir(trash)) if trash.is_dir() else ():
            if CHANNEL.fullmatch(entry.name) and remove_tree(Path(entry.path)):
                removed += 1
                if self.profile is not None:
                    remove_tree(project_directory(self.profile, self.root / entry.name))
        return removed

    def searches(self, now, budget):
        removed = 0
        root = self.searches_root
        if root is None or not root.is_dir():
            return removed
        running = {Path(d).name for d in self.searching()}
        for entry in os.scandir(root):
            if removed >= budget:
                break
            path = Path(entry.path)
            try:
                if (not SEARCH.fullmatch(entry.name) or entry.name in running
                        or not entry.is_dir(follow_symlinks=False)
                        or newest(path) > now - self.seconds):
                    continue
                if remove_tree(path):
                    removed += 1
                    if self.profile is not None:
                        remove_tree(project_directory(self.profile, path))
            except OSError:
                continue
        return removed

    def orphans(self, now, budget):
        """Transcripts whose channel or search directory is no longer there."""
        projects = None if self.profile is None else self.profile / "projects"
        if projects is None or not projects.is_dir():
            return 0
        owners = [(project_directory("", self.root).name + "-", CHANNEL, self.root)]
        if self.searches_root is not None:
            owners.append((project_directory("", self.searches_root).name + "-", SEARCH, self.searches_root))
        removed = 0
        for entry in os.scandir(projects):
            if removed >= budget:
                break
            for prefix, pattern, root in owners:
                name = entry.name[len(prefix):]
                if (not entry.name.startswith(prefix) or not pattern.fullmatch(name)
                        or (root / name).exists() or (self.root / TRASH / name).exists()):
                    continue
                path = Path(entry.path)
                try:
                    if (entry.is_dir(follow_symlinks=False) and newest(path) <= now - self.seconds
                            and remove_tree(path)):
                        removed += 1
                except OSError:
                    pass
        return removed

    def staging(self, now):
        """Directories a channel was being prepared in when the relay stopped."""
        removed = 0
        for entry in os.scandir(self.root):
            path = Path(entry.path)
            try:
                if (entry.name.startswith(STAGING) and entry.is_dir(follow_symlinks=False)
                        and newest(path) <= now - self.seconds and remove_tree(path)):
                    removed += 1
            except OSError:
                continue
        return removed

    def sweep(self, now=None):
        """One bounded pass. Returns what was removed and whether more is waiting."""
        now = self.clock() if now is None else now
        result = {"conversations": 0, "channels": 0, "searches": 0, "staging": 0,
                  "transcripts": 0, "more": False}
        result["channels"] += self.empty_trash()
        candidates = sorted((logical, keys) for logical, keys in self.conversations(self.root).items()
                            if self.quiet(logical, keys, now))
        for logical, keys in candidates[:self.batch]:
            moved = self.retire(logical, keys, now)
            if moved or not any((self.root / key).exists() for key in keys):
                result["conversations"] += 1
            result["channels"] += self.empty_trash()
        result["more"] = len(candidates) > self.batch
        result["searches"] = self.searches(now, self.batch)
        result["more"] = result["more"] or result["searches"] >= self.batch
        result["staging"] = self.staging(now)
        result["transcripts"] = self.orphans(now, self.batch)
        result["more"] = result["more"] or result["transcripts"] >= self.batch
        return result

    def maintain(self):
        """Called often; sweeps when a pass is due. None when it was not."""
        now = self.clock()
        if now < self.due:
            return None
        try:
            result = self.sweep(now)
        except OSError as error:
            self.due = now + self.interval
            return {"error": "retention_" + type(error).__name__}
        # A backlog is worked off a batch at a time, without holding up the caller for long.
        self.due = now + (0 if result["more"] else self.interval)
        return result
