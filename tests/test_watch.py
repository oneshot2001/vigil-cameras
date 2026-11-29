"""Watch logic, no cameras: python3 -m unittest tests/test_watch.py"""
import hashlib
import importlib.util
import os
import unittest


def split(events):
    return [r for k, r in events if k == "edge"], [r for k, r in events if k == "wake"]

_spec = importlib.util.spec_from_file_location("campub", os.path.join(os.path.dirname(__file__), "..", "libexec", "campub.py"))
campub = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(campub)
R = campub.REARM_S

CAR = (-0.2, 0.0, 0.2, -0.4, "Vehicle")      # foot at (0, -0.4)
PERSON = (-0.2, 0.0, 0.2, -0.4, "Human")


def doc(utc, *objs, source="0"):
    return [(source, utc, list(objs))]


class Clock:
    def __init__(self):
        self.mono, self.utc = 100.0, 1_000_000

    def step(self, s):
        self.mono += s
        self.utc += int(s * 1000)
        return self.mono, self.utc


def watch(cls="Vehicle", rect=None, rev=1):
    w = campub.Watch()
    w.set({"cls": cls, "rect": rect, "rev": rev}, 0.0)
    return w


class NoHold(unittest.TestCase):
    """Rearm and occupancy rules on their own: the class minimum-present hold is tested in HoldRule."""
    def setUp(self):
        self._hold = campub.MIN_PRESENT_S
        campub.MIN_PRESENT_S = {}

    def tearDown(self):
        campub.MIN_PRESENT_S = self._hold


class WatchRules(NoHold):
    def run_seq(self, w, seq, c=None):
        """seq: (seconds after previous doc, objs…) → list of wakes."""
        c = c or Clock()
        wakes = []
        for dt, *objs in seq:
            mono, utc = c.step(dt)
            wakes += split(w.feed(doc(utc, *objs), mono))[1]
        return wakes

    def test_no_wake_on_baseline(self):
        self.assertEqual(self.run_seq(watch(), [(0.1, CAR), (0.1, CAR)]), [])

    def test_wake_after_rearm(self):
        seq = [(0.1,)] + [(1.0,)] * int(R) + [(0.1, CAR)]
        wakes = self.run_seq(watch(), seq)
        self.assertEqual([w["n"] for w in wakes], [1])

    def test_flicker_inside_rearm_does_not_wake(self):
        seq = [(0.1, CAR)] + [(0.1,)] * 3 + [(0.1, CAR)]
        self.assertEqual(self.run_seq(watch(), seq), [])

    def test_metadata_gap_is_unknown_not_absence(self):
        w = watch()
        seq = [(0.1,), (R + 1, CAR)]   # one clear doc, then silence longer than REARM, then a car
        self.assertEqual(self.run_seq(w, seq), [])
        self.assertEqual(w.state, "present")

    def test_other_class_ignored(self):
        seq = [(0.1,)] + [(1.0,)] * int(R) + [(0.1, PERSON)]
        self.assertEqual(self.run_seq(watch(), seq), [])

    def test_rect_uses_foot_point(self):
        rect = (-0.5, -0.3, 0.5, -0.5)          # a strip around y = -0.4
        above = (-0.2, 0.5, 0.2, 0.1, "Vehicle")  # box entirely above the strip
        seq = [(0.1,)] + [(1.0,)] * int(R) + [(0.1, above)]
        self.assertEqual(self.run_seq(watch(rect=rect), seq), [])
        seq = [(0.1,)] + [(1.0,)] * int(R) + [(0.1, CAR)]
        self.assertEqual(len(self.run_seq(watch(rect=rect), seq)), 1)

    def test_flipped_y_transform_same_foot(self):
        flipped = (-0.2, -0.4, 0.2, 0.0, "Vehicle")   # top/bottom swapped by a y-flip
        rect = (-0.5, -0.3, 0.5, -0.5)
        seq = [(0.1,)] + [(1.0,)] * int(R) + [(0.1, flipped)]
        self.assertEqual(len(self.run_seq(watch(rect=rect), seq)), 1)

    def test_rect_edge_inclusive(self):
        rect = (0.0, 0.0, 0.5, -0.4)   # foot (0, -0.4) sits on the left and bottom edges
        seq = [(0.1,)] + [(1.0,)] * int(R) + [(0.1, CAR)]
        self.assertEqual(len(self.run_seq(watch(rect=rect), seq)), 1)

    def test_two_sources_one_empty_does_not_clear_other(self):
        w, c = watch(), Clock()
        mono, utc = c.step(0.1)
        w.feed(doc(utc, CAR, source="A"), mono)
        mono, utc = c.step(0.1)
        w.feed(doc(utc, source="B"), mono)
        self.assertEqual(w.state, "present")

    def test_out_of_order_update_ignored(self):
        w, c = watch(), Clock()
        mono, utc = c.step(0.1)
        w.feed(doc(utc), mono)
        mono, _ = c.step(0.1)
        edges, wakes = split(w.feed(doc(utc - 50, CAR), mono))   # older than what the source already said
        self.assertEqual((edges, wakes, w.state), ([], [], "clear"))

    def test_stale_update_after_source_expiry_ignored(self):
        w, c = watch(), Clock()
        mono, utc_a = c.step(0.1)
        w.feed(doc(utc_a, CAR, source="A"), mono)
        for _ in range(int(R) + 2):                 # B says clear for longer than REARM; A expires
            mono, utc = c.step(1.0)
            w.feed(doc(utc, source="B"), mono)
        mono, _ = c.step(0.1)
        self.assertEqual(split(w.feed(doc(utc_a - 1, CAR, source="A"), mono))[1], [])

    def test_batched_frames_in_time_order(self):
        w, c = watch(), Clock()
        self.run_seq(w, [(0.1,)] + [(1.0,)] * int(R), c)    # armed
        mono, utc = c.step(0.1)
        frames = [("0", utc + 100, []), ("0", utc, [CAR])]  # arrival then departure, out of order in the document
        events = w.feed(frames, mono)
        self.assertEqual([(k, r.get("state"), r["utc_ms"]) for k, r in events],
                         [("wake", None, utc), ("edge", "present", utc), ("edge", "clear", utc + 100)])   # in the order they happened

    def test_reset_emits_unknown_edge(self):
        w, c = watch(), Clock()
        self.run_seq(w, [(0.1,)], c)
        self.assertEqual([r["state"] for _, r in w.reset(c.mono)], ["unknown"])
        self.assertEqual(w.reset(c.mono), [])      # already unknown: no second edge

    def test_silence_tick_goes_unknown(self):
        w, c = watch(), Clock()
        self.run_seq(w, [(0.1,)], c)
        self.assertEqual(w.tick(c.mono + R / 2), [])
        self.assertEqual([r["state"] for _, r in w.tick(c.mono + R + 1)], ["unknown"])

    def test_k_counts_per_watch(self):
        w, c = watch(), Clock()
        arm = [(0.1,)] + [(1.0,)] * int(R)
        self.run_seq(w, arm + [(0.1, CAR)], c)
        w.set({"cls": "Vehicle", "rect": None, "rev": 2}, c.mono)
        wakes = self.run_seq(w, arm + [(0.1, CAR)], c)
        self.assertEqual([(x["n"], x["k"]) for x in wakes], [(2, 1)])

    def test_changed_watch_rebaselines(self):
        w, c = watch(), Clock()
        seq = [(0.1,)] + [(1.0,)] * int(R)
        self.run_seq(w, seq, c)
        w.set({"cls": "Vehicle", "rect": None, "rev": 2}, c.mono)
        self.assertEqual(self.run_seq(w, [(0.1, CAR)], c), [])

    def test_edges_carry_seq(self):
        w, c = watch(), Clock()
        seqs = []
        for dt, *objs in [(0.1,), (0.1, CAR), (0.1,)]:
            mono, utc = c.step(dt)
            seqs += [e["seq"] for e in split(w.feed(doc(utc, *objs), mono))[0]]
        self.assertEqual(seqs, [1, 2, 3])


