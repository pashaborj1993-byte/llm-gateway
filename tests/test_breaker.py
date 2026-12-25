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


def test_late_success_from_before_the_outage_does_not_close_the_circuit():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=2, cooldown_s=10, clock=clock)
    slow, *failing = [b.allow() for _ in range(3)]
    for permit in failing:
        permit.failure()
    assert b.state is State.OPEN
    slow.success()
    assert b.state is State.OPEN


def test_late_results_do_not_disturb_the_probe():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=1, cooldown_s=10, clock=clock)
    old = [b.allow() for _ in range(4)]
    old[0].failure()
    clock.t = 5
    old[1].failure()  # must not restart the cooldown
    clock.t = 10
    probe = b.allow()
    old[2].release()  # must not free the probe's slot
    assert not b.allow()
    old[3].failure()  # must not reopen the circuit while the probe is running
    assert b.state is State.HALF_OPEN
    probe.success()
    assert b.state is State.CLOSED
