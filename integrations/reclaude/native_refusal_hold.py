"""After the provider refuses a turn outright, this seat sends nothing new for a while.

A refusal of that kind (403 at the provider, nothing produced) is far more often
about the account behind the seat than about the conversation that met it. The
seat's own health only learns of it at the next control-plane sync, tens of
seconds later. Every conversation sent in between is refused as well, and a
refused conversation is closed for good.

So the first refusal stops the seat at once. Callers get the 503 of a seat that
is not ready, and a pool continues them on another account, never refused and
never closed.

A hold lasts three minutes at least, and time alone does not end it on a seat
with an account of its own. 34065, 2026-12-23: a 401 at 15:30:52, the hold over
at 15:33:52, two more turns sent at 15:34:16 and both refused. The control
plane's syncs were clean throughout; it named the account a second later. So the
provider must first have answered this account again: with a whole /usage report
to the seat's own CLI, asked for after the last refusal.

The reading that falls due next is taken when the hold's time is over, so that
a seat in order is back in three to four minutes. Of the eight refusals known to
be a 401 by 2026-12-29, seven were the end of the account. Three of those seats
were asked for a report later, and none came (33871, 34050, 34059). After the
eighth the next turn was answered, four minutes on (34053, 2026-12-17 09:05).

A refusal straight after a hold doubles the next one, an answered turn returns
it to the first length. A worker without an account of its own (an API key) has
no such report, and its hold still ends with the time.
"""
import threading
import time

FAILED_CHECK = "native_provider_refusal_hold"
FIRST_SECONDS = 180.0
LONGEST_SECONDS = 1800.0


class RefusalHold:
    def __init__(self, first_seconds=FIRST_SECONDS, longest_seconds=LONGEST_SECONDS, clock=time.monotonic,
                 *, evidence_required=False):
        if not 0 < first_seconds <= longest_seconds:
            raise ValueError("invalid_refusal_hold")
        self.first_seconds, self.longest_seconds, self.clock = first_seconds, longest_seconds, clock
        self.evidence_required = evidence_required
        self.lock = threading.Lock()
        self.until = None  # when the current hold ends
        self.unproved = None  # when the last refusal came that no evidence has followed yet
        self.streak = 0    # holds with no answered turn between them
        self.count = 0     # holds since this process started

    def _left(self):
        return 0.0 if self.until is None else max(0.0, self.until - self.clock())

    def _holding(self):
        return self._left() > 0 or self.unproved is not None

    def admit(self):
        """A token for a turn that may be sent now, or None while the seat holds."""
        with self.lock:
            return None if self._holding() else self.count

    def refused(self):
        """The provider refused a turn outright. Returns the seconds the seat holds from now."""
        with self.lock:
            holding, left = self._holding(), self._left()
            if self.evidence_required:
                self.unproved = self.clock()
            if holding:
                # A turn that was already on its way when the hold began: the same event.
                return round(left)
            self.streak += 1
            self.count += 1
            seconds = min(self.longest_seconds, self.first_seconds * 2 ** min(self.streak - 1, 16))
            self.until = self.clock() + seconds
            return round(seconds)

    def proved(self, asked_at):
        """The provider gave this account a whole report, asked for at `asked_at` on this clock."""
        with self.lock:
            if self.unproved is not None and asked_at > self.unproved:
                self.unproved = None

    def reading_due(self):
        """When the hold's time ends, on this clock, if only a report is wanted then; else None."""
        with self.lock:
            return None if self.unproved is None else self.until

    def answered(self, token):
        """The provider answered a turn admitted with `token`.

        Only a turn sent after the last refusal says anything about the account
        now; one that was on its way before it does not.
        """
        with self.lock:
            if token is not None and token == self.count:
                self.streak = 0

    def snapshot(self):
        with self.lock:
            left = self._left()
            return {"holding": self._holding(), "seconds_left": round(left), "streak": self.streak,
                    "holds": self.count, **({"awaits_reading": True} if self.unproved is not None else {})}