class Owner:
    """A stand-in stream: the Publisher only compares identity and reads ready/w/h."""


class HoldRule(unittest.TestCase):
    """Real MIN_PRESENT_S: Vehicle 1 s, Human none."""
    run_seq = WatchRules.run_seq
    ARM = [(0.1,)] + [(1.0,)] * int(R)

    def test_values(self):
        self.assertEqual(campub.MIN_PRESENT_S, {"Vehicle": 1.0})

    def test_vehicle_flicker_never_wakes(self):
        w = watch()
        self.assertEqual(self.run_seq(w, self.ARM + [(0.1, CAR)] * 5 + [(0.1,)]), [])   # 0.4 s of car
        self.assertEqual(w.n, 0)

    def test_vehicle_wakes_once_after_hold_with_arrival_time(self):
        c = Clock()
        w = watch()
        self.run_seq(w, self.ARM, c)
        arrival = c.utc + 100
        wakes = self.run_seq(w, [(0.1, CAR)] * 15, c)   # 1.4 s of car
        self.assertEqual([(x["n"], x["utc_ms"]) for x in wakes], [(1, arrival)])

    def test_flicker_breaks_absence(self):
        seq = self.ARM + [(0.1, CAR), (0.1,)] + [(1.0,)] * (int(R) - 2) + [(0.1, CAR)] * 15
        self.assertEqual(self.run_seq(watch(), seq), [])   # the flicker restarted the REARM clock

    def test_person_not_held(self):
        wakes = self.run_seq(watch(cls="Human"), self.ARM + [(0.1, PERSON), (0.1,)])
        self.assertEqual(len(wakes), 1)

    def test_hold_spanning_one_batched_document(self):
        w, c = watch(), Clock()
        self.run_seq(w, self.ARM, c)
        mono, utc = c.step(0.1)
        events = w.feed([("0", utc, [CAR]), ("0", utc + 600, [CAR]), ("0", utc + 1000, [CAR])], mono)
        self.assertEqual([(k, r.get("state"), r["utc_ms"]) for k, r in events],
                         [("edge", "present", utc), ("wake", None, utc)])

    def test_wake_not_before_hold(self):
        w, c = watch(), Clock()
        self.run_seq(w, self.ARM, c)
        self.assertEqual(self.run_seq(w, [(0.1, CAR)] * 10, c), [])   # camera time 0 .. 0.9 s present
        self.assertEqual(len(self.run_seq(w, [(0.1, CAR)], c)), 1)    # 1.0 s

    def test_other_source_empty_frame_does_not_complete_hold(self):
        w, c = watch(), Clock()
        self.run_seq(w, self.ARM, c)
        mono, utc = c.step(0.1)
        self.assertEqual(split(w.feed(doc(utc, CAR, source="A"), mono))[1], [])
        self.assertEqual(split(w.feed(doc(utc + 1000, source="B"), mono + 0.1))[1], [])   # empty B, later camera time
        self.assertEqual(split(w.feed(doc(utc + 100, source="A"), mono + 0.2))[1], [])    # A: gone after 100 ms
        self.assertEqual(w.n, 0)

    def test_reset_cancels_pending_arrival(self):
        w, c = watch(), Clock()
        self.run_seq(w, self.ARM + [(0.1, CAR)], c)
        w.reset(c.mono)
        self.assertEqual(self.run_seq(w, [(0.1, CAR)] * 15, c), [])


