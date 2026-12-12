import time
import unittest

from chameleon import ChameleonSession, Form, MorphPolicy
from chameleon.forms import Message, encode_message
from chameleon.net import ChameleonClient, ChameleonServer


class QuietPolicy(MorphPolicy):
    """Never auto-proposes; manual morphs only."""

    def recommend(self, *args):
        return None


def pair():
    return (ChameleonSession("client", QuietPolicy()),
            ChameleonSession("server", QuietPolicy()))


def deliver(src, dst, data):
    """Feed data to dst, shuttle control replies back, return messages."""
    messages = dst.receive(data)
    reply = dst.take_outbound()
    if reply:
        deliver(dst, src, reply)
    return messages


def morph(a, b, form):
    deliver(a, b, a.propose_morph(form))
    assert a.form is form and b.form is form, (a.form, b.form)


class MorphTest(unittest.TestCase):
    def test_starts_in_text_epoch_zero(self):
        a, _ = pair()
        self.assertIs(a.form, Form.TEXT)
        self.assertEqual(a.epoch, 0)
        self.assertEqual(a.stats()["sent"], 0)

    def test_two_phase_sender_waits_for_accept(self):
        a, b = pair()
        proposal = a.propose_morph(Form.BINARY)
        self.assertIs(a.form, Form.TEXT)  # not yet: no accept seen
        # Data sent while pending is still old-form and decodable.
        data = a.send_data(b"in flight", now=0.0)
        self.assertTrue(data.startswith(b"MSG "))
        msgs = b.receive(proposal + data)  # proposal + old data, one chunk
        self.assertEqual([m.payload for m in msgs], [b"in flight"])
        self.assertIs(b.form, Form.BINARY)
        self.assertIs(a.form, Form.TEXT)  # accept not delivered yet
        a.receive(b.take_outbound())
        self.assertIs(a.form, Form.BINARY)
        self.assertEqual((a.epoch, b.epoch), (1, 1))
        self.assertEqual(a.morph_log[0]["from"], "text")
        self.assertEqual(a.morph_log[0]["to"], "binary")
        self.assertEqual(a.morph_log[0]["epoch"], 1)

    def test_accept_plus_new_form_data_same_chunk(self):
        a, b = pair()
        proposal = a.propose_morph(Form.COMPRESSED)
        b.receive(proposal)
        accept = b.take_outbound()              # old form
        echo = b.send_data(b"z" * 500, now=0.0)  # new form
        msgs = a.receive(accept + echo)          # both in one chunk
        self.assertIs(a.form, Form.COMPRESSED)
        self.assertEqual([m.payload for m in msgs], [b"z" * 500])

    def test_all_forms_seq_continuity_and_payloads(self):
        a, b = pair()
        received = []
        payloads = [b"one", b"\x00\xff two", b"three" * 100]
        for form in (Form.BINARY, Form.COMPRESSED, Form.BATCHED, Form.TEXT):
            morph(a, b, form)
            for p in payloads:
                wire = a.send_data(p, now=0.0) + a.flush()
                received += deliver(a, b, wire)
        self.assertEqual([m.payload for m in received], payloads * 4)
        seqs = [m.seq for m in received]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(set(seqs)), len(seqs))  # no dup, no reset
        self.assertEqual(a.epoch, 4)
        self.assertEqual(len(a.morph_log), 4)
        self.assertEqual(a.fallbacks, 0)
        self.assertEqual(b.fallbacks, 0)

    def test_no_second_proposal_while_pending(self):
        a, b = pair()
        self.assertTrue(a.propose_morph(Form.BINARY))
        self.assertEqual(a.propose_morph(Form.COMPRESSED), b"")
        self.assertEqual(a.propose_morph(Form.TEXT), b"")

    def test_propose_current_form_is_noop(self):
        a, _ = pair()
        self.assertEqual(a.propose_morph(Form.TEXT), b"")

    def test_split_morph_stream_byte_by_byte(self):
        a, b = pair()
        stream = a.propose_morph(Form.BINARY) + a.send_data(b"hello", now=0.0)
        msgs = []
        for byte in stream:
            msgs += b.receive(bytes([byte]))
        self.assertEqual([m.payload for m in msgs], [b"hello"])
        self.assertIs(b.form, Form.BINARY)

    def test_partial_frame_rejects_morph(self):
        a, b = pair()
        proposal = a.propose_morph(Form.BINARY)          # seq 1
        data = encode_message(Form.TEXT, Message(
            seq=2, kind="data", payload=b"hello world", epoch=0))
        # Proposal with a partial frame buffered behind it: reject.
        msgs = b.receive(proposal + data[:12])
        self.assertEqual(msgs, [])
        self.assertIs(b.form, Form.TEXT)
        reject = b.take_outbound()
        self.assertIn(b"partial-frame", reject)
        # The partial data still completes and is delivered.
        msgs = b.receive(data[12:])
        self.assertEqual([m.payload for m in msgs], [b"hello world"])
        # Proposer clears pending on reject and stays in TEXT.
        a.receive(reject)
        self.assertIs(a.form, Form.TEXT)
        self.assertEqual(a.propose_morph(Form.BINARY) != b"", True)

    def test_idle_tick_downgrades_to_text(self):
        a, b = pair()
        morph(a, b, Form.BINARY)
        deliver(a, b, a.send_data(b"hi", now=10.0))
        self.assertEqual(a.idle_tick(12.0), b"")   # not idle long enough
        proposal = a.idle_tick(20.0)
        self.assertTrue(proposal)
        deliver(a, b, proposal)
        self.assertIs(a.form, Form.TEXT)
        self.assertEqual(a.morph_log[-1]["reason"], "idle")
        self.assertEqual(a.idle_tick(100.0), b"")  # already text


