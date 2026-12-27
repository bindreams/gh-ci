from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Callable, TextIO, TypeVar

from ghci.clock import Clock
from ghci.colors import Palette
from ghci.github import GitHubTransientError
from ghci.watch.output import format_retry_line


T = TypeVar("T")

# Limits a request function to the time left for the current try.
Within = Callable[[Callable[..., Any]], Callable[..., Any]]


# Seconds a try may take even if the deadline is nearer, so that the one made at the deadline can succeed.
_SHORTEST_TRY = 10.0


class DeadlineReached(Exception):
    """GitHub could not be reached before the watch's deadline."""


class Retry:
    """Asks GitHub every `interval` seconds until it answers or `timeout` seconds (0: no limit) have passed."""

    def __init__(self, *, clock: Clock, interval: float, timeout: float, stderr: TextIO, palette: Palette) -> None:
        self.clock = clock
        self.interval = interval
        self.deadline = clock.now() + timeout if timeout > 0 else math.inf
        self.stderr = stderr
        self.palette = palette
        self._lost = 0.0

    def expired(self) -> bool:
        return self.clock.now() >= self.deadline

    def watched_time(self) -> float:
        """Seconds on a clock that stands still while GitHub does not answer, so an outage does not count as CI
        inactivity."""
        return self.clock.now() - self._lost

    def wait(self) -> None:
        self.clock.sleep(self._pause(self.clock.now()))

    def call(self, fetch: Callable[[Within], T]) -> T:
        """fetch's answer. Raises DeadlineReached; errors that are not transient pass through."""
        first_try = self.clock.now()
        while True:
            this_try = self.clock.now()
            try:
                answer = fetch(self._within(max(self.deadline, this_try + _SHORTEST_TRY)))
            except GitHubTransientError as e:
                now = self.clock.now()
                gives_up = now >= self.deadline
                line = format_retry_line(when=datetime.now(), error=str(e),
                                         retry_in=None if gives_up else self._pause(now), palette=self.palette)
                print(line, file=self.stderr, flush=True)
                if gives_up:
                    raise DeadlineReached from e
                self.clock.sleep(self._pause(now))
            else:
                self._lost += this_try - first_try
                return answer

    def _within(self, ends: float) -> Within:
        def limit(request: Callable[..., Any]) -> Callable[..., Any]:
            def call(*args: Any, **kwargs: Any) -> Any:
                left = ends - self.clock.now()
                if left <= 0:
                    raise GitHubTransientError("earlier requests of this poll used up its time")
                return request(*args, time_limit=left, **kwargs)
            return call
        return limit

    def _pause(self, now: float) -> float:
        return min(self.interval, max(0.0, self.deadline - now))
