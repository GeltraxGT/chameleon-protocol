"""Deterministic synthetic workloads for the Chameleon Protocol benchmark.

Each workload is a list of ``(virtual_time_s, payload)`` pairs.  Virtual
times are float seconds on a synthetic clock: the benchmark passes them to
the morph policy (``send_data(..., now=t)``) so a workload spanning ~45
virtual seconds replays in milliseconds of wall time.  Payloads are
generated from a seeded ``random.Random`` so every run with the same seed
produces byte-identical traffic -- benchmark numbers are comparable across
runs and machines (wall-clock encode/decode timings aside).

This module deliberately imports nothing from the rest of the ``chameleon``
package, so it works (and is testable) before/without the core modules.
"""

from __future__ import annotations

import random

# Phase shapes for the mixed workload.  Counts are chosen so each phase is
# long enough for a 64-message observer window and the default morph
# policy (2 s dwell, 1 s cooldown) to react inside the phase, not after it:
#   chatty  60 msgs / 0.2 s  -> small chatty traffic, expect TEXT->BINARY
#   bulk    40 msgs / 0.5 s  -> 2-8 KiB repetitive, expect ->COMPRESSED
#   rapid  150 msgs / 0.01 s  -> many small rapid,    expect ->BATCHED
#   idle    +8 s gap          -> past the 5 s idle timeout, expect ->TEXT
#   chatty  40 msgs / 0.2 s   -> chatty again,        expect ->BINARY
MIXED_CHATTY_COUNT = 60
MIXED_BULK_COUNT = 40
MIXED_RAPID_COUNT = 150
MIXED_RECHATTY_COUNT = 40
MIXED_IDLE_GAP_S = 8.0

_WORDS = (
    "hello", "ping", "status", "ok", "ready", "update", "check", "sync",
    "user", "room", "message", "typing", "seen", "ack", "node", "peer",
    "hello there", "sounds good", "on my way", "see you soon",
)


def _text_payload(rng: random.Random, lo: int, hi: int) -> bytes:
    """A chat-like UTF-8 payload whose length is within [lo, hi] bytes."""
    target = rng.randint(lo, hi)
    parts: list[str] = []
    length = 0
    while length < target:
        word = rng.choice(_WORDS)
        extra = len(word) if not parts else len(word) + 1
        if length + extra > hi:
            break
        parts.append(word)
        length += extra
    text = " ".join(parts)
    if len(text) < lo:  # pad with a filler word fragment to reach lo
        text = (text + " " + "x" * lo)[:lo] if text else "x" * lo
    return text.encode("utf-8")


def _bulk_payload(rng: random.Random, lo: int = 2048, hi: int = 8192) -> bytes:
    """A 2-8 KiB highly compressible payload (repetitive record-like text)."""
    target = rng.randint(lo, hi)
    record = (
        "record id=%04d status=active region=eu-west tier=standard "
        "checksum=0123456789abcdef;\n" % rng.randint(0, 9999)
    ).encode("utf-8")
    repeats = target // len(record) + 1
    return (record * repeats)[:target]


def _phase(rng, count, gap_s, make_payload, start_t, first_gap=None):
    """Build one phase; returns (items, last_time)."""
    items = []
    t = start_t
    for i in range(count):
        if i == 0:
            if first_gap is not None:
                t += first_gap
        else:
            t += gap_s
        items.append((round(t, 6), make_payload(rng)))
    return items, t


def chatty_workload(seed: int = 42, n: int = 200) -> list[tuple[float, bytes]]:
    """``n`` small chat messages (20-80 B) every 0.2 virtual seconds."""
    if n < 0:
        raise ValueError("n must be >= 0")
    rng = random.Random(seed)
    items, _ = _phase(rng, n, 0.2, lambda r: _text_payload(r, 20, 80), 0.0)
    return items


def bulk_workload(seed: int = 42, n: int = 50) -> list[tuple[float, bytes]]:
    """``n`` bulk compressible payloads (2-8 KiB) every 0.5 virtual seconds."""
    if n < 0:
        raise ValueError("n must be >= 0")
    rng = random.Random(seed)
    items, _ = _phase(rng, n, 0.5, _bulk_payload, 0.0)
    return items


def mixed_workload(seed: int = 42) -> list[tuple[float, bytes]]:
    """Chatty -> bulk compressible -> many-small-rapid -> idle -> chatty.

    Phase gaps: 0.2 s (chatty), 0.5 s (bulk), 0.01 s (rapid), an 8 s idle
    gap (past the default 5 s idle timeout), then 0.2 s chatty again.
    Deterministic per seed; virtual times are strictly increasing.
    """
    rng = random.Random(seed)
    items: list[tuple[float, bytes]] = []
    t = 0.0

    phase, t = _phase(
        rng, MIXED_CHATTY_COUNT, 0.2, lambda r: _text_payload(r, 20, 80), t)
    items += phase
    phase, t = _phase(rng, MIXED_BULK_COUNT, 0.5, _bulk_payload, t,
                      first_gap=0.5)
    items += phase
    phase, t = _phase(
        rng, MIXED_RAPID_COUNT, 0.01, lambda r: _text_payload(r, 30, 60), t,
        first_gap=0.01)
    items += phase
    # Idle gap: first post-idle message lands exactly +8 s after the last
    # rapid message, then chatty spacing resumes.
    phase, t = _phase(
        rng, MIXED_RECHATTY_COUNT, 0.2, lambda r: _text_payload(r, 20, 80), t,
        first_gap=MIXED_IDLE_GAP_S)
    items += phase
    return items
