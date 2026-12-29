"""Native account and control-plane readiness; never reauthorize automatically."""

from datetime import datetime, timezone
import hashlib
import json
import os
import math
from pathlib import Path
import re
import threading
import time


# The provider took the account behind this seat out of service and replaces it
# itself ("当前绑定账号暂不可用，系统将自动处理"). The device and login stay valid.
ACCOUNT_REFUSALS = {"account_needs_review": "native_account_needs_review",
                    "account_banned": "native_account_unavailable"}


def current_account_refusal(error, daemon_started_at):
    """The failed check for an account the provider refused at its last sync, or None."""
    if not isinstance(error, dict) or error.get("kind") != "account_sync_failed":
        return None
    observed_at = error.get("at_ms")
    if type(observed_at) is not int or type(daemon_started_at) is not int or observed_at < daemon_started_at:
        return None
    detail = error.get("detail")
    prefix = "sync current account: unexpected status 403: "
    if not isinstance(detail, str) or not detail.startswith(prefix):
        return None
    try:
        response = json.loads(detail[len(prefix):])
    except ValueError:
        return None
    failure = response.get("error") if isinstance(response, dict) else None
    code = failure.get("code") if isinstance(failure, dict) else None
    return ACCOUNT_REFUSALS.get(code) if isinstance(code, str) else None


# A sync the provider never answered: Go reports the request it could not finish as
# `Get "<url>": <cause>`. An answer of any status is reported as "unexpected status".
UNANSWERED_SYNC = re.compile(r'(?:Get|Post) "https://[^"\s]+": \S')
# The daemon syncs about once a minute and calls its gateway unhealthy after one
# sync that got no answer. On 2026-12-16 five seats left service 87 times in under
# three hours that way; 78 of the 80 unanswered ones answered again within 180 s,
# and each time the conversations of the seat were moved to another account.
UNANSWERED_SYNC_GRACE_SECONDS = 180


# The daemon writes its own `last_alive_at_ms` and the gateway's `last_check_at_ms` together,
# once a minute. v2.1.3 on eight seats: every 59.9 to 60.1 s, refused syncs included, and the
# file was never seen half written (2026-12-29). v1.10.1 logged 73,000 syncs, none more than
# 90 s after the last but for one restart of the machine. Four missed in a row are a daemon
# that died or hangs. All else in the file, `running` and `healthy` included, is then only
# what it wrote last.
HEARTBEAT_LIMIT_SECONDS = 240
DAEMON_STALE = "native_daemon_stale"


