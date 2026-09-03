"""Tests for pipeline/degradation_guard.py (Batch 10.1 Part B): detects
a fragile source DEGRADING under sustained load, not just outright
failing -- the exact gap that let Wikidata's chunk times escalate from
407s to 43,908s across Batch 10 without ever tripping the existing
consecutive-SOURCE_FAILURE outage counter."""
from __future__ import annotations

from pipeline.degradation_guard import DOWNGRADE, HEALTHY, PARK, DegradationGuard, NetworkWindow


def _window(*, n_requests=20, elapsed_seconds=20.0, n_429=0, backoff_seconds=0.0,
            n_titles=20, n_source_failure=0):
    return NetworkWindow(
        n_requests=n_requests, elapsed_seconds=elapsed_seconds, n_429=n_429,
        backoff_seconds=backoff_seconds, n_titles=n_titles, n_source_failure=n_source_failure,
    )


class TestHealthyWindowsContinue:
    def test_consistent_pace_stays_healthy_after_baseline(self):
        guard = DegradationGuard(baseline_window_count=3)
        for _ in range(10):
            assert guard.evaluate(_window(n_requests=20, elapsed_seconds=20.0)) == HEALTHY

    def test_windows_before_baseline_established_are_healthy(self):
        guard = DegradationGuard(baseline_window_count=3)
        assert guard.evaluate(_window()) == HEALTHY
        assert guard.evaluate(_window()) == HEALTHY
        assert not guard.has_baseline  # 2 windows recorded, needs 3


class TestTransientBlipDoesNotStop:
    def test_single_slow_window_only_downgrades_not_parks(self):
        guard = DegradationGuard(baseline_window_count=3, latency_multiplier=3.0)
        for _ in range(3):
            guard.evaluate(_window(n_requests=20, elapsed_seconds=20.0))  # 1.0s/req baseline
        assert guard.has_baseline
        verdict = guard.evaluate(_window(n_requests=20, elapsed_seconds=80.0))  # 4x baseline
        assert verdict == DOWNGRADE

    def test_recovery_after_one_slow_window_resets_streak(self):
        guard = DegradationGuard(baseline_window_count=3, latency_multiplier=3.0)
        for _ in range(3):
            guard.evaluate(_window(n_requests=20, elapsed_seconds=20.0))
        assert guard.evaluate(_window(n_requests=20, elapsed_seconds=80.0)) == DOWNGRADE
        assert guard.evaluate(_window(n_requests=20, elapsed_seconds=20.0)) == HEALTHY  # back to normal
        # streak reset -- a second slow window now needs 2 more, not 1, to park
        assert guard.evaluate(_window(n_requests=20, elapsed_seconds=80.0)) == DOWNGRADE


class TestSustainedSlowdownParks:
    def test_two_consecutive_slow_windows_park(self):
        guard = DegradationGuard(baseline_window_count=3, latency_multiplier=3.0)
        for _ in range(3):
            guard.evaluate(_window(n_requests=20, elapsed_seconds=20.0))
        assert guard.evaluate(_window(n_requests=20, elapsed_seconds=80.0)) == DOWNGRADE
        assert guard.evaluate(_window(n_requests=20, elapsed_seconds=90.0)) == PARK

    def test_the_batch10_escalation_shape_parks(self):
        """Reproduces the exact Batch 10 Wikidata shape: chunk times
        climbing 407s -> 2381s -> 2574s -> 2631s -> 5482s -> 20965s.
        The guard must park well before the 5th/6th chunk, not ride it
        out to a 12-hour chunk."""
        guard = DegradationGuard(baseline_window_count=3, latency_multiplier=3.0, min_requests_for_baseline=5)
        chunk_times = [407.5, 2381.2, 2574.3, 2631.6, 5482.0, 20965.6]
        verdicts = [guard.evaluate(_window(n_requests=20, elapsed_seconds=t)) for t in chunk_times]
        assert PARK in verdicts
        assert verdicts.index(PARK) <= 4  # parks by (at latest) the 5482.0s chunk, not the 20965.6s one


