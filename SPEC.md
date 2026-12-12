# Chameleon Protocol Specification

```text
Independent research specification                        December 2026
Category: Experimental
```

> **This is not an IETF document.** It is an RFC-style specification written
> for a single research implementation. It has not been reviewed, adopted, or
> standardised by the IETF or any other standards body, and it must not be
> cited as an Internet standard.

## Abstract

The Chameleon Protocol is a message-oriented connection protocol whose wire
encoding ("form", or "skin") changes during the life of one connection. A
connection starts in a human-readable, HTTP-like text form. Each endpoint
observes the size, rate, and compressibility of the traffic it sends, and the
endpoints negotiate — in band, at message boundaries, with a two-phase
propose/accept exchange — into a compact binary form for chatty traffic, a
compressed form for bulk compressible traffic, or a batched form for many
small rapid messages. When the connection goes idle, or when anything
desynchronises, it morphs back to readable text. Sequence numbers are
continuous across every morph: changing skin never loses, duplicates, or
reorders a message.

## 1. Introduction

No single wire encoding is right for every phase of a connection. Text is
debuggable but verbose; binary is compact but opaque; compression wins on
bulk and loses on small or incompressible payloads; batching amortises
per-message overhead at the cost of flush latency. Connections whose traffic
profile changes over time — a chatty handshake, a bulk transfer, a burst of
small updates, then silence — are forced to pick one compromise.

Chameleon instead treats the encoding as negotiable state. The design goals,
in order, are:

1. **Safety first.** A morph must never corrupt, drop, duplicate, or reorder
   data. Every rule in Section 7 exists to make morphing boring.
2. **Debuggability by default.** The connection starts, idles, and recovers
   in a form a human can read off the wire.
3. **Overhead matched to traffic.** Each form exists because it wins on a
   recognisable traffic shape, and the policy (Section 8) names that shape.
4. **Honesty about limits.** This is a localhost research toy (Section 11),
   not a production transport.

## 2. Terminology

The key words **MUST**, **MUST NOT**, **SHOULD**, and **MAY** in this
document are to be interpreted as described in RFC 2119. (That reference is
for the meaning of the key words only; this document itself is not an IETF
document.)

- **Form** (or **skin**): one of the four wire encodings: `TEXT`, `BINARY`,
  `COMPRESSED`, `BATCHED`. Form names on the wire are the lowercase strings
  `"text"`, `"binary"`, `"compressed"`, `"batched"`.
- **Message**: the unit of data. Every message has a sequence number
  (`seq`), a kind (`data` or `control`), a payload, and the epoch in which
  it was sent.
- **Epoch**: a counter that starts at 0 and increments by exactly one on
  every accepted morph. It names "which agreed form generation" a message
  belongs to.
- **Morph**: a negotiated change of the agreed form, effective at a message
  boundary.
- **Message boundary**: a point in the byte stream between two complete
  messages, where no partial frame is buffered in either direction.
- **Observer**: the component that measures recent traffic (message count,
  sizes, rate, estimated compressibility, idle time).
- **Policy**: the deterministic function that maps observer statistics plus
  the current form to a recommended form, or to "stay".
- **Fallback**: an unnegotiated return to `TEXT` after desync, epoch
  mismatch, or an undecodable frame. Fallback is recorded, never silent.

## 3. Overview

A connection is a single ordered byte stream (TCP in the reference
implementation) carrying messages in exactly one agreed form at a time. Both
directions share the agreed form and epoch; a morph changes the form for
both directions at the same boundary. (Per-direction forms would double the
negotiation state for little gain in a toy; see Section 11.)

```text
  TEXT ---- chatty small messages ----> BINARY
   ^                                      |
   |                                      | bulk compressible
   | idle / desync / manual downgrade     v
   +-------------------------------- COMPRESSED
   ^                                      |
   |                                      | many small rapid
   +-------------------------------- BATCHED
        (any form may propose TEXT at any boundary)
```

Every message, in every form, carries its `seq`, `kind`, and `epoch`, so a
receiver can always verify continuity regardless of the current skin.

## 4. Messages and Control Payloads

Data messages carry an opaque payload. Control messages carry a UTF-8 JSON
object as their payload, with one of these shapes:

```json
{"type": "morph-propose", "form": "binary", "epoch": 1, "reason": "chatty"}
{"type": "morph-accept",  "form": "binary", "epoch": 1}
{"type": "morph-reject",  "form": "binary", "epoch": 1, "reason": "partial-frame"}
{"type": "fallback",      "form": "text",   "epoch": 7, "reason": "desync"}
```

