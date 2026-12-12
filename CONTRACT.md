# Chameleon Protocol — Build Contract (binding)

GeltraxGT only (never touch Geltrax69). Python stdlib only. No backdating,
no farming. Real PRs/issues only. Owner confirmation (2026-12-12):
"I confirm you may go ahead in all ten connections-2 clones despite the
execution-risk check: write and run code, PRs, merge, benchmarks, deploy Pages"

Idea: a connection starts as plain HTTP-like text, observes its traffic,
negotiates itself into binary / compressed / batched forms mid-connection,
and morphs back to text when idle.

## Forms (skins)
- `TEXT`: HTTP-like, human-readable. e.g. `MSG 7 5\r\nhello\r\n` plus a
  `Kind:`/`Epoch:` header line. Highest overhead, best debuggability.
- `BINARY`: compact length-prefixed binary frame. Low per-message overhead.
- `COMPRESSED`: binary frame, payload zlib-compressed. Wins on bulk
  compressible payloads, loses on small/incompressible ones.
- `BATCHED`: several messages coalesced into one compressed frame.
  Wins on many small rapid messages; adds flush latency (bounded).

## Morph rules (safety invariants — must be tested)
1. Never morph mid-message: a morph takes effect only at a message
   boundary. Control messages are encoded in the *current* form; all bytes
   after the accepted morph boundary use the new form.
2. Two-phase negotiation: `morph-propose` (form, epoch+1) ->
   `morph-accept` / `morph-reject`. Sender must not use the new form
   before accept. Epoch increments on every accepted morph; sequence
   numbers are continuous across morphs (no reset, no gap, no dup).
3. If a partial message is buffered on receive, an incoming morph is
   deferred/rejected — never applied over a partial frame.
4. Downgrade path: either side may propose `TEXT` at any boundary;
   on desync / epoch mismatch / undecodable frame the session falls back
   to `TEXT` and records the fallback (never silently drops data).
5. Hysteresis: minimum dwell time + cooldown between morphs; idle
   timeout morphs back to `TEXT`. No flapping under oscillating load.