class Promotion(NoHold):
    def setUp(self):
        super().setUp()
        self.out = []
        self._emit = campub.emit
        campub.emit = lambda **kv: self.out.append(kv)
        self.pub = campub.Publisher(0)
        self.pub._publish = lambda *a: True
        self.old, self.new = Owner(), Owner()
        self.new.ready, self.new.w, self.new.h = b"x", 1, 1
        self.pub.owner = self.old
        self.pub.watch_set({"cls": "Vehicle", "rect": None, "rev": 1})
        self.c = Clock()
        for dt in [0.1] + [1.0] * int(R):   # clear for REARM: armed
            mono, utc = self.c.step(dt)
            self.pub.watch_feed(self.old, doc(utc), mono)

    def tearDown(self):
        campub.emit = self._emit
        super().tearDown()

    def wakes(self):
        return [o["wake"] for o in self.out if "wake" in o]

    def test_old_owner_sees_arrival_first(self):
        mono, utc = self.c.step(0.1)
        self.pub.watch_feed(self.old, doc(utc, CAR), mono)   # wakes
        self.assertTrue(self.pub.promote(self.new))
        self.pub.watch_feed(self.new, doc(utc, CAR), mono + 0.05)   # same arrival via the new stream: baseline
        self.pub.watch_feed(self.old, doc(utc + 100, CAR), mono + 0.1)   # retired: dropped
        self.assertEqual([w["n"] for w in self.wakes()], [1])

    def test_new_stream_sees_arrival_first(self):
        mono, utc = self.c.step(0.1)
        self.pub.watch_feed(self.new, doc(utc, CAR), mono)   # not owner yet: dropped
        self.assertTrue(self.pub.promote(self.new))
        self.pub.watch_feed(self.new, doc(utc + 100, CAR), mono + 0.1)   # baseline after reset
        self.pub.watch_feed(self.old, doc(utc + 100, CAR), mono + 0.1)   # retired: dropped
        self.assertEqual(self.wakes(), [])

    def test_stats_count_survives_promotion(self):
        mono, utc = self.c.step(0.1)
        self.pub.watch_feed(self.old, doc(utc, CAR), mono)
        self.pub.promote(self.new)
        s = self.pub.watch.stats(True)
        self.assertEqual((s["wakes"], s["last"]["n"], s["state"]), (1, 1, "waiting"))


class Control(unittest.TestCase):
    def poll(self, body):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write(body)
        want = campub.Want(("live", 640, 360))
        try:
            changed = campub.Control(f.name, want).poll()
        finally:
            os.unlink(f.name)
        return changed, want

    def test_watch_only_change_is_not_a_size_change(self):
        changed, want = self.poll('{"boxes":"live","size":"640x360","watch":{"cls":"Human","rev":1}}')
        self.assertEqual((changed, want.v, want.watch), (False, ("live", 640, 360), {"cls": "Human", "rect": None, "rev": 1}))

    def test_null_and_absent_watch(self):
        for body in ('{"boxes":"live","size":"640x360","watch":null}', '{"boxes":"live","size":"640x360"}'):
            self.assertIsNone(self.poll(body)[1].watch)

    def test_invalid_watch_rejects_the_file(self):
        for w in ('{"cls":"Dog","rev":1}', '{"cls":"Human","rev":"1"}', '{"cls":"Human","rev":1,"rect":[0.5,0,-0.5,-1]}',
                  '{"cls":"Human","rev":1,"rect":[0,0,1]}', '{"cls":"Human","rev":1,"rect":[-2,0,0,-1]}',
                  '{"cls":"Human","rev":1,"rect":[%s,0,1,-1]}' % ("9" * 401), '{"cls":"Human","rev":1,"rect":[false,true,1,0]}',
                  '{"cls":"Human","rev":1,"rect":["-1","0","1","-1"]}', '{"cls":"Human","rev":1,"rect":{"a":1,"b":2,"c":3,"d":4}}', '[1,2]'):
            changed, want = self.poll('{"boxes":"off","size":"640x360","watch":%s}' % w)
            self.assertEqual((changed, want.v, want.watch), (False, ("live", 640, 360), None), w)


class ReviewFixes(NoHold):
    """v0.5.2: fixes from the 2026-11-28 adversary review (one hostile or broken camera packet)."""
    def feed_seq(self, w, seq, c):
        wakes = []
        for dt, *objs in seq:
            mono, utc = c.step(dt)
            wakes += split(w.feed(doc(utc, *objs), mono))[1]
        return wakes

    def test_infinite_box_dropped(self):
        xml = ('<tt:MetadataStream xmlns:tt="http://www.onvif.org/ver10/schema"><tt:VideoAnalytics>'
               '<tt:Frame UtcTime="2026-11-28T12:00:00.000Z"><tt:Transformation><tt:Scale x="1e308" y="1"/></tt:Transformation>'
               '<tt:Object ObjectId="1"><tt:Appearance><tt:Shape><tt:BoundingBox left="-1e308" top="0.5" right="1e308" bottom="-0.5"/>'
               '</tt:Shape><tt:Class><tt:Type>Human</tt:Type></tt:Class></tt:Appearance></tt:Object>'
               '<tt:Object ObjectId="2"><tt:Appearance><tt:Shape><tt:BoundingBox left="-0.1" top="0.5" right="0.1" bottom="-0.5"/>'
               '</tt:Shape><tt:Class><tt:Type>Human</tt:Type></tt:Class></tt:Appearance></tt:Object>'
               '</tt:Frame></tt:VideoAnalytics></tt:MetadataStream>')
        (_, _, objs), = campub.parse_metadata(xml.encode())
        self.assertEqual(len(objs), 1)            # the finite one survives, scaled
        self.assertTrue(all(map(campub.math.isfinite, objs[0][:4])))

    def test_infinite_box_survivor_draws(self):
        xml = ('<tt:MetadataStream xmlns:tt="http://www.onvif.org/ver10/schema"><tt:VideoAnalytics>'
               '<tt:Frame UtcTime="2026-11-28T12:00:00.000Z"><tt:Transformation><tt:Scale x="1e308" y="1"/></tt:Transformation>'
               '<tt:Object ObjectId="2"><tt:Appearance><tt:Shape><tt:BoundingBox left="-0.1" top="0.5" right="0.1" bottom="-0.5"/>'
               '</tt:Shape><tt:Class><tt:Type>Human</tt:Type></tt:Class></tt:Appearance></tt:Object>'
               '</tt:Frame></tt:VideoAnalytics></tt:MetadataStream>')
        (_, _, objs), = campub.parse_metadata(xml.encode())
        frame = bytearray(64 * 36 * 3)
        campub.burn(frame, 64, 36, (0, 0, 64, 36), objs)   # ±1e307 is finite but overflows round() unless clipped first
        self.assertTrue(any(frame))

    def test_armed_only_after_rearm(self):
        w, c = watch("Human"), Clock()
        self.feed_seq(w, [(0.1,)], c)
        self.assertFalse(w.stats(True, c.mono)["armed"])
        self.feed_seq(w, [(1.0,)] * int(R), c)
        self.assertTrue(w.stats(True, c.mono)["armed"])
        self.feed_seq(w, [(0.1, PERSON)], c)
        self.assertFalse(w.stats(True, c.mono)["armed"])      # occupied: the next arrival needs 10 s clear first

    def test_not_armed_after_silence_before_tick(self):
        w, c = watch("Human"), Clock()
        self.feed_seq(w, [(0.1,)] + [(1.0,)] * int(R + 1), c)
        self.assertTrue(w.stats(True, c.mono)["armed"])
        st = w.stats(True, c.mono + R + 0.05)              # metadata silent past REARM_S, tick not yet run
        self.assertEqual((st["state"], st["armed"]), ("waiting", False))

    def test_unavailable_never_armed(self):
        w, c = watch("Human"), Clock()
        self.feed_seq(w, [(0.1,)] + [(1.0,)] * int(R + 1), c)
        self.assertFalse(w.stats(False, c.mono)["armed"])


