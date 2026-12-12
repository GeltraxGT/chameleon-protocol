import unittest

from chameleon.forms import (Form, FormDecoder, Message, encode_batch,
                             encode_message, overhead)

PAYLOADS = [b"", b"hello", b"\x00\xff\r\nbinary\x00payload\r\n",
            b"x" * 5000, bytes(range(256)) * 4]


class RoundTripTest(unittest.TestCase):
    def test_each_form_round_trips(self):
        for form in Form:
            for payload in PAYLOADS:
                msg = Message(seq=7, kind="data", payload=payload, epoch=3)
                out = FormDecoder(form).feed(encode_message(form, msg))
                self.assertEqual(out, [msg], (form, len(payload)))

    def test_control_round_trip(self):
        msg = Message(seq=1, kind="control",
                      payload=b'{"type":"morph-propose","form":"binary","epoch":1}')
        for form in Form:
            self.assertEqual(
                FormDecoder(form).feed(encode_message(form, msg)), [msg])

    def test_text_is_human_readable(self):
        wire = encode_message(Form.TEXT, Message(seq=7, kind="data",
                                                 payload=b"hello", epoch=2))
        self.assertTrue(wire.startswith(b"MSG 7 5\r\n"))
        self.assertIn(b"Kind: data\r\n", wire)
        self.assertIn(b"Epoch: 2\r\n", wire)
        self.assertIn(b"Seq: 7\r\n", wire)
        self.assertIn(b"Length: 5\r\n", wire)
        self.assertTrue(wire.endswith(b"hello\r\n"))

    def test_batch_of_many_and_of_one(self):
        msgs = [Message(seq=i, kind="data", payload=b"p%d" % i, epoch=1)
                for i in range(1, 6)]
        self.assertEqual(FormDecoder(Form.BATCHED).feed(encode_batch(msgs)),
                         msgs)
        one = encode_message(Form.BATCHED, msgs[0])
        self.assertEqual(FormDecoder(Form.BATCHED).feed(one), [msgs[0]])

    def test_multiple_frames_one_feed(self):
        msgs = [Message(seq=i, kind="data", payload=b"m%d" % i)
                for i in range(3)]
        for form in (Form.TEXT, Form.BINARY, Form.COMPRESSED):
            wire = b"".join(encode_message(form, m) for m in msgs)
            self.assertEqual(FormDecoder(form).feed(wire), msgs)


class IncrementalTest(unittest.TestCase):
    def test_split_at_every_byte_boundary(self):
        msg = Message(seq=42, kind="data", payload=b"split me \x00\r\n please",
                      epoch=1)
        for form in Form:
            wire = encode_message(form, msg)
            for cut in range(len(wire) + 1):
                dec = FormDecoder(form)
                out = dec.feed(wire[:cut]) + dec.feed(wire[cut:])
                self.assertEqual(out, [msg], (form, cut))
                self.assertEqual(dec.buffered, 0)

    def test_byte_by_byte_and_buffered(self):
        msg = Message(seq=1, kind="data", payload=b"hello world")
        for form in Form:
            wire = encode_message(form, msg)
            dec = FormDecoder(form)
            out = []
            for i, byte in enumerate(wire):
                out += dec.feed(bytes([byte]))
                if i < len(wire) - 1:
                    self.assertEqual(out, [])
                    self.assertEqual(dec.buffered, i + 1)
            self.assertEqual(out, [msg])
            self.assertEqual(dec.form, form)

    def test_partial_then_rest_of_next_frame(self):
        a = Message(seq=1, kind="data", payload=b"first")
        b = Message(seq=2, kind="data", payload=b"second")
        wire = encode_message(Form.BINARY, a) + encode_message(Form.BINARY, b)
        dec = FormDecoder(Form.BINARY)
        self.assertEqual(dec.feed(wire[:-3]), [a])
        self.assertGreater(dec.buffered, 0)
        self.assertEqual(dec.feed(wire[-3:]), [b])


class GarbageTest(unittest.TestCase):
    def test_garbage_raises_each_form(self):
        for form in Form:
            with self.assertRaises(ValueError, msg=str(form)):
                FormDecoder(form).feed(b"\x00\xffnot a frame at all")

    def test_wrong_form_frame_raises(self):
        wire = encode_message(Form.BINARY, Message(seq=1, kind="data",
                                                   payload=b"x"))
        with self.assertRaises(ValueError):
            FormDecoder(Form.COMPRESSED).feed(wire)
        with self.assertRaises(ValueError):
            FormDecoder(Form.TEXT).feed(wire)

    def test_corrupt_compressed_payload_raises(self):
        wire = bytearray(encode_message(
            Form.COMPRESSED, Message(seq=1, kind="data", payload=b"y" * 100)))
        wire[-1] ^= 0xFF
        wire[-5] ^= 0xFF
        with self.assertRaises(ValueError):
            FormDecoder(Form.COMPRESSED).feed(bytes(wire))

    def test_bad_kind_rejected_on_encode(self):
        with self.assertRaises(ValueError):
            encode_message(Form.BINARY, Message(seq=1, kind="weird",
                                                payload=b"x"))


class OverheadTest(unittest.TestCase):
    def test_binary_beats_text(self):
        self.assertLess(overhead(Form.BINARY, 10), overhead(Form.TEXT, 10))

    def test_compressed_wins_on_bulk(self):
        self.assertLess(overhead(Form.COMPRESSED, 5000), 0)

    def test_overhead_matches_encoding(self):
        for form in Form:
            wire = encode_message(form, Message(seq=0, kind="data",
                                                payload=b"x" * 100))
            self.assertEqual(overhead(form, 100), len(wire) - 100)


if __name__ == "__main__":
    unittest.main()
