"""Per-address rate limits. Counted separately in each server process."""
import os
import threading
import time


class Bucket:
    def __init__(self, per_second, burst):
        self.rate, self.burst = per_second, burst
        self.seen = {}
        self.lock = threading.Lock()

    def allow(self, key):
        now = time.monotonic()
        with self.lock:
            if len(self.seen) > 50_000:  # forget addresses that are back to a full allowance
                full_after = self.burst / self.rate
                self.seen = {k: v for k, v in self.seen.items() if now - v[1] < full_after}
            tokens, last = self.seen.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            ok = tokens >= 1
            self.seen[key] = (tokens - 1 if ok else tokens, now)
            return ok


requests = Bucket(float(os.getenv("RATE_PER_SECOND", "20")), float(os.getenv("RATE_BURST", "80")))
messages = Bucket(float(os.getenv("MESSAGES_PER_SECOND", "1")), float(os.getenv("MESSAGES_BURST", "5")))  # per player
signups = Bucket(float(os.getenv("SIGNUPS_PER_HOUR", "30")) / 3600, float(os.getenv("SIGNUPS_PER_HOUR", "30")))