class TestRetryHeavyWindowParks:
    def test_429_dominated_wall_time_parks_immediately(self):
        guard = DegradationGuard(retry_fraction_threshold=0.5)
        window = _window(n_requests=20, elapsed_seconds=100.0, n_429=15, backoff_seconds=60.0)
        assert guard.evaluate(window) == PARK

    def test_below_retry_threshold_does_not_park(self):
        guard = DegradationGuard(retry_fraction_threshold=0.5, baseline_window_count=3)
        window = _window(n_requests=20, elapsed_seconds=100.0, n_429=2, backoff_seconds=20.0)
        assert guard.evaluate(window) == HEALTHY

    def test_single_429_with_high_fraction_does_not_park(self):
        """Regression for a live false positive found during Batch
        10.1's own Wikidata recovery: chunk 8 had backoff_seconds=34.0
        / elapsed=64.8 = 52.5% from exactly ONE 429, zero source
        failures, otherwise a completely normal-paced 1000-title
        chunk. At the low per-chunk request counts the label-fanout
        fix produces, one ordinary rate-limit pause can trivially
        exceed 50% of wall time on its own -- must not park on that
        alone."""
        guard = DegradationGuard(retry_fraction_threshold=0.5, baseline_window_count=2, min_requests_for_baseline=3)
        guard.evaluate(_window(n_requests=14, elapsed_seconds=60.2, n_429=0, backoff_seconds=0.0))
        guard.evaluate(_window(n_requests=9, elapsed_seconds=46.3, n_429=1, backoff_seconds=0.0))
        verdict = guard.evaluate(_window(n_requests=9, elapsed_seconds=64.76, n_429=1, backoff_seconds=34.0))
        assert verdict != PARK

    def test_two_429s_with_high_fraction_still_parks(self):
        guard = DegradationGuard(retry_fraction_threshold=0.5, baseline_window_count=3)
        window = _window(n_requests=20, elapsed_seconds=100.0, n_429=3, backoff_seconds=70.0)
        assert guard.evaluate(window) == PARK


class TestSourceFailureRateParks:
    def test_high_failure_rate_parks_immediately(self):
        guard = DegradationGuard(failure_rate_threshold=0.10)
        window = _window(n_requests=20, elapsed_seconds=20.0, n_titles=100, n_source_failure=15)
        assert guard.evaluate(window) == PARK

    def test_low_failure_rate_stays_healthy(self):
        guard = DegradationGuard(failure_rate_threshold=0.10, baseline_window_count=3)
        window = _window(n_requests=20, elapsed_seconds=20.0, n_titles=100, n_source_failure=3)
        assert guard.evaluate(window) == HEALTHY

    def test_source_failures_remain_retryable_guard_never_mutates_state(self):
        """The guard is purely an observer -- it must never claim to
        touch durable source state; verified here by construction (no
        DB connection is ever passed to it)."""
        guard = DegradationGuard()
        import inspect
        sig = inspect.signature(DegradationGuard.evaluate)
        assert "conn" not in sig.parameters


class TestBaselineIgnoresTrivialWindows:
    def test_mostly_not_applicable_window_never_anchors_baseline(self):
        """order sec 14: do not use the first mostly-NOT_APPLICABLE
        chunk as the sole timing baseline -- a window with too few real
        requests must not count toward establishing it."""
        guard = DegradationGuard(baseline_window_count=3, min_requests_for_baseline=5)
        tiny = _window(n_requests=1, elapsed_seconds=0.4)  # near-instant, almost all not_applicable
        for _ in range(5):
            guard.evaluate(tiny)
        assert not guard.has_baseline

    def test_trivial_window_after_baseline_does_not_reset_streak(self):
        guard = DegradationGuard(baseline_window_count=3, latency_multiplier=3.0, min_requests_for_baseline=5)
        for _ in range(3):
            guard.evaluate(_window(n_requests=20, elapsed_seconds=20.0))
        assert guard.evaluate(_window(n_requests=20, elapsed_seconds=80.0)) == DOWNGRADE
        assert guard.evaluate(_window(n_requests=1, elapsed_seconds=0.4)) == HEALTHY  # trivial, ignored
        assert guard.evaluate(_window(n_requests=20, elapsed_seconds=90.0)) == PARK  # streak still counted


class TestHistoryRecorded:
    def test_every_window_recorded_with_its_verdict(self):
        guard = DegradationGuard(baseline_window_count=2)
        guard.evaluate(_window())
        guard.evaluate(_window())
        guard.evaluate(_window())
        assert len(guard.history) == 3
        assert all(v == HEALTHY for _, v in guard.history)
