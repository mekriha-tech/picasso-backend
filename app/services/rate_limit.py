"""Tiny in-memory sliding-window rate limiter for the admin image checker.

Per process: with several instances each keeps its own counts, which is fine for a tool only the
owner uses (the limit is there to stop a stuck script or a stolen session from using the CPU).
"""
import time
from collections import defaultdict, deque


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window_seconds, clock
        self._hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        """Records a hit and returns True, or returns False (recording nothing) when `key` has
        already used up its hits in the window."""
        now = self.clock()
        hits = self._hits[key]
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True

    def reset(self) -> None:
        self._hits.clear()
