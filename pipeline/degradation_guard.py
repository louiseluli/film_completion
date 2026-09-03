"""pipeline/degradation_guard.py — Batch 10.1: detects a fragile
source DEGRADING under sustained load, not just outright FAILING.

Batch 10's own outage guards (a consecutive-SOURCE_FAILURE counter)
only fire on hard failure. Wikidata's chunk times escalated from 407s
to 43,908s across a single wave without ever tripping that counter
(failures stayed a minority within each chunk even as the chunk got
dramatically slower) — the exact gap this module closes.

A caller feeds one `NetworkWindow` observation per checkpoint (a
Cinemorgue microbatch, a Wikidata chunk — whatever granularity the
caller checkpoints at) to `DegradationGuard.evaluate()`, which returns
one of HEALTHY / DOWNGRADE / PARK using four evidence-derived criteria
(order Batch 10.1 sec 14):

  D. this window's own source-failure rate >= 10%           -> PARK immediately
  B. this window's 429/retry wall-time fraction >= 50%       -> PARK immediately
  A/C. this window's seconds/request >= 3x the healthy
       baseline (median of the first `baseline_window_count`
       real, non-trivial windows) -> DOWNGRADE on the first
       occurrence, PARK if it happens twice in a row (a single
       slow window is treated as a transient blip, not evidence
       of sustained degradation — order sec 17 explicitly
       requires "one transient slow window does not stop")

A DOWNGRADE verdict means "this checkpoint stops it from evaluate()
alone" is deliberately NOT enforced here — that decision (retry
serial, treat as PARK, etc.) is the caller's own source-specific
policy (see phase_c.py's Cinemorgue-specific downgrade-to-max1
handling; a source with no serial fallback, like Wikidata, can simply
treat DOWNGRADE as PARK).

A window with too few real requests (mostly not_applicable / zero-
network titles) never anchors the baseline or triggers a latency
signal at all — order sec 14 explicitly warns against using a mostly-
NOT_APPLICABLE chunk as the timing baseline."""
from __future__ import annotations

from dataclasses import dataclass, field

HEALTHY = "healthy"
DOWNGRADE = "downgrade"
PARK = "park"


@dataclass(frozen=True)
class NetworkWindow:
    """One checkpoint's worth of network activity for a fragile source."""
    n_requests: int
    elapsed_seconds: float
    n_429: int
    backoff_seconds: float
    n_titles: int
    n_source_failure: int

    @property
    def seconds_per_request(self) -> float:
        return self.elapsed_seconds / self.n_requests if self.n_requests else 0.0

    @property
    def retry_wall_fraction(self) -> float:
        if self.elapsed_seconds <= 0:
            return 0.0
        return min(self.backoff_seconds / self.elapsed_seconds, 1.0)

    @property
    def source_failure_rate(self) -> float:
        return self.n_source_failure / self.n_titles if self.n_titles else 0.0


@dataclass
class DegradationGuard:
    min_requests_for_baseline: int = 5
    baseline_window_count: int = 3
    latency_multiplier: float = 3.0
    retry_fraction_threshold: float = 0.5
    failure_rate_threshold: float = 0.10

    _baseline_windows: list[NetworkWindow] = field(default_factory=list)
    _consecutive_slow: int = 0
    history: list[tuple[NetworkWindow, str]] = field(default_factory=list)

    @property
    def has_baseline(self) -> bool:
        return len(self._baseline_windows) >= self.baseline_window_count

    @property
    def baseline_seconds_per_request(self) -> float | None:
        """The MINIMUM (fastest/best) observed rate among the baseline
        candidates, not their median -- median would let degradation
        that starts on window 2 or 3 (before a clean baseline finishes
        forming) poison the very threshold meant to catch it. This is
        exactly the real Batch 10 Wikidata shape: chunk 000 was fast
        (407.5s), chunks 001-002 were already 5-6x slower (2381.2s,
        2574.3s) — a median baseline across those three would anchor at
        an already-degraded pace and never trigger. Using the fastest
        observed rate keeps the guard sensitive to degradation that
        begins early, at the cost of being slightly more eager to flag
        a DOWNGRADE — an acceptable tradeoff on a resume-safe
        architecture where interrupting too early costs nothing."""
        if not self.has_baseline:
            return None
        return min(w.seconds_per_request for w in self._baseline_windows)

    def evaluate(self, window: NetworkWindow) -> str:
        """Feed one checkpoint's NetworkWindow, get back HEALTHY /
        DOWNGRADE / PARK. Every window is recorded in `.history`
        regardless of verdict."""
        # D: acute failure-rate signal, checked first, independent of baseline.
        if window.n_titles and window.source_failure_rate >= self.failure_rate_threshold:
            self._consecutive_slow = 0
            verdict = PARK
            self.history.append((window, verdict))
            return verdict

        # B: acute retry/429-dominated wall time. Requires >=2 separate
        # 429 events, not just a high fraction from a single one -- at
        # low per-window request counts (the norm after Batch 10.1's
        # label-fanout fix cut most windows to single-digit requests),
        # one ordinary rate-limit pause with a large Retry-After can
        # trivially exceed 50% of a short window's wall time on its
        # own, even though the retry mechanism already handled it fine
        # and the window otherwise succeeded completely. Two or more
        # 429s in one window is the actual "sustained retry pressure"
        # signal this criterion is meant to catch (confirmed false-
        # positive live during Batch 10.1's own Wikidata recovery:
        # chunk 8, backoff_seconds=34.0/elapsed=64.8=52.5% from a
        # single 429, zero failures, otherwise a normal-paced chunk).
        if window.n_429 >= 2 and window.retry_wall_fraction >= self.retry_fraction_threshold:
            self._consecutive_slow = 0
            verdict = PARK
            self.history.append((window, verdict))
            return verdict

        # Not yet enough real windows to have a baseline -- this window
        # itself becomes a baseline candidate if it did real work.
        if not self.has_baseline:
            if window.n_requests >= self.min_requests_for_baseline:
                self._baseline_windows.append(window)
            verdict = HEALTHY
            self.history.append((window, verdict))
            return verdict

        # Too small a window to say anything meaningful about latency
        # (e.g. an almost-entirely-not_applicable chunk) -- healthy by
        # default, does not reset or extend the slow streak either way.
        if window.n_requests < self.min_requests_for_baseline:
            verdict = HEALTHY
            self.history.append((window, verdict))
            return verdict

        baseline = self.baseline_seconds_per_request
        if baseline and window.seconds_per_request >= self.latency_multiplier * baseline:
            self._consecutive_slow += 1
            verdict = PARK if self._consecutive_slow >= 2 else DOWNGRADE
        else:
            self._consecutive_slow = 0
            verdict = HEALTHY

        self.history.append((window, verdict))
        return verdict
