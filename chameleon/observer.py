"""Traffic observation and the morph policy (hysteresis included)."""
from __future__ import annotations

import zlib
from collections import deque
from dataclasses import dataclass

from .forms import Form


@dataclass
class TrafficStats:
    messages: int
    total_bytes: int
    mean_size: float
    rate_per_s: float
    compressible_ratio: float  # est. zlib ratio 0..1
    idle_s: float


class TrafficObserver:
    """Sliding window over the most recent payloads."""

    def __init__(self, window: int = 64):
        self._samples: deque[tuple[float, int, int]] = deque(maxlen=window)
        self._last_at: float | None = None

    def record(self, payload: bytes, now: float) -> None:
        compressed = len(zlib.compress(payload)) if payload else 0
        self._samples.append((now, len(payload), compressed))
        self._last_at = now

    def stats(self, now: float) -> TrafficStats:
        n = len(self._samples)
        total = sum(s[1] for s in self._samples)
        compressed = sum(s[2] for s in self._samples)
        if n >= 2:
            # Rate over the most recent samples so a phase change
            # (bulk -> rapid) is seen quickly, not averaged away.
            recent = list(self._samples)[-8:]
            span = recent[-1][0] - recent[0][0]
            rate = (len(recent) - 1) / span if span > 0 else float(len(recent))
        else:
            rate = 0.0
        ratio = min(1.0, compressed / total) if total else 1.0
        idle = max(0.0, now - self._last_at) if self._last_at is not None else 0.0
        return TrafficStats(
            messages=n,
            total_bytes=total,
            mean_size=(total / n) if n else 0.0,
            rate_per_s=rate,
            compressible_ratio=ratio,
            idle_s=idle,
        )


class MorphPolicy:
    """Deterministic recommendation with dwell + cooldown hysteresis.

    Idle -> TEXT (exempt from cooldown); bulk + compressible ->
    COMPRESSED; many small rapid -> BATCHED; small chatty -> BINARY.
    """

    def __init__(self, min_dwell_s=2.0, cooldown_s=1.0, idle_timeout_s=5.0,
                 bulk_min_bytes=1024, batch_min_rate=20.0,
                 compress_max_ratio=0.7):
        self.min_dwell_s = min_dwell_s
        self.cooldown_s = cooldown_s
        self.idle_timeout_s = idle_timeout_s
        self.bulk_min_bytes = bulk_min_bytes
        self.batch_min_rate = batch_min_rate
        self.compress_max_ratio = compress_max_ratio
        self._last_morph_at: float | None = None

    def note_morph(self, now: float) -> None:
        self._last_morph_at = now

    def recommend(self, current: Form, stats: TrafficStats,
                  now: float, last_morph_at: float) -> Form | None:
        if stats.messages > 0 and stats.idle_s >= self.idle_timeout_s:
            if current is Form.TEXT:
                return None  # idle: stay readable, don't morph up
        idle_downgrade = (
            current is not Form.TEXT
            and stats.messages > 0
            and stats.idle_s >= self.idle_timeout_s
        )
        if idle_downgrade:
            desired = Form.TEXT
        elif (stats.mean_size >= self.bulk_min_bytes
              and stats.compressible_ratio <= self.compress_max_ratio
              and stats.messages >= 1):
            desired = Form.COMPRESSED
        elif (stats.messages >= 4
              and stats.rate_per_s >= self.batch_min_rate
              and stats.mean_size < self.bulk_min_bytes):
            desired = Form.BATCHED
        elif stats.messages >= 4 and stats.mean_size < self.bulk_min_bytes:
            desired = Form.BINARY
        elif stats.messages >= 4:
            # Bulk but incompressible: binary still beats text overhead.
            desired = Form.BINARY
        else:
            return None
        if desired is current:
            return None
        # Hysteresis: minimum dwell in the current form, then cooldown
        # since the last morph (idle downgrade exempt from cooldown).
        if last_morph_at is not None and now - last_morph_at < self.min_dwell_s:
            return None
        if (not idle_downgrade and self._last_morph_at is not None
                and now - self._last_morph_at < self.cooldown_s):
            return None
        return desired