## Module ownership
- Slice A (issue #2): `chameleon/__init__.py`, `chameleon/forms.py`,
  `chameleon/observer.py`, `chameleon/session.py`, `chameleon/net.py`,
  `tests/test_forms.py`, `tests/test_session.py`, `tests/test_observer.py`.
- Slice B (issue #3): `chameleon/workloads.py`, `bench/benchmark.py`,
  `bin/chameleon`, `tests/test_benchmark.py`, `tests/test_cli.py`.
  Depends only on Slice A public API below.
- Slice C (issue #4): `SPEC.md`, `web/index.html`, `web/chameleon.css`,
  `web/chameleon.js`, `tests/test_web_contract.py`. Demo is a self-contained
  JS simulation mirroring the rules (labelled simulation, no external
  resources, loading state first, reduced-motion + keyboard support,
  status in words not colour alone).

## Slice A public API (exact)
```python
# chameleon/forms.py
class Form(Enum): TEXT; BINARY; COMPRESSED; BATCHED   # values "text" etc.
@dataclass(frozen=True)
class Message: seq: int; kind: str; payload: bytes; epoch: int = 0
    # kind: "data" | "control"; control payload is UTF-8 JSON
def encode_message(form: Form, msg: Message) -> bytes
    # BATCHED single message == batch of one; see encode_batch
def encode_batch(messages: list[Message]) -> bytes   # BATCHED frame
class FormDecoder:
    def __init__(self, form: Form)
    def feed(self, data: bytes) -> list[Message]  # incremental; partial
        # frames buffered; raises ValueError on undecodable/garbage frame
    @property
    def buffered(self) -> int   # bytes of incomplete frame held
    @property
    def form(self) -> Form
def overhead(form: Form, payload_len: int) -> int  # encoded-payload bytes
    # for a single data message (BATCHED: batch-of-one)

# chameleon/observer.py
@dataclass
class TrafficStats: messages: int; total_bytes: int; mean_size: float
    rate_per_s: float; compressible_ratio: float  # est. zlib ratio 0..1
    idle_s: float
class TrafficObserver:
    def __init__(self, window: int = 64)
    def record(self, payload: bytes, now: float) -> None
    def stats(self, now: float) -> TrafficStats
class MorphPolicy:
    def __init__(self, min_dwell_s=2.0, cooldown_s=1.0, idle_timeout_s=5.0,
                 bulk_min_bytes=1024, batch_min_rate=20.0,
                 compress_max_ratio=0.7)
    def recommend(self, current: Form, stats: TrafficStats,
                  now: float, last_morph_at: float) -> Form | None
    # None = stay. Deterministic. Idle -> TEXT; bulk+compressible ->
    # COMPRESSED; many small rapid -> BATCHED; small chatty -> BINARY;
    # respects dwell/cooldown (idle downgrade exempt from cooldown).
    def note_morph(self, now: float) -> None

# chameleon/session.py
class ChameleonSession:
    def __init__(self, role: str = "client", policy: MorphPolicy | None = None)
    form: Form            # current agreed form (starts TEXT)
    epoch: int            # starts 0
    morph_log: list[dict] # {from,to,epoch,reason,at_seq}
    bytes_by_form: dict[str, int]
    fallbacks: int
    def send_data(self, payload: bytes, now: float | None = None) -> bytes
        # encodes in current form (BATCHED: queues; see flush()).
        # Observer records payload; may auto-propose morph: proposal bytes
        # are returned *before* data bytes in the same return value.
    def flush(self) -> bytes        # emit queued BATCHED frame, else b""
    def propose_morph(self, form: Form, reason: str = "manual") -> bytes
    def idle_tick(self, now: float) -> bytes  # morph-to-TEXT bytes or b""
    def receive(self, data: bytes) -> list[Message]
        # data messages only; control handled internally (accept/reject/
        # fallback). Auto-accepts well-formed proposals at boundaries.
        # Outbound control replies queued: see take_outbound().
    def take_outbound(self) -> bytes  # queued control bytes (accepts etc.)
    def stats(self) -> dict  # form, epoch, morphs, fallbacks,
                             # bytes_by_form, sent, received

# chameleon/net.py
class ChameleonServer:  # threaded TCP echo server, one session per conn
    def __init__(self, host="127.0.0.1", port=0)
    def start(self) -> int   # returns bound port
    def stop(self) -> None
class ChameleonClient:
    def __init__(self, host: str, port: int)
    def connect(self) -> None
    def send(self, payload: bytes) -> bytes   # echo round-trip reply payload
    def close(self) -> None
    session: ChameleonSession
```

Control payloads (JSON, kind="control"):
`{"type":"morph-propose","form":"binary","epoch":1,"reason":"chatty"}`,
`{"type":"morph-accept","form":"binary","epoch":1}`,
`{"type":"morph-reject","form":"binary","epoch":1,"reason":"partial-frame"}`,
`{"type":"fallback","form":"text","epoch":N,"reason":"desync"}`.

## Slice B public API
```python
# chameleon/workloads.py
def mixed_workload(seed=42) -> list[tuple[float, bytes]]
    # (virtual_time_s, payload): phases = small chatty, bulk compressible,
    # many-small-rapid, idle gap, chatty again. Deterministic per seed.
def chatty_workload(seed=42, n=200) -> list[tuple[float, bytes]]
def bulk_workload(seed=42, n=50) -> list[tuple[float, bytes]]

# bench/benchmark.py
def run_benchmark(seed=42) -> dict
    # strategies fixed-text / fixed-binary / chameleon over mixed+chatty+bulk;
    # per strategy+workload: wire_bytes, messages, morphs, encode+decode
    # seconds (measured, localhost), mean_bytes_per_msg. Chameleon runs two
    # real ChameleonSessions wired back-to-back (no sockets needed) and
    # asserts every payload round-trips exactly, in order.
    # CLI: python3 bench/benchmark.py [--seed N] writes bench/results.json,
    # prints table.
```
`bin/chameleon demo|bench|serve [--port N]` exit 0/2/1 (2=usage error).
Demo: scripted in-process session pair printing morph log + byte totals.

## Verification bar
unittest discover green (incl. morph-safety tests); CI Python 3.10+3.12;
PRs merged only after green CI; fresh-clone tests; Pages live 200;
screenshots/GIF real captures; benchmark honest (state where fixed-binary
wins — e.g. pure chatty with no idle/bulk phases, morph overhead).

## Honest limits (state in README/SPEC)
Localhost, toy codecs (zlib only), no auth/encryption, no congestion
control, single implementation, morph policy thresholds are heuristics,
batching trades latency for bytes, TEXT fallback is debuggability not safety.