class NeonFixes(unittest.TestCase):
    """v0.5.3: from a Gemini 4 Neon review of v0.5.2."""
    NS = 'xmlns:tt="http://www.onvif.org/ver10/schema"'
    OB = '<tt:Object><tt:Appearance><tt:Shape><tt:BoundingBox left="-0.1" top="0.1" right="0.1" bottom="-0.1"/></tt:Shape></tt:Appearance></tt:Object>'

    def test_unknown_xml_encoding_skipped(self):
        for enc in ("nonexistent", "utf-7", "idna"):
            self.assertEqual(campub.parse_metadata(f'<?xml version="1.0" encoding="{enc}"?><a/>'.encode()), [], enc)

    def test_nested_frames_counted_once(self):
        n = 50
        doc = (f'<tt:MetadataStream {self.NS}>' + '<tt:Frame UtcTime="2026-11-28T12:00:00Z">' * n
               + self.OB * n + '</tt:Frame>' * n + '</tt:MetadataStream>')
        self.assertEqual(sum(len(f[2]) for f in campub.parse_metadata(doc.encode())), n)   # not n * n

    def test_setup_deadline_not_extended_by_media(self):
        import socket, threading, time
        a, b = socket.socketpair()
        r = campub.Rtsp.__new__(campub.Rtsp)
        r.user, r.pw, r.stopping, r.sock, r.buf, r.cseq, r.session, r.auth = "u", "p", (lambda: False), a, b"", 0, None, None
        a.settimeout(0.05)
        stop = threading.Event()
        def media():
            end = time.monotonic() + 3.0      # stop after 3 s so a broken deadline fails the time check instead of hanging
            while not stop.is_set() and time.monotonic() < end:
                try:
                    b.sendall(b"$\x00\x00\x00")   # an empty interleaved packet every 50 ms, never a response
                except OSError:
                    return
                time.sleep(0.05)
        threading.Thread(target=media, daemon=True).start()
        old, campub.CONNECT_S = campub.CONNECT_S, 0.5
        t0 = time.monotonic()
        try:
            with self.assertRaises(socket.timeout):
                r.request("DESCRIBE", "rtsp://x/")
        finally:
            campub.CONNECT_S = old
            stop.set()
            a.close()
            b.close()
        self.assertLess(time.monotonic() - t0, 2.0)

    def _scripted(self, chunks, budget, sent=None):
        """A request whose socket returns `chunks` in order, each recv taking 0.1 s of a fake clock."""
        import socket, types, time
        clock = [0.0]
        class Sock:
            def sendall(self, data):
                if sent is not None:
                    sent.append(data.decode())
            def recv(self, n):
                clock[0] += 0.1
                return chunks.pop(0) if chunks else b""
        r = campub.Rtsp.__new__(campub.Rtsp)
        r.user, r.pw, r.stopping, r.sock, r.buf, r.cseq, r.session, r.auth = "u", "p", (lambda: False), Sock(), b"", 0, None, None
        def mono():
            clock[0] += 1e-6                                  # time passes between any two reads, as it does on a real clock
            return clock[0]
        fake = types.SimpleNamespace(monotonic=mono, time=time.time, sleep=time.sleep)
        old_t, old_c = campub.time, campub.CONNECT_S
        campub.time, campub.CONNECT_S = fake, budget
        try:
            return r.request("DESCRIBE", "rtsp://x/")
        finally:
            campub.time, campub.CONNECT_S = old_t, old_c

    OK = b"RTSP/1.0 200 OK\r\nCSeq: 1\r\n\r\n"

    def test_setup_response_in_time_with_media(self):
        head, _ = self._scripted([b"$\x00\x00\x00", b"$\x00\x00\x00" + self.OK], budget=0.5)
        self.assertIn(" 200 ", head)                           # media before an on-time response does not fail setup

    def test_setup_response_after_deadline_is_late(self):
        import socket
        with self.assertRaises(socket.timeout):               # arrives at 0.1 s, in the same receive as media, budget 0.05 s
            self._scripted([b"$\x00\x00\x00" + self.OK], budget=0.05)