- `morph-propose`: the sender asks to switch to `form` at the next boundary.
  `epoch` is the proposed new epoch and MUST equal the current epoch + 1.
  `reason` is a short human-readable string (`"chatty"`, `"bulk"`,
  `"rapid"`, `"idle"`, `"manual"`, ...).
- `morph-accept`: the receiver agrees. `form` and `epoch` echo the proposal.
- `morph-reject`: the receiver declines, with a `reason` (for example
  `"partial-frame"` when a partial message is buffered, Section 7.3).
- `fallback`: the sender has desynchronised and is returning to `TEXT`
  unilaterally (Section 7.5). `epoch` is the sender's new epoch after the
  fallback.

Control messages are ordinary messages for sequencing purposes: they consume
sequence numbers and are encoded in the form that is current when they are
sent (Section 7.1).

## 5. Wire Forms

The layouts below describe the reference implementation's encodings. Where
this document and the reference implementation disagree on exact bytes, **the
reference implementation is authoritative**; this section fixes the semantic
content of each form (what fields exist and why), not a second, competing
byte-level standard. All multi-byte integers are unsigned big-endian.

### 5.1 TEXT

HTTP-like and human-readable. A start line, header lines, a blank line, then
the raw payload followed by a CRLF:

```text
MSG 7 5\r\n
Kind: data\r\n
Epoch: 0\r\n
\r\n
hello\r\n
```

That is: `MSG <seq> <payload-length>`, a `Kind:` header (`data` or
`control`), an `Epoch:` header, an empty line, exactly
`<payload-length>` payload bytes, and a terminating CRLF. The payload is
length-prefixed, so it MAY contain arbitrary bytes including CRLF; the
trailing CRLF is framing, not payload. TEXT has the highest per-message
overhead and the best debuggability: a captured stream can be read, diffed,
and hand-crafted with no tooling.

### 5.2 BINARY

A compact length-prefixed frame:

```text
 0                   1                   2                   3
 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|  Tag  | Kind  |             Epoch (u32)                       |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                       Seq (u32)                               |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                    Payload length (u32)                       |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                    Payload (length bytes) ...                 |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
```

`Tag` identifies the frame as a Chameleon binary-family frame; `Kind`
distinguishes data from control. Header overhead is fixed and small, which
is why BINARY wins on small chatty messages: it removes the text headers
without paying compression or batching costs.

### 5.3 COMPRESSED

