"""Wire forms (skins) for the Chameleon protocol.

TEXT: HTTP-like, human-readable, length-prefixed (binary-safe payloads)::

    MSG <seq> <length>\\r\\n
    Kind: data\\r\\n
    Epoch: 0\\r\\n
    Seq: <seq>\\r\\n
    Length: <length>\\r\\n
    \\r\\n
    <payload bytes>\\r\\n

BINARY: compact frame ``CH`` magic, version, form code, kind code,
epoch (u32), seq (u64), payload length (u32), then payload.
COMPRESSED: same header (form code differs), payload zlib-compressed.
BATCHED: same header, payload is zlib(count u16 + sub-messages), each
sub-message being kind code, epoch u32, seq u64, length u32, payload.

The form code in the binary header lets a session sniff the form of
each incoming frame, which is what makes mid-buffer morph boundaries
(and in-flight old-form data after a proposal) decodable.
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from enum import Enum

_MAX_PAYLOAD = 16 * 1024 * 1024
_MAGIC = b"CH"
_VERSION = 1
_HEADER = struct.Struct(">2sBBB IQI".replace(" ", ""))  # magic,ver,form,kind,epoch,seq,len
_SUB = struct.Struct(">BIQI")  # kind, epoch, seq, len
_KIND_CODE = {"data": 0, "control": 1}
_CODE_KIND = {v: k for k, v in _KIND_CODE.items()}


class Form(Enum):
    TEXT = "text"
    BINARY = "binary"
    COMPRESSED = "compressed"
    BATCHED = "batched"


_FORM_CODE = {Form.BINARY: 1, Form.COMPRESSED: 2, Form.BATCHED: 3}
_CODE_FORM = {v: k for k, v in _FORM_CODE.items()}


@dataclass(frozen=True)
class Message:
    seq: int
    kind: str  # "data" | "control"
    payload: bytes
    epoch: int = 0


def _check(msg: Message) -> None:
    if msg.kind not in _KIND_CODE:
        raise ValueError(f"unknown message kind {msg.kind!r}")
    if msg.seq < 0 or msg.epoch < 0:
        raise ValueError("seq/epoch must be non-negative")


def encode_message(form: Form, msg: Message) -> bytes:
    """Encode one message. BATCHED single message == batch of one."""
    _check(msg)
    if form is Form.BATCHED:
        return encode_batch([msg])
    if form is Form.TEXT:
        head = (
            f"MSG {msg.seq} {len(msg.payload)}\r\n"
            f"Kind: {msg.kind}\r\n"
            f"Epoch: {msg.epoch}\r\n"
            f"Seq: {msg.seq}\r\n"
            f"Length: {len(msg.payload)}\r\n"
            f"\r\n"
        ).encode("ascii")
        return head + msg.payload + b"\r\n"
    payload = zlib.compress(msg.payload) if form is Form.COMPRESSED else msg.payload
    header = _HEADER.pack(
        _MAGIC, _VERSION, _FORM_CODE[form], _KIND_CODE[msg.kind],
        msg.epoch, msg.seq, len(payload),
    )
    return header + payload


def encode_batch(messages: list[Message]) -> bytes:
    """Encode several messages as one BATCHED (compressed) frame."""
    if not messages:
        raise ValueError("cannot encode an empty batch")
    for m in messages:
        _check(m)
    inner = [struct.pack(">H", len(messages))]
    for m in messages:
        inner.append(_SUB.pack(_KIND_CODE[m.kind], m.epoch, m.seq, len(m.payload)))
        inner.append(m.payload)
    payload = zlib.compress(b"".join(inner))
    first = messages[0]
    header = _HEADER.pack(
        _MAGIC, _VERSION, _FORM_CODE[Form.BATCHED], _KIND_CODE[first.kind],
        first.epoch, first.seq, len(payload),
    )
    return header + payload


def overhead(form: Form, payload_len: int) -> int:
    """Encoded-minus-payload bytes for a single data message."""
    probe = Message(seq=0, kind="data", payload=b"x" * payload_len)
    return len(encode_message(form, probe)) - payload_len


def sniff_form(buffer: bytes) -> Form | None:
    """Form of the frame at the head of buffer, None if undecidable yet.

    Raises ValueError on bytes that cannot start any frame.
    """
    if not buffer:
        return None
    if buffer[:1] == b"M":
        if len(buffer) < 4:
            if b"MSG ".startswith(buffer):
                return None
            raise ValueError("garbage frame prefix")
        if buffer[:4] != b"MSG ":
            raise ValueError("garbage frame prefix")
        return Form.TEXT
    if buffer[:1] == b"C":
        if len(buffer) < 4:
            if _MAGIC.startswith(buffer[:2]) and (len(buffer) < 3 or buffer[2] == _VERSION):
                return None
            raise ValueError("garbage frame prefix")
        if buffer[:2] != _MAGIC or buffer[2] != _VERSION:
            raise ValueError("garbage frame prefix")
        form = _CODE_FORM.get(buffer[3])
        if form is None:
            raise ValueError("unknown form code")
        return form
    raise ValueError("garbage frame prefix")


class FormDecoder:
    """Incremental decoder for one form. Partial frames are buffered."""

    def __init__(self, form: Form):
        self._form = form
        self._buffer = bytearray()

    @property
    def form(self) -> Form:
        return self._form

    @property
    def buffered(self) -> int:
        return len(self._buffer)

    # -- internal helpers used by the session layer ---------------------
    def append(self, data: bytes) -> None:
        self._buffer += data

    def leftover(self) -> bytes:
        """Remove and return all buffered (unconsumed) bytes."""
        out = bytes(self._buffer)
        self._buffer.clear()
        return out

    def reset(self, form: Form) -> None:
        self._form = form
        self._buffer.clear()

    def pop_frame(self) -> list[Message] | None:
        """Parse one frame from the buffer.

        Returns its messages (several for BATCHED), or None if the
        buffered bytes are an incomplete frame. Raises ValueError on
        garbage/undecodable frames.
        """
        if self._form is Form.TEXT:
            return self._pop_text()
        return self._pop_binary()

    def feed(self, data: bytes) -> list[Message]:
        self.append(data)
        out: list[Message] = []
        while True:
            msgs = self.pop_frame()
            if msgs is None:
                return out
            out.extend(msgs)

    # -- TEXT -----------------------------------------------------------
    def _pop_text(self) -> list[Message] | None:
        buf = bytes(self._buffer)
        if not buf:
            return None
        # Validate the prefix as soon as enough bytes exist.
        if len(buf) < 4:
            if b"MSG ".startswith(buf):
                return None
            raise ValueError("garbage text frame")
        if buf[:4] != b"MSG ":
            raise ValueError("garbage text frame")
        head_end = buf.find(b"\r\n\r\n")
        if head_end == -1:
            # A complete first line can already be validated.
            line_end = buf.find(b"\r\n")
            if line_end != -1:
                self._parse_text_head(buf[:line_end], [])
            if len(buf) > 4096:
                raise ValueError("text header too large")
            return None
        lines = buf[:head_end].split(b"\r\n")
        seq, length, kind, epoch = self._parse_text_head(lines[0], lines[1:])
        total = head_end + 4 + length + 2
        if len(buf) < total:
            return None
        payload = buf[head_end + 4: head_end + 4 + length]
        if buf[head_end + 4 + length: total] != b"\r\n":
            raise ValueError("text frame missing trailing CRLF")
        del self._buffer[:total]
        return [Message(seq=seq, kind=kind, payload=payload, epoch=epoch)]

    @staticmethod
    def _parse_text_head(first: bytes, header_lines: list[bytes]):
        try:
            parts = first.decode("ascii").split(" ")
            if len(parts) != 3 or parts[0] != "MSG":
                raise ValueError("bad MSG line")
            seq, length = int(parts[1]), int(parts[2])
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"bad MSG line: {first!r}") from exc
        if seq < 0 or length < 0 or length > _MAX_PAYLOAD:
            raise ValueError("bad seq/length in MSG line")
        kind, epoch = "data", 0
        seen = {}
        for line in header_lines:
            try:
                name, _, value = line.decode("ascii").partition(":")
            except UnicodeDecodeError as exc:
                raise ValueError("bad header line") from exc
            seen[name.strip().lower()] = value.strip()
        if header_lines:
            try:
                kind = seen["kind"]
                epoch = int(seen["epoch"])
                if int(seen["seq"]) != seq or int(seen["length"]) != length:
                    raise ValueError("header/MSG line mismatch")
            except (KeyError, ValueError) as exc:
                raise ValueError("bad text headers") from exc
            if kind not in _KIND_CODE or epoch < 0:
                raise ValueError("bad kind/epoch header")
        return seq, length, kind, epoch

    # -- BINARY / COMPRESSED / BATCHED ----------------------------------
    def _pop_binary(self) -> list[Message] | None:
        buf = bytes(self._buffer)
        if len(buf) < _HEADER.size:
            # Validate what we have so garbage fails fast.
            if buf:
                sniff_form(buf)
                if len(buf) >= 4 and _CODE_FORM.get(buf[3]) is not self._form:
                    raise ValueError("frame form does not match decoder form")
            return None
        magic, version, form_code, kind_code, epoch, seq, length = _HEADER.unpack(
            buf[:_HEADER.size]
        )
        if magic != _MAGIC or version != _VERSION:
            raise ValueError("bad binary magic/version")
        if _CODE_FORM.get(form_code) is not self._form:
            raise ValueError("frame form does not match decoder form")
        if kind_code not in _CODE_KIND:
            raise ValueError("bad kind code")
        if length > _MAX_PAYLOAD:
            raise ValueError("frame length too large")
        total = _HEADER.size + length
        if len(buf) < total:
            return None
        payload = buf[_HEADER.size:total]
        del self._buffer[:total]
        if self._form is Form.BINARY:
            return [Message(seq=seq, kind=_CODE_KIND[kind_code],
                            payload=payload, epoch=epoch)]
        try:
            raw = zlib.decompress(payload)
        except zlib.error as exc:
            raise ValueError("undecodable compressed payload") from exc
        if self._form is Form.COMPRESSED:
            return [Message(seq=seq, kind=_CODE_KIND[kind_code],
                            payload=raw, epoch=epoch)]
        return self._parse_batch(raw)

    @staticmethod
    def _parse_batch(raw: bytes) -> list[Message]:
        if len(raw) < 2:
            raise ValueError("batch too short")
        (count,) = struct.unpack(">H", raw[:2])
        if count == 0:
            raise ValueError("empty batch")
        offset = 2
        out = []
        for _ in range(count):
            if offset + _SUB.size > len(raw):
                raise ValueError("truncated batch sub-message")
            kind_code, epoch, seq, length = _SUB.unpack(raw[offset:offset + _SUB.size])
            offset += _SUB.size
            if kind_code not in _CODE_KIND or length > _MAX_PAYLOAD:
                raise ValueError("bad batch sub-message")
            if offset + length > len(raw):
                raise ValueError("truncated batch payload")
            out.append(Message(seq=seq, kind=_CODE_KIND[kind_code],
                               payload=raw[offset:offset + length], epoch=epoch))
            offset += length
        if offset != len(raw):
            raise ValueError("trailing bytes in batch")
        return out
