# Chameleon Protocol

**A protocol that morphs.** A connection starts as plain HTTP-like text,
observes its own traffic, and negotiates itself into binary, compressed or
batched forms mid-connection — then morphs back to readable text when idle.
Sequence numbers never reset; a morph only ever lands on a message boundary.

![Demo — idle, back in TEXT form](docs/screenshots/demo.png)
![Morphing through the forms](docs/screenshots/morph.gif)

Live demo (simulation): https://geltraxgt.github.io/chameleon-protocol/
Protocol spec: [SPEC.md](SPEC.md) (RFC-style, not an IETF document)

> Research example. Localhost, toy codecs (zlib only), no auth/encryption,
> no congestion control. Not a standards proposal, not production transport.

## The four skins

| Form | Wire | Wins when |
|---|---|---|
| `TEXT` | HTTP-like headers (`MSG <seq> <len>`, `Kind:`/`Epoch:`/`Length:`), length-prefixed payload | starting up, idle, debugging — a human can read it off the wire |
| `BINARY` | compact 21-byte frame header | small chatty messages |
| `COMPRESSED` | binary frame, zlib payload | bulk compressible payloads |
| `BATCHED` | several messages coalesced into one compressed frame | many small rapid messages (trades flush latency for bytes) |

## How morphing works

- **Observe** — a sliding-window traffic observer tracks message sizes,
  rate and estimated compressibility; a policy recommends a form
  (bulk+compressible → `COMPRESSED`, rapid small → `BATCHED`,
  chatty → `BINARY`, idle → `TEXT`) with dwell/cooldown hysteresis so
  the connection doesn't flap.
- **Negotiate** — two-phase: `morph-propose` encoded in the *current*
  form, peer replies `morph-accept`/`morph-reject`. The sender keeps
  using the old form until the accept arrives. Epoch increments per
  accepted morph; sequence numbers are continuous across morphs.
- **Safety** — never morph mid-message; a proposal arriving with a
  partial frame buffered is rejected (`partial-frame`) and the data
  still completes; either side may downgrade to `TEXT` at any boundary;
  desync / epoch mismatch / garbage falls back to `TEXT` loudly
  (counted, signalled, queued data re-encoded — not silently dropped).

## Quickstart

```python
from chameleon import Form
from chameleon.net import ChameleonServer, ChameleonClient

server = ChameleonServer()              # threaded TCP echo server
port = server.start()
client = ChameleonClient("127.0.0.1", port)
client.connect()
print(client.send(b"hello"))            # b'hello'  (TEXT form)
client.morph(Form.BINARY)               # negotiated mid-connection
print(client.send(b"world"))            # b'world'  (BINARY, epoch 1)
client.close(); server.stop()
```

CLI:

```sh
./bin/chameleon demo    # scripted session pair, morph log + byte totals
./bin/chameleon bench   # benchmark vs fixed-text / fixed-binary
./bin/chameleon serve --port 8765
```

## Benchmark

Seed 42, deterministic workloads, virtual time drives the morph policy.
Chameleon wire bytes count **everything** both directions, including TEXT
framing before the first morph and every negotiation control frame.
Reproduce: `python3 bench/benchmark.py` (writes `bench/results.json`).

| workload | fixed-text | fixed-binary | chameleon | morphs |
|---|---:|---:|---:|---:|
| mixed (chatty→bulk→rapid→idle→chatty, 290 msgs) | 250,104 B | 238,854 B | **40,145 B** | 5 |
| chatty (200 small) | 22,442 B | **14,862 B** | 15,237 B | 1 |
| bulk (50 × 2–8 KiB compressible) | 246,498 B | 244,468 B | **14,345 B** | 1 |

Honest reading: on mixed traffic morphing is ~6× fewer wire bytes than
either fixed form, because each phase gets the skin it wants
(text→binary→compressed→batched→text on idle→binary, 290/290 payloads
exact, 0 fallbacks). On pure chatty traffic **fixed-binary wins** by
375 B — there's nothing to exploit, so negotiation is pure overhead.
That result is reported as-is. Timings in `results.json` are localhost
wall-clock encode/decode only.

## Tests

```sh
python3 -m unittest discover -s tests -v   # 96 tests
```

Including morph-safety tests: split-at-every-byte decoding for all forms,
boundary-only morphs, partial-frame rejection, seq continuity, desync
fallback, no-flap hysteresis, and localhost TCP round-trips morphing
through every form mid-connection with exact payloads.

## Honest limits

Localhost research example, single implementation. Toy codecs (zlib);
policy thresholds are heuristics, not learned; batching trades latency
for bytes; compression has CRIME-like side channels (see SPEC security
section); no auth/encryption — `TEXT` fallback is debuggability, not
safety. Future work: learned policy, per-direction forms, morphing over
existing transports (WebSocket/HTTP upgrade), second implementation
against the spec.

MIT licence.
