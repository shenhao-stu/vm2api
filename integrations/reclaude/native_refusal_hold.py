"""After the provider refuses a turn outright, this seat sends nothing new for a while.

A refusal of that kind (403 at the provider, nothing produced) is far more often
about the account behind the seat than about the conversation that met it. The
seat's own health only learns of it at the next control-plane sync, tens of
seconds later. Every conversation sent in between is refused as well, and a
refused conversation is closed for good.

So the first refusal stops the seat at once. Callers get the 503 of a seat that
is not ready, and a pool continues them on another account, never refused and
never closed.

The hold ends by itself. An account taken out of service fails the health
checks by then, and those keep the seat closed. Otherwise the next turn is
sent: a refusal straight after a hold doubles the next hold, an answered turn
returns it to the first length.
"""
import threading
import time

FAILED_CHECK = "native_provider_refusal_hold"
FIRST_SECONDS = 180.0
LONGEST_SECONDS = 1800.0


class RefusalHold:
    def __init__(self, first_seconds=FIRST_SECONDS, longest_seconds=LONGEST_SECONDS, clock=time.monotonic):
        if not 0 < first_seconds <= longest_seconds:
            raise ValueError("invalid_refusal_hold")
        self.first_seconds, self.longest_seconds, self.clock = first_seconds, longest_seconds, clock
        self.lock = threading.Lock()
        self.until = None  # when the current hold ends
        self.streak = 0    # holds with no answered turn between them
        self.count = 0     # holds since this process started

    def _left(self):
        return 0.0 if self.until is None else max(0.0, self.until - self.clock())

    def admit(self):
        """A token for a turn that may be sent now, or None while the seat holds."""
        with self.lock:
            return None if self._left() > 0 else self.count

    def refused(self):
        """The provider refused a turn outright. Returns the seconds the seat holds from now."""
        with self.lock:
            left = self._left()
            if left > 0:
                # A turn that was already on its way when the hold began: the same event.
                return round(left)
            self.streak += 1
            self.count += 1
            seconds = min(self.longest_seconds, self.first_seconds * 2 ** min(self.streak - 1, 16))
            self.until = self.clock() + seconds
            return round(seconds)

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
            return {"holding": left > 0, "seconds_left": round(left), "streak": self.streak, "holds": self.count}
