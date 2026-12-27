from ghci.clock import RealClock


def test_real_clock_sleeps_at_least_the_time_asked_for():
    clock = RealClock()
    start = clock.now()
    clock.sleep(0.01)
    assert clock.now() - start >= 0.01
