"""A per-provider circuit breaker.

closed     -> requests flow. After `failure_threshold` failures in a row it opens.
open       -> the provider is skipped, so the router fails over at once instead of
              waiting for timeouts. After `cooldown_s` it becomes half-open.
half_open  -> one probe request is let through. Success closes it, failure opens it again.

State is kept in each gateway instance on purpose. A breaker reflects what this instance
sees on its own network path, needs no round trip to Redis on the hot path, and each
instance learns that a provider is down after only a few failed requests.

Requests can overlap a state change. `allow` returns a permit tied to the state it was given
in, and a verdict from an earlier state is ignored: a slow request that started before the
provider went down says nothing about whether it is back.
"""

import time
from collections.abc import Callable
from enum import StrEnum


class State(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class Permit:
    """Leave to make one call. Report how it went with exactly one of the methods."""

    def __init__(self, breaker: "CircuitBreaker") -> None:
        self._breaker = breaker
        self._generation = breaker.generation

    @property
    def _current(self) -> bool:
        return self._breaker.generation == self._generation

    def success(self) -> None:
        if self._current:
            self._breaker.record_success()

    def failure(self) -> None:
        if self._current:
            self._breaker.record_failure()

    def release(self) -> None:
        """The call ended without a verdict (the client hung up): let another probe through."""
        if self._current:
            self._breaker.release()


class CircuitBreaker:
    def __init__(
        self,
        failure_threshold: int = 5,
        cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._failures = 0
        self._opened_at = 0.0
        self._state = State.CLOSED
        self._probe_in_flight = False
        self.generation = 0  # goes up on every change of state

    def _enter(self, state: State) -> None:
        self._state = state
        self._probe_in_flight = False
        self.generation += 1

    @property
    def state(self) -> State:
        if self._state is State.OPEN and self._clock() - self._opened_at >= self.cooldown_s:
            self._enter(State.HALF_OPEN)
        return self._state

    def allow(self) -> Permit | None:
        """Ask before calling the provider. None means skip it."""
        state = self.state
        if state is State.CLOSED:
            return Permit(self)
        if state is State.HALF_OPEN and not self._probe_in_flight:
            self._probe_in_flight = True
            return Permit(self)
        return None

    def release(self) -> None:
        self._probe_in_flight = False

    def record_success(self) -> None:
        self._failures = 0
        if self._state is not State.CLOSED:
            self._enter(State.CLOSED)

    def record_failure(self) -> None:
        self._failures += 1
        if self._state is State.HALF_OPEN or self._failures >= self.failure_threshold:
            self._enter(State.OPEN)
            self._opened_at = self._clock()
