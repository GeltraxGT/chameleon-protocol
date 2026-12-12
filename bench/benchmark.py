#!/usr/bin/env python3
"""Benchmark: fixed-text vs fixed-binary vs chameleon (morphing).

Strategies, over the mixed / chatty / bulk workloads:

- ``fixed-text``   -- every payload encoded once in TEXT form.
- ``fixed-binary`` -- every payload encoded once in BINARY form.
- ``chameleon``    -- two real ``ChameleonSession`` objects wired
  back-to-back in-process (no sockets).  The client sends each payload at
  its virtual time; control replies (morph accept/reject, fallback) are
  pumped back and forth until quiescent.  ALL wire bytes in both
  directions count, including morph negotiation control frames.  Every
  payload the server receives is asserted equal to what was sent, in
  order -- a morph that loses, duplicates or reorders data fails the run.

Virtual time drives the morph policy (``send_data(now=t)``,
``idle_tick(now=t)``); wall time is used only to measure encode/decode
seconds.  The default ``MorphPolicy`` thresholds from CONTRACT.md are
used unchanged.

Honest overhead note: morphing is not free.  The chameleon strategy pays
TEXT overhead until the first morph, control bytes for every negotiation,
and (in BATCHED form) flush latency.  On pure chatty traffic with no
bulk/idle phases, fixed-binary can and does win -- the table reports
that as-is rather than tuning it away.

Core modules (``chameleon.forms`` / ``chameleon.session``) are imported
lazily inside functions so this file can be imported, and its CLI usage
errors reported, before the core lands.

CLI: ``python3 bench/benchmark.py [--seed N] [--out PATH]`` writes
``bench/results.json`` (or ``--out``) and prints a table.
Exit codes: 0 ok, 2 usage error, 1 runtime error (e.g. core missing).
"""

from __future__ import annotations

import json
import os
import sys
import time

# Runnable as `python3 bench/benchmark.py` from the repo root (or anywhere):
# make the repo root importable without needing bench/__init__.py.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from chameleon.workloads import bulk_workload, chatty_workload, mixed_workload

USAGE = "usage: python3 bench/benchmark.py [--seed N] [--out PATH]"

NOTE = (
    "Overhead is counted, not hidden: chameleon wire bytes include TEXT "
    "framing before the first morph and every morph-negotiation control "
    "frame in both directions. On pure chatty traffic (no bulk or idle "
    "phases to exploit) fixed-binary may beat chameleon; that result is "
    "reported as-is. Timings are localhost wall-clock encode/decode only; "
    "virtual time drives the morph policy."
)

# Flush a BATCHED queue at least this often in virtual time, bounding the
# latency batching adds; also flushed at phase ends, before an idle tick,
# and at the end of the workload.
FLUSH_INTERVAL_S = 0.5
# A virtual gap at least this large is treated as idle: flush first, then
# give the session an idle_tick so it can morph back to TEXT.
IDLE_GAP_S = 2.0


def _workloads(seed: int) -> dict[str, list[tuple[float, bytes]]]:
    return {
        "mixed": mixed_workload(seed=seed),
        "chatty": chatty_workload(seed=seed),
        "bulk": bulk_workload(seed=seed),
    }


def _result(wire_bytes, payload_bytes, messages, morphs, encode_s, decode_s,
            morph_log=None, bytes_by_form=None):
    return {
        "wire_bytes": wire_bytes,
        "payload_bytes": payload_bytes,
        "messages": messages,
        "morphs": morphs,
        "encode_s": encode_s,
        "decode_s": decode_s,
        "encode_decode_s": encode_s + decode_s,
        "mean_bytes_per_msg": (wire_bytes / messages) if messages else 0.0,
        "overhead_bytes": wire_bytes - payload_bytes,
        "morph_log": morph_log or [],
        "bytes_by_form": bytes_by_form or {},
    }


def run_fixed(workload, form_name: str) -> dict:
    """Encode every payload in one fixed form; decode; verify round-trip."""
    from chameleon.forms import Form, FormDecoder, Message, encode_message

    form = Form[form_name]
    payload_bytes = sum(len(p) for _, p in workload)

    start = time.perf_counter()
    frames = [
        encode_message(form, Message(seq=i, kind="data", payload=payload))
        for i, (_, payload) in enumerate(workload)
    ]
    encode_s = time.perf_counter() - start

    decoder = FormDecoder(form)
    received: list[bytes] = []
    start = time.perf_counter()
    for frame in frames:
        received.extend(m.payload for m in decoder.feed(frame))
    decode_s = time.perf_counter() - start

    sent = [p for _, p in workload]
    if received != sent:
        raise AssertionError(
            f"fixed-{form_name.lower()} round-trip mismatch: "
            f"sent {len(sent)} payloads, decoded {len(received)}")
    wire = sum(len(f) for f in frames)
    return _result(wire, payload_bytes, len(workload), morphs=0,
                   encode_s=encode_s, decode_s=decode_s,
                   bytes_by_form={form.value: wire})