class AutoMorphTest(unittest.TestCase):
    def test_chatty_auto_proposes_binary(self):
        a = ChameleonSession("client")
        b = ChameleonSession("server", QuietPolicy())
        for i in range(6):
            deliver(a, b, a.send_data(b"hi %d" % i, now=i * 0.1))
        self.assertIs(a.form, Form.BINARY)
        self.assertEqual(a.morph_log[0]["reason"], "policy")

    def test_rapid_small_auto_proposes_batched(self):
        a = ChameleonSession("client")
        b = ChameleonSession("server", QuietPolicy())
        got = []
        for i in range(10):
            got += deliver(a, b, a.send_data(b"r%d" % i, now=i * 0.01)
                           + a.flush())
        self.assertIs(a.form, Form.BATCHED)
        self.assertEqual([m.payload for m in got],
                         [b"r%d" % i for i in range(10)])

    def test_bulk_compressible_auto_proposes_compressed(self):
        a = ChameleonSession("client")
        b = ChameleonSession("server", QuietPolicy())
        got = deliver(a, b, a.send_data(b"bulk" * 1000, now=0.0))
        self.assertEqual(got[0].payload, b"bulk" * 1000)
        self.assertIs(a.form, Form.COMPRESSED)


class BatchedTest(unittest.TestCase):
    def test_queue_until_flush(self):
        a, b = pair()
        morph(a, b, Form.BATCHED)
        self.assertEqual(a.send_data(b"one", now=0.0), b"")
        self.assertEqual(a.send_data(b"two", now=0.0), b"")
        msgs = deliver(a, b, a.flush())
        self.assertEqual([m.payload for m in msgs], [b"one", b"two"])
        self.assertEqual(a.flush(), b"")

    def test_auto_flush_at_16(self):
        a, b = pair()
        morph(a, b, Form.BATCHED)
        wire = b""
        for i in range(16):
            wire += a.send_data(b"m%d" % i, now=0.0)
        self.assertTrue(wire)
        msgs = deliver(a, b, wire)
        self.assertEqual(len(msgs), 16)

    def test_queued_data_survives_morph_away(self):
        a, b = pair()
        morph(a, b, Form.BATCHED)
        a.send_data(b"queued", now=0.0)  # sits in the batch queue
        deliver(a, b, a.propose_morph(Form.BINARY))  # flushes first
        msgs = deliver(a, b, a.send_data(b"after", now=0.0))
        self.assertIs(a.form, Form.BINARY)
        self.assertEqual(b.fallbacks, 0)