class Caps(unittest.TestCase):
    """What one camera may make the publisher hold: one access unit, objects per frame, analytics sources."""

    def rtp(self, seq, nal, marker):
        return bytes([0x80, 96 | (0x80 if marker else 0)]) + seq.to_bytes(2, "big") + bytes(8) + nal

    def test_a_unit_at_the_cap_passes_and_one_byte_more_is_dropped(self):
        idr = bytes([0x65]) + bytes(95)                       # 96 bytes + the 4-byte start code = 100
        d = campub.H264Depacketizer(b"", 100)
        self.assertEqual(len(d.feed(self.rtp(1, idr, True))[0]), 100)
        d = campub.H264Depacketizer(b"", 99)
        self.assertIsNone(d.feed(self.rtp(1, idr, True)))
        self.assertEqual((d.oversize, len(d.au), d.wait_idr), (1, 0, True))

    def test_the_rest_of_a_dropped_unit_is_skipped_and_the_next_idr_starts_again(self):
        d = campub.H264Depacketizer(b"", 300)
        self.assertIsNotNone(d.feed(self.rtp(1, bytes([0x65]) + bytes(50), True)))
        slices = [self.rtp(2 + i, bytes([0x65]) + bytes(150), i == 3) for i in range(4)]   # one IDR in four slices, 620 bytes
        self.assertEqual([d.feed(pkt) for pkt in slices], [None] * 4)   # dropped at the second slice; the later IDR slices are not a unit
        self.assertEqual(d.oversize, 1)
        self.assertIsNone(d.feed(self.rtp(6, bytes([0x41]) + bytes(50), True)))   # a P picture: still waiting for an IDR
        self.assertIsNotNone(d.feed(self.rtp(7, bytes([0x65]) + bytes(50), True)))

    def test_the_parameter_sets_count_when_they_go_in_front(self):
        sps, idr = bytes(12), bytes([0x65]) + bytes(95)       # 12 + (4 + 96) = 112 bytes handed to the decoder
        single = lambda seq: [self.rtp(seq, idr, True)]
        fu = lambda seq: [self.rtp(seq, bytes([0x7C, 0x85]) + idr[1:50], False), self.rtp(seq + 1, bytes([0x7C, 0x45]) + idr[50:], True)]
        stap = lambda seq: [self.rtp(seq, bytes([24]) + len(idr).to_bytes(2, "big") + idr, True)]
        for name, pkts in (("single", single), ("FU-A", fu), ("STAP-A", stap)):
            with self.subTest(name):
                d = campub.H264Depacketizer(sps, 111)
                self.assertEqual([d.feed(pkt) for pkt in pkts(1)][-1], None)
                self.assertEqual(d.oversize, 1)
                d = campub.H264Depacketizer(sps, 112)
                first = [d.feed(pkt) for pkt in pkts(1)][-1]
                self.assertEqual((len(first[0]), d.oversize), (112, 0))
                self.assertEqual(len([d.feed(pkt) for pkt in pkts(1 + len(pkts(1)))][-1][0]), 100)   # the next unit, no prefix: 100 bytes
                seq = 1 + 2 * len(pkts(1))
                self.assertEqual(len(d.feed(self.rtp(seq, bytes([0x65]) + bytes(107), True))[0]), 112)   # a later IDR may fill the cap by itself

    def test_a_picture_that_gets_no_parameter_sets_is_not_charged_for_them(self):
        sps, p = bytes(12), bytes([0x41]) + bytes(85)         # 4 + 86 = 90 bytes: under the 100-byte cap, over it with the prefix
        d = campub.H264Depacketizer(sps, 100)
        self.assertIsNone(d.feed(self.rtp(1, p, True)))       # a P picture while an IDR is awaited: thrown away, not a size drop
        self.assertIsNone(d.feed(self.rtp(2, p, False)))      # another, never closed
        self.assertEqual((d.oversize, d.skip), (0, False))
        unit, _ = d.feed(self.rtp(4, bytes([0x65, 0]), True))   # after the gap, a small IDR gets through with its prefix
        self.assertEqual(len(unit), 18)
        stap = bytes([24]) + b"".join(len(n).to_bytes(2, "big") + n for n in (bytes([0x06]) + bytes(39), bytes([0x65]) + bytes(39)))
        d = campub.H264Depacketizer(sps, 100)                 # a non-IDR NAL, then an IDR slice: 44 + 44 bytes, 100 with the prefix
        self.assertEqual(len(d.feed(self.rtp(1, stap, True))[0]), 100)
        d = campub.H264Depacketizer(sps, 99)                  # one byte less: the IDR slice tips the unit already gathered over
        self.assertIsNone(d.feed(self.rtp(1, stap, True)))
        self.assertEqual(d.oversize, 1)

    def test_an_aggregate_is_checked_member_by_member(self):
        member = bytes([0x65]) + bytes(5)                     # 4 + 6 = 10 bytes in the unit
        stap = bytes([24]) + b"".join(len(member).to_bytes(2, "big") + member for _ in range(6)) + b"\x00"   # six members, then a truncated one
        d = campub.H264Depacketizer(b"", 25)
        grew = []
        append = d._append
        d._append = lambda data: (append(data), grew.append(len(d.au)))
        self.assertIsNone(d.feed(self.rtp(1, stap, False)))
        self.assertEqual((grew, d.oversize, d.skip), ([10, 20], 1, True))   # dropped at the third member, before the malformed tail is reached

    def test_a_bad_packet_does_not_end_a_size_drop(self):
        d = campub.H264Depacketizer(b"", 300)
        d.feed(self.rtp(1, bytes([0x65]) + bytes(50), True))
        d.feed(self.rtp(2, bytes([0x65]) + bytes(150), False))
        d.feed(self.rtp(3, bytes([0x65]) + bytes(150), False))                  # over the cap: skipping to the marker
        with self.assertRaises(ValueError):
            d.feed(b"\x00")                                                    # not an RTP packet: the stream loop calls drop()
        d.drop()
        self.assertEqual((d.skip, d.oversize, d.wait_idr), (True, 1, True))
        self.assertIsNone(d.feed(self.rtp(5, bytes([0x65]) + bytes(50), True)))   # the dropped unit's last slice is not a new picture
        self.assertIsNotNone(d.feed(self.rtp(6, bytes([0x65]) + bytes(50), True)))

    def test_a_bad_packet_waits_for_the_next_idr(self):
        d = campub.H264Depacketizer(b"", 300)
        self.assertIsNotNone(d.feed(self.rtp(1, bytes([0x65]) + bytes(50), True)))
        d.feed(self.rtp(2, bytes([0x41]) + bytes(50), False))                   # a P picture under way
        d.drop()
        self.assertIsNone(d.feed(self.rtp(3, bytes([0x41]) + bytes(50), True)))   # its tail, and any P picture after it
        self.assertIsNotNone(d.feed(self.rtp(4, bytes([0x65]) + bytes(50), True)))

    def test_a_unit_that_never_ends_holds_no_more_than_the_cap(self):
        d = campub.H264Depacketizer(b"", 1000)
        d.feed(self.rtp(1, bytes([0x7C, 0x85]) + bytes(400), False))            # FU-A start of an IDR
        for i in range(500):
            d.feed(self.rtp(2 + i, bytes([0x7C, 0x05]) + bytes(400), False))    # continuations, never a marker
            self.assertLessEqual(len(d.au), 1000)
        self.assertEqual(d.oversize, 1)                       # counted once: the rest is the same unit

    def test_objects_past_the_cap_are_not_read(self):
        ob = lambda i: f'<tt:Object ObjectId="{i}"><tt:Appearance><tt:Shape><tt:BoundingBox left="{i / 1000}" top="0.5" right="0.9" bottom="0.1"/></tt:Shape></tt:Appearance></tt:Object>'
        doc = ('<tt:MetadataStream xmlns:tt="http://www.onvif.org/ver10/schema"><tt:VideoAnalytics>'
               '<tt:Frame UtcTime="2026-11-28T00:00:00.000Z">%s</tt:Frame></tt:VideoAnalytics></tt:MetadataStream>')
        for n in (campub.OBJECTS_MAX, campub.OBJECTS_MAX + 72):
            (_, _, objs), = campub.parse_metadata((doc % "".join(map(ob, range(n)))).encode())
            self.assertEqual([o[0] for o in objs], [i / 1000 for i in range(campub.OBJECTS_MAX)])   # the first ones, in document order
        empty = '<tt:Object ObjectId="x"/>' * campub.OBJECTS_MAX
        (_, _, objs), = campub.parse_metadata((doc % (empty + ob(1))).encode())
        self.assertEqual(objs, [])                            # the cap counts objects read, not boxes found

    def test_sources_past_the_cap_are_ignored(self):
        seen = set()
        frames = [(str(i), 1000 + i, []) for i in range(campub.SOURCES_MAX + 2)]
        self.assertEqual(campub.cap_sources(frames, seen), frames[:campub.SOURCES_MAX])
        self.assertEqual(campub.cap_sources([("0", 2000, []), ("late", 2000, []), ("3", 2001, [])], seen), [("0", 2000, []), ("3", 2001, [])])
        self.assertEqual(len(seen), campub.SOURCES_MAX)
        self.assertIsNone(campub.cap_sources([("late", 3000, [])], seen))   # only an ignored source: the caller skips the document
        self.assertEqual(campub.cap_sources([], seen), [])                  # an empty document is still a document

    def test_the_owners_numbers(self):
        self.assertEqual((campub.SOURCES_MAX, campub.OBJECTS_MAX), (4, 128))