def run_chameleon(workload) -> dict:
    """Two ChameleonSessions wired back-to-back; counts all wire bytes."""
    from chameleon.session import ChameleonSession

    client = ChameleonSession(role="client")
    server = ChameleonSession(role="server")
    payload_bytes = sum(len(p) for _, p in workload)
    wire = 0
    received: list[bytes] = []
    timing = {"encode_s": 0.0, "decode_s": 0.0}

    def pump(data: bytes, dst, peer) -> None:
        """Deliver bytes to dst, then bounce control replies until quiet."""
        nonlocal wire
        queue = [(data, dst, peer)]
        while queue:
            chunk, target, other = queue.pop(0)
            if not chunk:
                continue
            wire += len(chunk)
            t0 = time.perf_counter()
            messages = target.receive(chunk)
            if target is server:
                received.extend(m.payload for m in messages)
            reply = target.take_outbound()
            timing["decode_s"] += time.perf_counter() - t0
            if reply:
                queue.append((reply, other, target))

    def send(fn, *args, **kwargs) -> bytes:
        t0 = time.perf_counter()
        data = fn(*args, **kwargs)
        timing["encode_s"] += time.perf_counter() - t0
        return data

    prev_t = None
    last_flush_t = workload[0][0] if workload else 0.0
    for t, payload in workload:
        if prev_t is not None and t - prev_t >= IDLE_GAP_S:
            # Phase end + idle: deliver any batched queue in the current
            # form first, then let the sender morph back toward TEXT.
            pump(send(client.flush), server, client)
            pump(send(client.idle_tick, t), server, client)
            last_flush_t = t
        elif t - last_flush_t >= FLUSH_INTERVAL_S:
            pump(send(client.flush), server, client)
            last_flush_t = t
        pump(send(client.send_data, payload, now=t), server, client)
        prev_t = t
    pump(send(client.flush), server, client)
    # Any control bytes still queued on either side count too.
    pump(client.take_outbound(), server, client)
    pump(server.take_outbound(), client, server)

    sent = [p for _, p in workload]
    if received != sent:
        raise AssertionError(
            f"chameleon round-trip mismatch: sent {len(sent)} payloads, "
            f"server received {len(received)}")

    bytes_by_form: dict[str, int] = {}
    for session in (client, server):
        for form_name, count in (session.bytes_by_form or {}).items():
            key = getattr(form_name, "value", str(form_name))
            bytes_by_form[key] = bytes_by_form.get(key, 0) + int(count)

    morph_log = [
        {k: getattr(v, "value", v) for k, v in entry.items()}
        for entry in client.morph_log
    ]
    result = _result(wire, payload_bytes, len(workload),
                     morphs=len(client.morph_log),
                     encode_s=timing["encode_s"],
                     decode_s=timing["decode_s"],
                     morph_log=morph_log, bytes_by_form=bytes_by_form)
    result["server_morphs"] = len(server.morph_log)
    result["fallbacks"] = client.fallbacks + server.fallbacks
    result["final_form"] = getattr(client.form, "value", str(client.form))
    result["received"] = len(received)
    return result


def run_benchmark(seed: int = 42) -> dict:
    """Run all strategies over all workloads; return the results dict."""
    workloads = _workloads(seed)
    results: dict[str, dict[str, dict]] = {}
    for name, workload in workloads.items():
        results[name] = {
            "fixed-text": run_fixed(workload, "TEXT"),
            "fixed-binary": run_fixed(workload, "BINARY"),
            "chameleon": run_chameleon(workload),
        }
    return {
        "seed": seed,
        "note": NOTE,
        "workloads": {
            name: {
                "messages": len(wl),
                "payload_bytes": sum(len(p) for _, p in wl),
                "virtual_seconds": (wl[-1][0] - wl[0][0]) if wl else 0.0,
            }
            for name, wl in workloads.items()
        },
        "results": results,
    }


def format_table(report: dict) -> str:
    lines = [
        f"Chameleon benchmark (seed={report['seed']})",
        f"{'workload':<8} {'strategy':<13} {'wire B':>10} {'payload B':>10} "
        f"{'msgs':>5} {'morphs':>6} {'B/msg':>8} {'enc+dec ms':>10}",
    ]
    for workload_name, strategies in report["results"].items():
        for strategy, r in strategies.items():
            lines.append(
                f"{workload_name:<8} {strategy:<13} {r['wire_bytes']:>10} "
                f"{r['payload_bytes']:>10} {r['messages']:>5} "
                f"{r['morphs']:>6} {r['mean_bytes_per_msg']:>8.1f} "
                f"{r['encode_decode_s'] * 1000:>10.2f}")
    lines.append("")
    lines.append(report["note"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    seed = 42
    out = os.path.join(_REPO_ROOT, "bench", "results.json")
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            print(USAGE)
            return 0
        elif arg == "--seed" and i + 1 < len(argv):
            try:
                seed = int(argv[i + 1])
            except ValueError:
                print(USAGE, file=sys.stderr)
                return 2
            i += 2
        elif arg == "--out" and i + 1 < len(argv):
            out = argv[i + 1]
            i += 2
        else:
            print(USAGE, file=sys.stderr)
            return 2
    try:
        report = run_benchmark(seed=seed)
    except ImportError as exc:
        print(f"error: chameleon core unavailable ({exc}); "
              "benchmark needs chameleon.forms and chameleon.session",
              file=sys.stderr)
        return 1
    except Exception as exc:  # round-trip assertion, codec error, ...
        print(f"error: benchmark failed: {exc}", file=sys.stderr)
        return 1
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
        fh.write("\n")
    print(format_table(report))
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
