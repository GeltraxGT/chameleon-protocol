"""Two-phase morph negotiation over a byte stream.

Invariants (CONTRACT.md morph rules):
1. Morphs take effect only at message boundaries; control messages are
   encoded in the current form, bytes after the accepted boundary use
   the new form.
2. ``morph-propose`` -> ``morph-accept``/``morph-reject``; the sender
   keeps using the old form until the accept arrives. Epoch increments
   on every accepted morph; sequence numbers never reset.
3. A proposal arriving with a partial frame buffered behind it is
   rejected (``partial-frame``), never applied over the partial frame.
4. Desync / epoch mismatch / undecodable frame -> fall back to TEXT,
   record it, queue a ``fallback`` control; decoded data is returned,
   never silently dropped.
5. Policy hysteresis (dwell/cooldown) + idle downgrade to TEXT.

Inbound frames are sniffed by form (TEXT ``MSG`` prefix / binary form
code), so old-form data already in flight when a proposal was sent,
and an accept followed by new-form data in the same chunk, both
decode correctly. The agreed form/epoch still gate every message.
"""
from __future__ import annotations

import json
import time

from .forms import Form, FormDecoder, Message, encode_batch, encode_message, sniff_form
from .observer import MorphPolicy, TrafficObserver

_BATCH_MAX_MESSAGES = 16
_BATCH_MAX_BYTES = 8 * 1024