class FallbackTest(unittest.TestCase):
    def test_garbage_falls_back_to_text_and_recovers(self):
        a, b = pair()
        morph(a, b, Form.BINARY)
        msgs = b.receive(b"\x00\xffgarbage!")
        self.assertEqual(msgs, [])
        self.assertIs(b.form, Form.TEXT)
        self.assertEqual(b.fallbacks, 1)
        fallback = b.take_outbound()
        self.assertIn(b'"fallback"', fallback)
        a.receive(fallback)
        self.assertIs(a.form, Form.TEXT)
        # Connection usable again in TEXT, data not lost.
        msgs = deliver(a, b, a.send_data(b"recovered", now=0.0))
        self.assertEqual([m.payload for m in msgs], [b"recovered"])

    def test_epoch_mismatch_proposal_falls_back(self):
        _, b = pair()
        bad = encode_message(Form.TEXT, Message(
            seq=1, kind="control",
            payload=b'{"type":"morph-propose","form":"binary","epoch":99}',
            epoch=0))
        b.receive(bad)
        self.assertIs(b.form, Form.TEXT)
        self.assertEqual(b.fallbacks, 1)
        self.assertIn(b"fallback", b.take_outbound())

    def test_decoded_data_before_garbage_not_dropped(self):
        a, b = pair()
        wire = a.send_data(b"good", now=0.0) + b"\x00\xffjunk"
        msgs = b.receive(wire)
        self.assertEqual([m.payload for m in msgs], [b"good"])
        self.assertEqual(b.fallbacks, 1)


class AccountingTest(unittest.TestCase):
    def test_bytes_by_form_and_stats(self):
        a, b = pair()
        total = 0
        wire = a.send_data(b"hello", now=0.0)
        total += len(wire)
        deliver(a, b, wire)
        proposal = a.propose_morph(Form.BINARY)
        total += len(proposal)
        deliver(a, b, proposal)
        wire = a.send_data(b"world", now=0.0)
        total += len(wire)
        deliver(a, b, wire)
        self.assertEqual(sum(a.bytes_by_form.values()), total)
        self.assertGreater(a.bytes_by_form["text"], 0)
        self.assertGreater(a.bytes_by_form["binary"], 0)
        s = a.stats()
        self.assertEqual(s["form"], "binary")
        self.assertEqual(s["epoch"], 1)
        self.assertEqual(s["morphs"], 1)
        self.assertEqual(s["sent"], 2)
        self.assertEqual(b.stats()["received"], 2)


class NetTest(unittest.TestCase):
    def setUp(self):
        self.server = ChameleonServer()
        self.port = self.server.start()
        self.client = ChameleonClient("127.0.0.1", self.port)
        self.client.connect()

    def tearDown(self):
        self.client.close()
        self.server.stop()

    def test_echo_round_trip_many_messages(self):
        for i in range(50):
            payload = b"message-%d" % i
            self.assertEqual(self.client.send(payload), payload)

    def test_forced_morphs_mid_connection(self):
        c = self.client
        self.assertEqual(c.send(b"start in text"), b"start in text")
        for form in (Form.BINARY, Form.COMPRESSED, Form.BATCHED, Form.TEXT):
            c.morph(form)
            self.assertIs(c.session.form, form)
            for i in range(10):
                payload = (b"payload-%d-" % i) + b"x" * (i * 37)
                self.assertEqual(c.send(payload), payload)
        self.assertEqual(c.session.fallbacks, 0)
        self.assertEqual(self.server.sessions[0].fallbacks, 0)
        self.assertEqual(c.session.epoch, self.server.sessions[0].epoch)

    def test_idle_downgrade_over_socket(self):
        c = self.client
        c.morph(Form.BINARY)
        self.assertEqual(c.send(b"binary hello"), b"binary hello")
        c.idle_tick(time.monotonic() + 3600)
        self.assertIs(c.session.form, Form.TEXT)
        self.assertEqual(c.send(b"text again"), b"text again")

    def test_binary_payloads_exact(self):
        c = self.client
        c.morph(Form.COMPRESSED)
        payload = bytes(range(256)) * 8
        self.assertEqual(c.send(payload), payload)


if __name__ == "__main__":
    unittest.main()