class ArmedDuringHold(unittest.TestCase):
    def test_vehicle_hold_counts_as_armed(self):
        w, c = watch("Vehicle"), Clock()
        for dt, *objs in [(0.1,)] + [(1.0,)] * int(R) + [(0.1, CAR), (0.45, CAR)]:
            mono, utc = c.step(dt)
            w.feed(doc(utc, *objs), mono)
        self.assertIsNotNone(w.arrival)                       # 0.55 s into a qualifying arrival, before the 1 s hold
        self.assertTrue(w.stats(True, c.mono)["armed"])


class StaleNonce(unittest.TestCase):
    """A keepalive answered 401 with a new digest challenge (the P3285's nonce goes stale 120 s into a session)."""
    OK = "RTSP/1.0 200 OK\r\nCSeq: %d\r\n\r\n"

    def stale(self, cseq, nonce, params='realm="r", nonce="%s", stale=TRUE', header="WWW-Authenticate", reason="Unauthorized"):
        return f"RTSP/1.0 401 {reason}\r\nCSeq: {cseq}\r\n{header}: Digest {params % nonce}\r\n\r\n"

    def rtsp(self):
        sent = []
        class Sock:
            def sendall(self, data): sent.append(data.decode())
        r = campub.Rtsp.__new__(campub.Rtsp)
        r.user, r.pw, r.sock, r.cseq, r.session, r.auth = "u", "p", Sock(), 0, "s", ("r", "old")
        r.keepalive_method, r.keepalive_url, r.timeout_s, r.out, r.sched = "GET_PARAMETER", None, 60, {}, 0
        r.keepalive_at = -1.0   # due now
        return r, sent

    def due(self, r):
        r.keepalive_at = -1.0
        r.keepalive("rtsp://x/")

    def test_new_nonce_is_answered_in_place_of_the_next_keepalive(self):
        r, sent = self.rtsp()
        self.due(r)
        r.keepalive_at = -1.0                                 # the 401 lands just as the next keepalive falls due
        r.answered(self.stale(1, "new"))
        self.assertEqual(len(sent), 2)
        self.assertIn('nonce="new"', sent[1])
        self.assertIn('realm="r"', sent[1])
        self.assertIn("GET_PARAMETER rtsp://x/", sent[1])
        r.keepalive("rtsp://x/")                              # the answer took this interval's place: nothing beside it
        self.assertEqual(len(sent), 2)
        r.answered(self.OK % 2)
        self.due(r)                                           # two minutes later, a scheduled keepalive goes stale again
        r.answered(self.stale(3, "newer"))
        self.assertEqual(len(sent), 4)
        self.assertIn('nonce="newer"', sent[3])

    def test_a_401_to_the_answer_reconnects(self):
        for reason in ("Unauthorized", "Expected 200 OK"):    # the status is the number, whatever the reason phrase says
            with self.subTest(reason):
                r, sent = self.rtsp()
                self.due(r)
                r.answered(self.stale(1, "new"))
                with self.assertRaises(campub.RtspError):
                    r.answered(self.stale(2, "newer", reason=reason))
                self.assertEqual(len(sent), 2)

    def test_a_scheduled_keepalive_sent_before_the_answers_200(self):
        r, sent = self.rtsp()
        self.due(r)
        r.answered(self.stale(1, "new"))                      # 2 = the answer
        self.due(r)                                           # 3 goes out before 2's reply is in
        r.answered(self.OK % 2)
        r.answered(self.stale(3, "newer"))                    # 3 has its own right to one answer
        self.assertEqual(len(sent), 4)
        self.assertIn('nonce="newer"', sent[3])

    def test_one_re_send_at_a_time(self):
        r, sent = self.rtsp()
        self.due(r)
        self.due(r)
        r.answered(self.stale(1, "new"))                      # 3 = the answer, not yet answered itself
        with self.assertRaises(campub.RtspError):
            r.answered(self.stale(2, "newer"))
        self.assertEqual(len(sent), 3)

    def test_a_request_is_judged_by_the_nonce_it_went_out_under(self):
        r, sent = self.rtsp()
        self.due(r)
        self.due(r)                                           # 1 and 2 both went out under "old"
        r.answered(self.stale(1, "new"))                      # 3 = the answer to 1
        r.answered(self.OK % 3)
        r.answered(self.stale(2, "new"))                      # the session's nonce is already "new"; request 2 never used it
        self.assertEqual(len(sent), 4)
        self.assertIn('nonce="new"', sent[3])

    def test_a_reply_with_an_unrelated_folded_header_still_retires_its_request(self):
        folded = "RTSP/1.0 200 OK\r\nCSeq: %d\r\nX-Note: one\r\n two\r\n\r\n"
        r, sent = self.rtsp()
        self.due(r)
        r.answered(self.stale(1, "new"))                      # 2 = the answer
        r.answered(folded % 2)
        self.assertEqual(r.out, {})
        self.due(r)
        r.answered(self.stale(3, "newer"))                    # no re-send is pending, so the next expiry is answered
        self.assertEqual(len(sent), 4)
        r.answered(self.OK % 4)
        self.due(r)
        r.answered(folded % 5)
        with self.assertRaises(campub.RtspError):
            r.answered(self.stale(5, "newest"))               # a second response to a finished request
        self.assertEqual(len(sent), 5)

    def test_the_re_send_stays_known_until_it_is_answered(self):
        for cseq in ("2", "0" * 4301 + "2"):
            with self.subTest(len(cseq)):
                r, sent = self.rtsp()
                self.due(r)
                r.answered(self.stale(1, "new"))              # 2 = the answer
                self.due(r)
                self.due(r)                                   # two scheduled keepalives later, 2 is still unanswered
                self.assertIn(2, r.out)
                with self.assertRaises(campub.RtspError):
                    r.answered(self.stale(2, "newer", reason="Expected 200 OK").replace("CSeq: 2\r\n", f"CSeq: {cseq}\r\n"))
                self.assertEqual(len(sent), 4)

    def test_each_request_is_answered_once(self):
        r, sent = self.rtsp()
        self.due(r)
        r.answered(self.OK % 1)
        with self.assertRaises(campub.RtspError):
            r.answered(self.stale(1, "new"))                  # a second response to a finished request
        self.assertEqual(len(sent), 1)

    def test_challenge_parameters_are_read_whole(self):
        r, sent = self.rtsp()
        self.due(r)
        r.answered(self.stale(1, "new", params='Realm="r", Nonce="%s", algorithm=MD5, opaque="stale=false", Stale="true"'))
        self.assertEqual(len(sent), 2)
        self.assertIn('nonce="new"', sent[1])

    def test_anything_but_a_stale_challenge_for_a_waiting_keepalive_reconnects(self):
        cases = {"same nonce": self.stale(1, "old"), "empty nonce": self.stale(1, ""), "no challenge": "RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\n\r\n",
                 "stale=FALSE": self.stale(1, "new", params='realm="r", nonce="%s", stale=FALSE'),
                 "no stale": self.stale(1, "new", params='realm="r", nonce="%s", algorithm="MD5"'),
                 "stale only inside another value": self.stale(1, "new", params='realm="r", nonce="%s", opaque="stale=true", stale=false'),
                 "stale named twice": self.stale(1, "new", params='realm="r", nonce="%s", stale=false, stale=true'),
                 "new realm": self.stale(1, "new", params='realm="other", nonce="%s", stale=TRUE'),
                 "another algorithm": self.stale(1, "new", params='realm="r", nonce="%s", stale=TRUE, algorithm=SHA-256'),
                 "challenge in another header": self.stale(1, "new", header="X-Info"),
                 "another request's 401": self.stale(7, "new"), "no CSeq": self.stale(1, "new").replace("CSeq: 1\r\n", ""),
                 "Digest then Basic on one line": self.stale(1, "new", params='realm="r", nonce="%s", stale=TRUE, Basic realm="r"'),
                 "an empty unquoted value": self.stale(1, "new", params='realm="r", nonce="%s", stale=TRUE, vendor='),
                 "an escape in a quoted value": self.stale(1, "new", params='realm="r", nonce="%s\\\\x", stale=TRUE'),
                 "a line break in a quoted value": self.stale(1, "new", params='realm="r", nonce="%s\nX-Injected: 1", stale=TRUE'),
                 "a CSeq only on a continuation line": self.stale(1, "new").replace("CSeq: 1\r\n", "X-Note: ok\r\n CSeq: 1\r\n"),
                 "a challenge continued on the next line": self.stale(1, "new", params='realm="r", nonce="%s", stale=TRUE,\r\n algorithm=SHA-256'),
                 "a CSeq continued on the next line": self.stale(1, "new").replace("CSeq: 1\r\n", "CSeq: 1\r\n 2\r\n"),
                 "an unrelated folded header": self.stale(1, "new").replace("CSeq: 1\r\n", "CSeq: 1\r\nX-Note: one\r\n two\r\n"),
                 "a space before the challenge colon": self.stale(1, "new", header="WWW-Authenticate "),
                 "a space before the CSeq colon": self.stale(1, "new").replace("CSeq: 1\r\n", "CSeq : 1\r\n"),
                 "a second CSeq": self.stale(1, "new").replace("CSeq: 1\r\n", "CSeq: 1\r\nCSeq: 9\r\n"),
                 "a CSeq that is not a number": self.stale(1, "new").replace("CSeq: 1\r\n", "CSeq: 1 1\r\n"),
                 "no commas between parameters": self.stale(1, "new", params='realm="r" nonce="%s" stale=TRUE'),
                 "a signed CSeq": self.stale(1, "new").replace("CSeq: 1\r\n", "CSeq: +1\r\n"),
                 "a 500 that mentions 401": self.stale(1, "new", reason="x").replace(" 401 x", " 500 was 401 x"),
                 "a CSeq too long to convert": self.stale(1, "new").replace("CSeq: 1\r\n", "CSeq: " + "1" * 5000 + "\r\n")}
        for name, head in cases.items():
            with self.subTest(name):
                r, sent = self.rtsp()
                self.due(r)
                with self.assertRaises(campub.RtspError):
                    r.answered(head)
                self.assertEqual(len(sent), 1)
                self.assertEqual(r.auth, ("r", "old"))

    def test_a_401_before_any_keepalive_reconnects(self):
        r, sent = self.rtsp()
        with self.assertRaises(campub.RtspError):
            r.answered(self.stale(0, "new"))
        self.assertEqual(sent, [])

    def test_unanswered_keepalives_are_forgotten(self):
        r, sent = self.rtsp()
        for _ in range(50):
            self.due(r)
        self.assertEqual(sorted(r.out), [49, 50])             # the previous scheduled keepalive and the new one
        r.answered(self.OK % 3)                               # a late 200 to a forgotten one changes nothing
        self.assertEqual(sorted(r.out), [49, 50])

    def test_an_unreadable_response_consumes_nothing(self):
        r, sent = self.rtsp()
        self.due(r)
        with self.assertRaises(campub.RtspError):
            r.answered(self.stale(1, "new").replace("CSeq: 1\r\n", "CSeq: 1\r\nCSeq: 9\r\n"))
        self.assertEqual(sorted(r.out), [1])                  # request 1 is still waiting for its one answer
        r.answered("RTSP/1.0 200 OK\r\nCSeq: 1\r\n 2\r\n\r\n")   # the value continues on the next line: not request 1's CSeq
        self.assertEqual(sorted(r.out), [1])

    def test_token_parameters_and_a_second_challenge_header(self):
        r, sent = self.rtsp()
        self.due(r)
        head = self.stale(1, "new", params='realm="r", nonce="%s", vendor.version=1, stale=TRUE').replace(
            "WWW-Authenticate", 'WWW-Authenticate: Basic realm="r"\r\nWWW-Authenticate: Digest realm="r", nonce="n256", stale=TRUE, algorithm=SHA-256\r\nWWW-Authenticate')
        r.answered(head)                                      # Basic and SHA-256 on their own lines are passed over
        self.assertEqual(len(sent), 2)
        self.assertIn('nonce="new"', sent[1])

    def test_setup_is_v0_5_3(self):
        """Setup reads its challenge as v0.5.3 did; the strict reading is only for the mid-session 401."""
        ok = b"RTSP/1.0 200 OK\r\nCSeq: 2\r\n\r\n"
        for params in ('realm="r", nonce="n", Basic realm="r"', 'realm="r", nonce="n", vendor.version=1', 'realm="r", nonce="n", vendor='):
            with self.subTest(params):
                ch = b"RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: Digest " + params.encode() + b"\r\n\r\n"
                sent = []
                head, _ = NeonFixes._scripted(self, [ch, ok], 0.5, sent)
                self.assertIn(" 200 ", head)
                ha1, ha2 = hashlib.md5(b"u:r:p").hexdigest(), hashlib.md5(b"DESCRIBE:rtsp://x/").hexdigest()
                response = hashlib.md5(f"{ha1}:n:{ha2}".encode()).hexdigest()
                first = "DESCRIBE rtsp://x/ RTSP/1.0\r\nCSeq: %d\r\nUser-Agent: vigil-cameras\r\n"   # the v0.5.3 wire bytes
                self.assertEqual(sent, [first % 1 + "\r\n", first % 2 +
                                        f'Authorization: Digest username="u", realm="r", nonce="n", uri="rtsp://x/", response="{response}"\r\n\r\n'])

    def test_a_401_on_a_session_that_never_authenticated_reconnects(self):
        r, sent = self.rtsp()
        r.auth = None
        self.due(r)
        with self.assertRaises(campub.RtspError):
            r.answered(self.stale(1, "new"))


if __name__ == "__main__":
    unittest.main()