class ChameleonSession:
    def __init__(self, role: str = "client", policy: MorphPolicy | None = None):
        self.role = role
        self.policy = policy if policy is not None else MorphPolicy()
        self.form = Form.TEXT
        self.epoch = 0
        self.morph_log: list[dict] = []
        self.bytes_by_form: dict[str, int] = {f.value: 0 for f in Form}
        self.fallbacks = 0
        self._observer = TrafficObserver(window=16)
        self._next_seq = 1
        self._last_received_seq: int | None = None
        self._pending: dict | None = None  # {form, epoch, reason}
        self._queue: list[bytes] = []      # BATCHED payloads awaiting flush
        # (seq assigned at emission so controls never overtake queued data)
        self._queue_bytes = 0
        self._outbound = bytearray()       # queued control bytes
        self._inbound = bytearray()        # undecoded received bytes
        self._sent = 0
        self._received = 0
        self._now: float | None = None     # last clock seen (virtual or real)
        self._last_morph_at: float | None = None
        self._last_activity: float | None = None

    # -- helpers ---------------------------------------------------------
    def _clock(self, now: float | None) -> float:
        if now is not None:
            self._now = now
            return now
        if self._now is not None:
            return self._now
        return time.monotonic()

    def _emit(self, form: Form, data: bytes) -> bytes:
        self.bytes_by_form[form.value] += len(data)
        return data

    def _queue_outbound(self, form: Form, data: bytes) -> None:
        self.bytes_by_form[form.value] += len(data)
        self._outbound += data

    def _control(self, payload: dict, form: Form, epoch: int) -> bytes:
        msg = Message(seq=self._next_seq, kind="control",
                      payload=json.dumps(payload, separators=(",", ":")).encode(),
                      epoch=epoch)
        self._next_seq += 1
        return encode_message(form, msg)

    def _switch(self, new_form: Form, new_epoch: int, reason: str,
                now: float) -> None:
        old = self.form
        self.form = new_form
        self.epoch = new_epoch
        self._pending = None
        self._last_morph_at = now
        self._last_activity = now
        self.policy.note_morph(now)
        self.morph_log.append({
            "from": old.value, "to": new_form.value, "epoch": new_epoch,
            "reason": reason, "at_seq": self._next_seq,
        })
        # Queued (never emitted) batched data is re-encoded in the new
        # form so it is not stranded in the old form after the boundary.
        if self._queue:
            payloads, self._queue = self._queue, []
            self._queue_bytes = 0
            msgs = [Message(seq=self._next_seq + i, kind="data",
                            payload=p, epoch=new_epoch)
                    for i, p in enumerate(payloads)]
            self._next_seq += len(msgs)
            if new_form is Form.BATCHED:
                data = encode_batch(msgs)
            else:
                data = b"".join(encode_message(new_form, m) for m in msgs)
            self._queue_outbound(new_form, data)

    # -- sending ---------------------------------------------------------
    def send_data(self, payload: bytes, now: float | None = None) -> bytes:
        now = self._clock(now)
        self._last_activity = now
        idle_before = self._observer.stats(now).idle_s
        self._observer.record(payload, now)
        out = bytearray(self.take_outbound())  # older queued bytes first
        # Observer-driven auto-propose: proposal bytes precede the data,
        # which is still encoded in the OLD form (two-phase rule).
        if self._pending is None:
            last = self._last_morph_at if self._last_morph_at is not None else float("-inf")
            stats = self._observer.stats(now)
            stats.idle_s = max(stats.idle_s, idle_before)
            desired = self.policy.recommend(self.form, stats, now, last)
            if desired is not None:
                out += self.propose_morph(desired, reason="policy")
        self._sent += 1
        if self.form is Form.BATCHED:
            self._queue.append(payload)
            self._queue_bytes += len(payload)
            if (len(self._queue) >= _BATCH_MAX_MESSAGES
                    or self._queue_bytes >= _BATCH_MAX_BYTES):
                out += self.flush()
            return bytes(out)
        msg = Message(seq=self._next_seq, kind="data", payload=payload,
                      epoch=self.epoch)
        self._next_seq += 1
        out += self._emit(self.form, encode_message(self.form, msg))
        return bytes(out)

    def flush(self) -> bytes:
        """Emit the queued BATCHED frame, else b""."""
        if not self._queue:
            return b""
        payloads, self._queue = self._queue, []
        self._queue_bytes = 0
        msgs = [Message(seq=self._next_seq + i, kind="data", payload=p,
                        epoch=self.epoch) for i, p in enumerate(payloads)]
        self._next_seq += len(msgs)
        return self._emit(Form.BATCHED, encode_batch(msgs))

    def propose_morph(self, form: Form, reason: str = "manual") -> bytes:
        if form is self.form or self._pending is not None:
            return b""
        out = bytearray(self.take_outbound())
        if self._queue:  # flush old-form batch before the boundary
            out += self.flush()
        epoch = self.epoch + 1
        self._pending = {"form": form, "epoch": epoch, "reason": reason}
        out += self._emit(self.form, self._control(
            {"type": "morph-propose", "form": form.value,
             "epoch": epoch, "reason": reason}, self.form, self.epoch))
        return bytes(out)

    def idle_tick(self, now: float) -> bytes:
        """Morph-to-TEXT proposal bytes if idle past the timeout, else b""."""
        self._now = now
        if self.form is Form.TEXT or self._pending is not None:
            return b""
        last = self._last_activity
        if last is None or now - last < self.policy.idle_timeout_s:
            return b""
        return self.propose_morph(Form.TEXT, reason="idle")

    def take_outbound(self) -> bytes:
        out = bytes(self._outbound)
        self._outbound.clear()
        return out

    # -- receiving -------------------------------------------------------
    def receive(self, data: bytes) -> list[Message]:
        now = self._clock(None)
        self._inbound += data
        delivered: list[Message] = []
        while self._inbound:
            try:
                form = sniff_form(bytes(self._inbound))
            except ValueError:
                self._fallback("desync", now)
                self._inbound.clear()
                break
            if form is None:
                break  # too few bytes to tell; wait for more
            decoder = FormDecoder(form)
            decoder.append(bytes(self._inbound))
            try:
                messages = decoder.pop_frame()
            except ValueError:
                self._fallback("desync", now)
                self._inbound.clear()
                break
            if messages is None:
                break  # partial frame; buffered until the rest arrives
            self._inbound = bytearray(decoder.leftover())
            for msg in messages:
                self._handle(msg, now, delivered)
        return delivered

    @property
    def buffered(self) -> int:
        """Bytes of incomplete inbound frame held."""
        return len(self._inbound)

    def _handle(self, msg: Message, now: float, delivered: list[Message]) -> None:
        # Sequence continuity (reset baseline after a fallback resync).
        if (self._last_received_seq is not None
                and msg.seq != self._last_received_seq + 1):
            self._fallback("seq-gap", now)
        self._last_received_seq = msg.seq
        if msg.kind == "data":
            if msg.epoch != self.epoch and self._pending is None:
                # Data from another epoch with no morph in flight: desync.
                # (During a pending morph, in-flight old-epoch data and
                # post-accept new-epoch data are both legitimate.)
                if msg.epoch > self.epoch:
                    self._fallback("epoch-mismatch", now)
            self._received += 1
            self._last_activity = now
            delivered.append(msg)
            return
        try:
            control = json.loads(msg.payload.decode("utf-8"))
            ctype = control["type"]
        except (ValueError, KeyError, UnicodeDecodeError):
            self._fallback("bad-control", now)
            return
        if ctype == "morph-propose":
            self._on_propose(control, now)
        elif ctype == "morph-accept":
            self._on_accept(control, now)
        elif ctype == "morph-reject":
            if self._pending and control.get("epoch") == self._pending["epoch"]:
                self._pending = None
        elif ctype == "fallback":
            self._on_fallback(control, now)
        else:
            self._fallback("bad-control", now)

    def _on_propose(self, control: dict, now: float) -> None:
        try:
            new_form = Form(control["form"])
            epoch = int(control["epoch"])
        except (KeyError, ValueError, TypeError):
            self._fallback("bad-control", now)
            return
        reason = str(control.get("reason", "peer"))
        if epoch != self.epoch + 1:
            self._queue_outbound(self.form, self._control(
                {"type": "morph-reject", "form": new_form.value,
                 "epoch": epoch, "reason": "epoch-mismatch"},
                self.form, self.epoch))
            self._fallback("epoch-mismatch", now)
            return
        if self._pending is not None:
            # Simultaneous proposals: reject the peer's; ours stands.
            self._queue_outbound(self.form, self._control(
                {"type": "morph-reject", "form": new_form.value,
                 "epoch": epoch, "reason": "morph-in-flight"},
                self.form, self.epoch))
            return
        if self._inbound and self._has_partial_frame():
            # Never apply a morph over a partial frame.
            self._queue_outbound(self.form, self._control(
                {"type": "morph-reject", "form": new_form.value,
                 "epoch": epoch, "reason": "partial-frame"},
                self.form, self.epoch))
            return
        # Accept in the OLD form, then switch for subsequent bytes.
        self._queue_outbound(self.form, self._control(
            {"type": "morph-accept", "form": new_form.value, "epoch": epoch},
            self.form, self.epoch))
        self._switch(new_form, epoch, reason, now)

    def _has_partial_frame(self) -> bool:
        try:
            form = sniff_form(bytes(self._inbound))
        except ValueError:
            return False
        if form is None:
            return True
        decoder = FormDecoder(form)
        decoder.append(bytes(self._inbound))
        try:
            return decoder.pop_frame() is None
        except ValueError:
            return False

    def _on_accept(self, control: dict, now: float) -> None:
        if self._pending is None:
            return  # stale accept; nothing in flight
        try:
            new_form = Form(control["form"])
            epoch = int(control["epoch"])
        except (KeyError, ValueError, TypeError):
            self._fallback("bad-control", now)
            return
        if epoch != self._pending["epoch"] or new_form is not self._pending["form"]:
            self._fallback("epoch-mismatch", now)
            return
        self._switch(new_form, epoch, self._pending["reason"], now)

    def _on_fallback(self, control: dict, now: float) -> None:
        try:
            epoch = int(control["epoch"])
        except (KeyError, ValueError, TypeError):
            epoch = self.epoch + 1
        self.fallbacks += 1
        self._last_received_seq = None  # resync baseline
        if self.form is not Form.TEXT or epoch != self.epoch or self._pending:
            self._switch(Form.TEXT, epoch, "fallback", now)
        else:
            self._pending = None

    def _fallback(self, reason: str, now: float) -> None:
        """Fall back to TEXT, record it, queue the fallback control."""
        self.fallbacks += 1
        self._last_received_seq = None
        new_epoch = self.epoch + 1
        # Fallback control (TEXT) first, then switch, which re-encodes
        # any queued data as TEXT after it with fresh sequence numbers.
        self._queue_outbound(Form.TEXT, self._control(
            {"type": "fallback", "form": "text", "epoch": new_epoch,
             "reason": reason}, Form.TEXT, new_epoch))
        self._switch(Form.TEXT, new_epoch, f"fallback:{reason}", now)

    def stats(self) -> dict:
        return {
            "form": self.form.value,
            "epoch": self.epoch,
            "morphs": len(self.morph_log),
            "fallbacks": self.fallbacks,
            "bytes_by_form": dict(self.bytes_by_form),
            "sent": self._sent,
            "received": self._received,
        }
