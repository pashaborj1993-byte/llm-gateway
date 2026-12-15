from gateway.breaker import CircuitBreaker, State


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_opens_after_threshold_and_skips():
    b = CircuitBreaker(failure_threshold=3, cooldown_s=10, clock=Clock())
    for _ in range(2):
        b.record_failure()
    assert b.allow()
    b.record_failure()
    assert b.state is State.OPEN
    assert not b.allow()


def test_success_resets_failure_count():
    b = CircuitBreaker(failure_threshold=2, clock=Clock())
    b.record_failure()
    b.record_success()
    b.record_failure()
    assert b.state is State.CLOSED


def test_half_open_lets_one_probe_through():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=1, cooldown_s=10, clock=clock)
    b.record_failure()
    clock.t = 10
    assert b.state is State.HALF_OPEN
    assert b.allow()  # the probe
    assert not b.allow()  # everyone else waits for the probe


def test_probe_success_closes_failure_reopens():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=1, cooldown_s=10, clock=clock)
    b.record_failure()
    clock.t = 10
    b.allow()
    b.record_failure()
    assert b.state is State.OPEN
    clock.t = 20
    b.allow()
    b.record_success()
    assert b.state is State.CLOSED
    assert b.allow()