The BINARY frame with the payload replaced by a zlib stream (RFC 1950
format, as produced by Python's `zlib` module), plus the original payload
length so the receiver can sanity-check and cap decompression:

```text
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|  Tag  | Kind  |             Epoch (u32)                       |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                       Seq (u32)                               |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|              Compressed length (u32)                          |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|              Original length (u32)                            |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|              zlib stream (compressed length bytes) ...        |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
```

COMPRESSED wins when payloads are large and compressible, and loses —
paying zlib framing and CPU for nothing — on small or incompressible
payloads. The policy therefore only recommends it above a size threshold
and below an estimated compression-ratio threshold (Section 8).

### 5.4 BATCHED

Several messages coalesced into one compressed frame. The outer frame is a
COMPRESSED-style frame whose decompressed body is a sequence of inner
records:

```text
Outer:  Tag | Kind=batch | Epoch (u32) | First seq (u32)
        | Compressed length (u32) | Count (u16)
        | zlib stream of inner records ...

Inner record (after decompression), repeated Count times:
        Seq (u32) | Kind (u8) | Payload length (u32) | Payload ...
```

A single message encoded as BATCHED is a batch of one. Batching amortises
the frame header and lets zlib exploit redundancy *between* small messages,
which is why it wins on many small rapid messages. The cost is flush
latency: a queued message waits until the batch is flushed, so the sender
MUST bound that wait (flush on a timer, on a size cap, and always before a
morph boundary). All messages in a batch belong to the same epoch; a batch
MUST NOT straddle a morph.

## 6. Morph Negotiation

Morphing is a two-phase negotiation, never a unilateral switch (except
fallback, Section 7.5):

1. The proposer sends `morph-propose` naming the target form and
   `epoch + 1`, encoded in the **current** form. It MUST NOT send any
   message in the new form yet.
2. The receiver, if it is at a clean message boundary and the proposed
   epoch is exactly its current epoch + 1, replies `morph-accept` (also in
   the current form) and switches its decoder to the new form for all bytes
   after the boundary. Otherwise it replies `morph-reject` with a reason
   and nothing changes.
3. On receiving `morph-accept`, the proposer switches its encoder (and its
   decoder, since the form is shared) to the new form. The epoch increments
   by one on both sides.

Either side may propose. If both sides propose simultaneously, each proposal
is judged on its own epoch: the first accepted morph increments the epoch,
which makes the other proposal stale (its epoch no longer equals current
epoch + 1), so it is rejected and may be re-proposed if still wanted. There
is no tie-breaker state to get wrong; the epoch is the arbiter.

## 7. Safety Invariants

These invariants are the protocol. An implementation that violates one is
not Chameleon, whatever its byte counts say. Each is covered by tests in the
reference implementation.

### 7.1 Never morph mid-message

A morph takes effect only at a message boundary. Control messages are
encoded in the current form; all bytes after the accepted morph boundary use
the new form, and no frame is ever split across two forms. A sender with a
queued BATCHED frame MUST flush it before the boundary.

### 7.2 Epoch and sequence continuity

The epoch increments by exactly one on every accepted morph and on every
fallback. Sequence numbers are continuous across morphs: no reset, no gap,
no duplication. A receiver that sees a sequence gap, a duplicate, or a
message whose epoch does not match the agreed epoch treats it as desync
(Section 7.5).

### 7.3 Partial frames defer or reject morphs

Decoders are incremental: a partial frame is buffered until the rest
arrives. If a partial message is buffered on receive, an incoming morph
proposal MUST be deferred or rejected (`morph-reject`, reason
`"partial-frame"`) — never applied over a partial frame, because the
buffered bytes were encoded in the old form and must be decoded as such.

### 7.4 Downgrade to TEXT is always available

Either side MAY propose `TEXT` at any message boundary, for any reason
(idle, debugging, suspicion, operator request). Downgrading needs no
justification and is exempt from the cooldown that limits other morphs
(Section 8), so the readable form is always reachable.

### 7.5 Desync falls back to TEXT, loudly

On desync, epoch mismatch, or an undecodable frame, the session falls back
to `TEXT`, increments the epoch, sends a `fallback` control message, and
records the fallback in its statistics and morph log. Fallback MUST NOT
silently drop data: messages already decoded are delivered, the failure is
counted and logged with its reason, and the stream continues in the form
both sides can re-synchronise on by eye if necessary. TEXT fallback is a
debuggability feature, not a security mechanism (Section 9).

### 7.6 No flapping

Minimum dwell time in each form plus a cooldown between morphs (Section 8)
bound the morph rate. Under oscillating load the connection settles instead
of oscillating with it; the idle downgrade to TEXT is the only exemption,
and it can only fire once per idle period.

## 8. Observer and Policy

Each endpoint observes the payloads it sends over a sliding window (the
reference implementation keeps the last 64): message count, total and mean
size, rate per second, an estimated zlib compression ratio (compressed size
divided by original size, 0..1), and idle time since the last message.

The policy is a deterministic function of the current form, those statistics,
and the time of the last morph. Reference thresholds (heuristics, not
constants of nature):

| Parameter            | Default | Meaning                                             |
|----------------------|---------|-----------------------------------------------------|
| `min_dwell_s`        | 2.0     | Minimum time in a form before morphing again.       |
| `cooldown_s`         | 1.0     | Minimum gap between accepted morphs.                |
| `idle_timeout_s`     | 5.0     | Idle time after which the form returns to `TEXT`.   |
| `bulk_min_bytes`     | 1024    | Mean size at/above which traffic counts as bulk.    |
| `batch_min_rate`     | 20.0    | Messages/second at/above which batching is considered. |
| `compress_max_ratio` | 0.7     | Estimated ratio at/below which compression pays.    |

Recommendation rules, in priority order:

1. **Idle** (`idle_s >= idle_timeout_s`) and current form is not `TEXT`:
   recommend `TEXT`. Exempt from cooldown.
2. Otherwise, if dwell or cooldown has not elapsed: recommend staying.
   This hysteresis is what stops flapping when traffic hovers near a
   threshold.
3. **Bulk and compressible** (mean size >= `bulk_min_bytes` and estimated
   ratio <= `compress_max_ratio`): recommend `COMPRESSED`.
4. **Many small rapid** (rate >= `batch_min_rate` and mean size below the
   bulk threshold): recommend `BATCHED`.
5. **Small chatty** (anything else with traffic flowing): recommend
   `BINARY` — unless already there, in which case stay.

A recommendation equal to the current form means "stay". The policy only
*recommends*; the negotiation in Section 6 decides. A rejected proposal
changes nothing and is not retried until the policy recommends again after
the cooldown.

## 9. Security Considerations

Chameleon provides **no authentication and no encryption**, in any form.
`TEXT` is readable by design; `BINARY`, `COMPRESSED`, and `BATCHED` are
merely compact, not confidential. Anyone who can observe the stream can
decode every form, and anyone who can inject bytes can speak the protocol.
Deployments needing confidentiality or integrity must run Chameleon inside
a secure channel (for example TLS) — at which point the TEXT form's
debuggability is available only at the endpoints, which is where it belongs.

Specific risks introduced or amplified by morphing:

- **Morph downgrade pressure.** A peer (or an injector) can repeatedly
  propose `TEXT` to force the connection into its most verbose, most
  readable form, or propose forms that maximise CPU (compression of
  incompressible data) or latency (batching). The dwell/cooldown limits
  bound the morph rate, and an endpoint MAY refuse proposals that arrive
  faster than its policy allows, but the protocol cannot distinguish a
  legitimate downgrade-for-debugging from a hostile one. Treat proposal
  rate as a resource to budget, like any other.
- **Compression side channels (CRIME-like).** Compressing data that mixes
  attacker-controlled bytes with secrets leaks information about the secret
  through compressed length — the classic CRIME/BREACH pattern. COMPRESSED
  and BATCHED both compress, and BATCHED additionally mixes *separate
  messages* into one compression context, widening the channel. Do not send
  secrets and attacker-influenced data over a morphing connection that may
  enter a compressing form; or disable those forms for such traffic.
- **Batching latency.** BATCHED deliberately delays messages until flush.
  That delay is bounded by the flush policy, but a peer that proposes
  BATCHED for latency-sensitive traffic can still add the full bound to
  every message. Latency-sensitive senders should refuse BATCHED or cap
  the flush interval aggressively.
- **Resource exhaustion via morph flapping.** Each morph costs control
  messages, decoder resets, and log entries. Without hysteresis, traffic
  oscillating near a threshold — or a peer proposing in a loop — turns that
  into a denial-of-service amplifier. The minimum dwell, cooldown, and
  idle-exemption-only-once rules (Sections 7.6, 8) exist for this reason;
  implementations MUST NOT remove them, and SHOULD also cap decompressed
  size (the COMPRESSED original-length field exists to be checked) against
  zip-bomb payloads.
- **Fallback is not safety.** Returning to TEXT on desync makes failures
  visible; it does not authenticate the peer, recover lost bytes, or prove
  the stream was not tampered with. A fallback event should be treated as
  a signal to investigate, not as self-healing.

## 10. IANA Considerations

None. This document is not an IETF document, requests no registrations, and
defines no port, media type, or code point in any registry.

## 11. Honest Limits

- **Localhost research toy.** The reference implementation is Python
  standard library only, tested over loopback. It has no congestion
  control, no flow control beyond TCP's, no retransmission logic of its
  own, and no wide-area testing.
- **Toy codecs.** Compression is zlib and nothing else; there is no
  dictionary negotiation, no streaming compression context across messages
  (except inside a batch), and no attempt to beat a real codec.
- **Single implementation.** There is exactly one implementation, so
  "interoperability" is untested by construction. The wire layouts in
  Section 5 describe that implementation; they have never survived contact
  with a second one.
- **Heuristic policy.** The thresholds in Section 8 are hand-picked
  heuristics. Fixed BINARY beats Chameleon on purely chatty traffic with no
  idle or bulk phases, because morphing itself costs bytes; the benchmark
  in the reference repository says so out loud.
- **Shared form for both directions.** Real traffic is often asymmetric
  (bulk down, chatty up); one agreed form is a compromise chosen for
  simplicity and safety.
- **Batching trades latency for bytes**, always. There is no free lunch,
  only a bounded one.

## 12. References

- RFC 1950, "ZLIB Compressed Data Format Specification".
- RFC 2119, "Key words for use in RFCs to Indicate Requirement Levels".
- The reference implementation in this repository (`chameleon/` package),
  which is authoritative for exact wire bytes.

---

*Chameleon Protocol: start readable, morph to fit the traffic, come back to
readable when idle — and never, ever morph mid-message.*