def daemon_process(proc, pid):
    """Whether `pid` is a live ReClaude daemon in the container whose /proc this is.

    PID 1 of a seat's container is `sleep`, which reaps nothing, so a daemon that died
    keeps its PID as a zombie (eleven of them on 2026-12-29). A zombie's command line is
    empty; a PID given to another process shows that one's.
    """
    if type(pid) is not int:
        return False
    try:
        argv = (Path(proc) / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return (argv[0].rpartition(b"/")[2].startswith(b"reclaude")
            and (argv[1:2] == [b"_daemon"] or argv[1:3] == [b"service", b"run"]))


def unanswered_sync(error):
    """Whether the last account sync ended without any answer from the provider.

    Such a sync says nothing about the account: not that it is refused, replaced
    or revoked, and not that it is in order.
    """
    if not isinstance(error, dict) or error.get("kind") != "account_sync_failed":
        return False
    detail = error.get("detail")
    return (isinstance(detail, str) and "unexpected status" not in detail
            and UNANSWERED_SYNC.search(detail) is not None)


def current_account_needs_review(error, daemon_started_at):
    return current_account_refusal(error, daemon_started_at) == "native_account_needs_review"


class NativeHealth:
    def __init__(self, home, binding, unanswered_grace_seconds=0, clock=time.monotonic, *,
                 account_state=None, proc=None):
        """`unanswered_grace_seconds` is how long syncs may go unanswered before the seat is
        unready. It needs a process that keeps reading: one reading alone allows none.
        `proc` is /proc for a reader inside the seat's container. Outside it the daemon's PID
        names another process, or none, and only the heartbeat tells."""
        self.home, self.binding, self.proc = Path(home), str(binding), proc
        self.unanswered_grace_seconds, self.clock = unanswered_grace_seconds, clock
        self.unanswered_since = None
        self.beat = self.beat_at = self.read_at = None
        self.lock = threading.Lock()
        self.retired = (Path(account_state) / "retired-accounts" if account_state is not None else None)

    def _retirement_marker(self, issuer=None):
        # Check the grant's org + account together. Key the exclusion on the
        # account alone so moving the old login to another org cannot clear it.
        profile = self.home / ".rec/claude/accounts" / self.binding / "config/.claude.json"
        account = json.loads(profile.read_bytes())["oauthAccount"]
        org, user = account["organizationUuid"], account["accountUuid"]
        if any(not isinstance(x, str) or not x or x != x.strip() for x in (org, user)):
            raise ValueError("invalid_account_identity")
        user = user.lower()
        if issuer is not None:
            org_key = hashlib.sha256(org.lower().encode()).hexdigest()[:16]
            pair = json.dumps([org_key, user], separators=(",", ":")).encode()
            if issuer != (org_key, hashlib.sha256(pair).hexdigest()):
                raise ValueError("grant_issuer_changed")
        return self.retired / hashlib.sha256(user.encode()).hexdigest()

    def retire_issuer(self, issuer):
        """Record only a confirmed upstream revocation. Existence is the marker."""
        if self.retired is None or not issuer:
            raise ValueError("missing_grant_issuer")
        marker = self._retirement_marker(issuer)
        self.retired.mkdir(mode=0o700, exist_ok=True)
        if self.retired.is_symlink():
            raise ValueError("invalid_retirement_directory")
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        for folder in (self.retired, self.retired.parent):
            fd = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def retired_account(self):
        if self.retired is None:
            return False
        try:
            self.retired.lstat()
        except FileNotFoundError:
            return False
        if self.retired.is_symlink() or not self.retired.is_dir():
            raise ValueError("invalid_retirement_directory")
        marker = self._retirement_marker()
        try:
            marker.lstat()
        except FileNotFoundError:
            return False
        return True

    def awaiting_answer(self, error):
        """Whether the syncs since the last answered one are all unanswered and still recent."""
        with self.lock:
            if not unanswered_sync(error):
                self.unanswered_since = None
                return False
            now = self.clock()
            if self.unanswered_since is None:
                self.unanswered_since = now
            return now - self.unanswered_since < self.unanswered_grace_seconds

    def heartbeat_age(self, state):
        """Seconds since the daemon's last heartbeat; one that has just started counts from its start.

        A process that keeps reading counts on its own clock from the moment it saw a new
        heartbeat, so setting the machine's clock neither closes a live seat nor keeps a dead
        one open. The first reading has nothing but the wall clock.
        """
        daemon, gateway = state["daemon"], state["identities"]["claude"]["gateway"]
        written = [daemon.get("last_alive_at_ms"), gateway.get("last_check_at_ms")]
        beat = max(min(written) if all(type(at) is int for at in written) else 0, daemon["started_at_ms"])
        age = max(0.0, time.time() - beat / 1000)
        with self.lock:
            now = self.clock()
            if beat != self.beat:
                if self.beat is not None:
                    age = min(age, now - self.read_at)  # it was not there at the last reading
                self.beat, self.beat_at = beat, now - age
            self.read_at = now
            return now - self.beat_at

    def daemon_stale(self, state):
        return (self.heartbeat_age(state) > HEARTBEAT_LIMIT_SECONDS
                or self.proc is not None and not daemon_process(self.proc, state["daemon"].get("pid")))

    def state(self):
        return json.loads((self.home / ".rec/state.json").read_text())

    def control_signals(self, state):
        """Account events can precede the next account sync by a minute.
        Only trust whole daemon records for this lifetime. A later switch on
        this binding supersedes its account events, never a device revocation.
        """
        # This runtime launches the native service with TZ=UTC. Ignore a prior
        # daemon's errors after an explicitly authorized official recovery.
        started = state["daemon"]["started_at_ms"]
        with (self.home / ".rec/logs/daemon.log").open("rb") as log:
            log.seek(max(0, log.seek(0, 2) - 262144))
            lines = log.read().decode("utf-8", errors="replace").splitlines()
        account = None
        boundary = False
        events = {" reclaude event: account-review-required": "native_account_needs_review",
                  " reclaude event: account-banned": "native_account_unavailable"}
        for line in reversed(lines):
            ts_raw, sep, rest = line.partition(" reclaude ")
            if not sep:
                continue
            msg = " reclaude " + rest
            intercept = "reclaude intercept sync:" in msg
            if not intercept and (boundary or account or
                                  (msg not in events and not msg.startswith(" reclaude account sync: "))):
                continue
            try:
                parsed = datetime.fromisoformat(ts_raw.strip())
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                at = parsed.timestamp() * 1000
            except ValueError:
                continue
            if at < started:
                break
            if intercept:
                if any(code in line for code in ("device_revoked", "invalid_sk", "auth_revoked")):
                    return True, account
            elif msg in events:
                account = events[msg]
            elif (msg.startswith(" reclaude account sync: the account ")
                  and f" binding #{self.binding} changed (" in msg):
                boundary = True
        return False, account

    def control_authorization_revoked(self, state):
        return self.control_signals(state)[0]

    def dispatch_blocked(self):
        """Recheck at grant time, including a launch or a wait for a lease."""
        try:
            state = self.state()
            if self.daemon_stale(state):
                return True
            revoked, event = self.control_signals(state)
            identity = state["identities"]["claude"]
            error = str(identity.get("last_error") or "").lower()
            if any(k in error for k in ("device_revoked", "invalid_sk", "auth_revoked")):
                return True
            return bool(revoked or event or self.retired_account() or current_account_refusal(
                identity.get("last_error"), state["daemon"]["started_at_ms"]))
        except (OSError, KeyError, TypeError, ValueError):
            return True

    def authorization_revoked(self, state=None):
        try:
            state = self.state() if state is None else state
            error = str(state["identities"]["claude"].get("last_error") or "").lower()
            return any(
                code in error
                for code in ["device_revoked", "invalid_sk", "auth_revoked"]
            ) or self.control_authorization_revoked(state)
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def failed_health_checks(self):
        try:
            state = self.state()
            identity = state["identities"]["claude"]
            bindings = sorted(
                p.parent.parent.name
                for p in (self.home / ".rec/claude/accounts").glob(
                    "*/config/.credentials.json"
                )
            )
            failed = []
            # The daemon reports an unanswered sync twice: as this error and as an
            # unhealthy gateway. Both wait together.
            awaiting = self.awaiting_answer(identity.get("last_error"))
            if not state["daemon"]["running"] or not (identity["gateway"]["healthy"] or awaiting):
                failed.append("native_unavailable")
            if self.daemon_stale(state):
                failed.append(DAEMON_STALE)
            if not state["daemon"].get("leak_report"):
                failed.append("native_reporting_unavailable")
            current = (self.home / ".rec/claude/current").read_text().strip()
            same_binding = bindings == sorted(identity["bindings"]) == [self.binding] and current == self.binding
            if not same_binding:
                failed.append("native_binding_mismatch")
            revoked, account_event = self.control_signals(state)
            if revoked:
                failed.append("native_control_authorization_revoked")
            error = str(identity.get("last_error") or "").lower()
            if revoked or any(k in error for k in ("device_revoked", "invalid_sk", "auth_revoked")):
                failed.append("native_device_revoked")
            elif same_binding and self.retired_account():
                failed.append("native_account_unavailable")
            elif same_binding and (refusal := current_account_refusal(
                identity.get("last_error"), state["daemon"].get("started_at_ms")
            )):
                failed.append(refusal)
            elif same_binding and account_event:
                failed.append(account_event)
            elif identity.get("last_error") and not awaiting:
                failed.append("native_identity_error")
            return failed
        except (OSError, ValueError, KeyError, TypeError):
            return ["native_state_unavailable"]


def validate_official(proof, binding_id, org_id, now_ms, minimum_remaining=0.60):
    """Validate an optional operator-supplied, fresh official observation."""
    if (
        type(binding_id) is not int
        or binding_id <= 0
        or type(org_id) is not int
        or org_id <= 0
    ):
        raise ValueError("invalid_binding_or_org")
    if not 0 <= now_ms - proof["observed_at_ms"] < 120000:
        raise ValueError("official_proof_stale")
    if proof["quota"]["status"] != 200 or proof["devices"]["status"] != 200:
        raise ValueError("official_state_unavailable")
    quota = proof["quota"]["data"]
    limit, used = float(quota["quota_usd"]), float(quota["used_usd"])
    if not all(math.isfinite(v) for v in (limit, used, minimum_remaining)):
        raise ValueError("official_quota_invalid")
    if (
        quota.get("state") != "active"
        or quota.get("status") != "active"
        or quota.get("enabled") is not True
        or limit <= 0
        or used < 0
        or minimum_remaining <= 0
        or limit - used < minimum_remaining
    ):
        raise ValueError("official_quota_not_ready")
    devices = [d for d in proof["devices"]["data"] if d.get("id") == binding_id]
    if (
        len(devices) != 1
        or devices[0].get("org_id") != org_id
        or devices[0].get("revoked_at") is not None
    ):
        raise ValueError("native_device_not_active")
