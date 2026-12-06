import argparse
import contextlib
import datetime
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import flight

WALL = 1_700_000_000_000


class FlightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="flight-test-")
        self.path = os.path.join(self.tmp, "flight-20251206-110000.jsonl")
        rows = [
            {"t": "clock", "tsUs": 1_000_000, "wallMs": WALL},
            {"t": "clock", "tsUs": 2_000_000, "wallMs": WALL + 1000},
            {"t": "hello", "tsUs": 1_000_000, "transport": "wifi",
             "widthPx": 2400, "heightPx": 1600, "tilesX": 2, "tilesY": 2,
             "fps": 60, "hybrid": True, "dynamic": False,
             "rungs": ["1632x1088"], "tabMax": 8000, "tabUp": 3000,
             "encMax": 6000, "latMax": 40000},
            {"t": "cap", "ptsUs": 1_100_000, "dispUs": 1_090_000, "cbUs": 1_095_000},
            {"t": "dec", "tsUs": 1_100_500, "capUs": 1_095_000, "scPtsUs": 1_100_000,
             "nRects": 2, "area": 0.1, "bb": 0.2, "box": [0, 0, 10, 10],
             "full": False, "unk": False, "p": 1, "a": 0.05, "cls": 1,
             "rep": "n", "why": "content", "blBytes": 0,
             "pN": [1000, 2000, 3000], "pS": [[1000, 2000, 3000]],
             "wire": 100.0, "skips": 0, "blBad": False},
            {"t": "sent", "pts": 1_100_000, "scPtsUs": 1_100_000, "capUs": 1_095_000,
             "encStartUs": 1_100_600, "cutDoneUs": 1_101_600, "encDoneUs": 1_105_000,
             "sendStartUs": 1_105_000, "sendDoneUs": 1_108_000, "bytes": 1000,
             "wireBytes": 900, "dirtyBytes": 800, "mask": 1, "key": True,
             "blFrames": 0, "blBytes": 0, "rep": "n"},
            {"t": "sync", "hostSendUs": 1_100_000, "tabletUs": 5_000_000,
             "hostRecvUs": 1_110_000, "rttUs": 10000},
            {"t": "pres", "pts": 1_100_000, "ackRecvUs": 1_120_000,
             "tabPresentUs": 5_010_000, "tabRecvFirstUs": 5_001_000,
             "recvSpanUs": 2000, "inputWaitUs": 1000, "decodeUs": 3000,
             "presentHoldUs": 4000, "inc": False, "key": True, "late": False,
             "tilesPres": 4, "tilesExp": 4, "inFlight": 1},
            {"t": "sent", "pts": 1_300_000, "scPtsUs": 1_300_000, "capUs": 1_295_000,
             "encStartUs": 1_300_000, "cutDoneUs": 1_300_000, "encDoneUs": 1_305_000,
             "sendStartUs": 1_305_000, "sendDoneUs": 1_308_000, "bytes": 400,
             "wireBytes": 380, "dirtyBytes": 300, "mask": 1, "key": False,
             "blFrames": 1, "blBytes": 10, "rep": "s0", "scaleUs": 1500},
            {"t": "mark", "tsUs": 1_150_000, "wallMs": WALL + 150, "text": "scroll test"},
            {"t": "dec", "tsUs": 1_199_000, "capUs": 1_199_000, "scPtsUs": 1_198_000,
             "nRects": 0, "area": 0.0, "bb": 0.0, "box": None, "full": False,
             "unk": True, "p": 0, "a": 0.0, "cls": 0, "rep": "s0", "why": "still",
             "pN": None, "pS": [[1000, 2000, 3000]]},
            {"t": "switch", "tsUs": 1_200_000, "from": "n", "to": "s0", "reason": "still"},
            {"t": "cur", "tsUs": 2_200_050, "ph": "move", "n": 3, "x": 0.5, "y": 0.5},
            {"t": "switch", "tsUs": 2_200_000, "from": "s0", "to": "n", "reason": "content"},
            {"t": "switch", "tsUs": 3_200_000, "from": "n", "to": "s1", "reason": "touch"},
            {"t": "touch", "tsUs": 3_200_200, "ph": "down", "n": 1, "x": 0.5, "y": 0.5},
        ]
        with open(self.path, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")
            handle.write('{"t":"sent","pts":')

    def tearDown(self):
        for name in os.listdir(self.tmp):
            os.unlink(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def test_clock_mapping(self):
        clock = flight.ClockMap([(1_000_000, WALL), (2_000_000, WALL + 1000)])
        self.assertAlmostEqual(clock.wall_ms(1_500_000), WALL + 500)
        self.assertAlmostEqual(clock.host_us(WALL + 500), 1_500_000)

    def test_frames_join_and_stages(self):
        meta = flight.scan_inputs([self.path])
        events, frames = flight.read_data([self.path], meta["clock"], 0, 10_000_000)
        self.assertEqual(len(frames), 2)
        frame = [f for f in frames if f.pts == 1_100_000][0]
        self.assertTrue(frame.presented)
        expected = {
            "capLag": 5.0, "queue": 5.5, "cut": 1.0, "encode": 3.4, "send": 3.0,
            "wire": 1.0, "recvSpan": 2.0, "inputWait": 1.0, "decode": 3.0,
            "composite": 4.0, "e2e": 20.0, "glass": 25.0,
        }
        for stage, value in expected.items():
            self.assertAlmostEqual(flight.frame_stage(frame, stage), value, msg=stage)
        self.assertIsNone(flight.frame_stage(frame, "scale"))
        bare = [f for f in frames if f.pts == 1_300_000][0]
        self.assertFalse(bare.presented)
        self.assertEqual(bare.rep, "s0")
        self.assertEqual(flight.frame_stage(bare, "cut"), 0.0)
        self.assertAlmostEqual(flight.frame_stage(bare, "scale"), 1.5)
        self.assertIsNone(flight.frame_stage(bare, "capLag"))

    def test_truncated_line_is_skipped(self):
        meta = flight.scan_inputs([self.path])
        _, frames = flight.read_data([self.path], meta["clock"], 0, 10_000_000)
        self.assertEqual(len(frames), 2)

    def test_clockless_file_maps_last_time_to_mtime(self):
        path = os.path.join(self.tmp, "flight-20251206-120500.jsonl")
        rows = [
            {"t": "hello", "tsUs": 5_000_000},
            {"t": "sent", "pts": 5_000_000, "scPtsUs": 5_000_000, "capUs": 4_999_000,
             "encStartUs": 5_000_000, "cutDoneUs": 5_000_000, "encDoneUs": 5_001_000,
             "sendStartUs": 5_001_000, "sendDoneUs": 5_002_000, "bytes": 1,
             "blBytes": 0, "key": False, "rep": "n"},
        ]
        with open(path, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")
        stamp = 1_700_000_000
        os.utime(path, (stamp, stamp))
        meta = flight.scan_inputs([path])
        self.assertAlmostEqual(meta["clock"].wall_ms(5_002_000), stamp * 1000)
        self.assertAlmostEqual(meta["clock"].wall_ms(5_000_000), stamp * 1000 - 2)

    def test_range_parsing(self):
        self.assertEqual(flight.parse_duration("5m"), 300000)
        self.assertEqual(flight.parse_duration("30s"), 30000)
        self.assertEqual(flight.parse_duration("1h"), 3600000)
        meta = flight.scan_inputs([self.path])
        last = argparse.Namespace(last=300000, from_=None, to=None, around=None,
                                  window=None, mark=None)
        start, end = flight.resolve_range(last, meta)
        self.assertEqual(end, int(meta["end"]))
        self.assertEqual(start, int(meta["end"]) - 300000)
        mark = argparse.Namespace(last=None, from_=None, to=None, around=None,
                                  window=None, mark="scroll")
        start, end = flight.resolve_range(mark, meta)
        self.assertEqual(end - start, 60000)
        self.assertEqual((start + end) // 2, WALL + 150)
        around = argparse.Namespace(last=None, from_=None, to=None, around="11:00:05",
                                    window=30000, mark=None)
        start, end = flight.resolve_range(around, meta)
        base = datetime.datetime.fromtimestamp(meta["end"] / 1000)
        self.assertEqual(end - start, 30000)
        self.assertEqual((start + end) // 2, flight.parse_wall_clock("11:00:05", base))
        from_to = argparse.Namespace(last=None, from_="11:00:00", to="11:05:00",
                                     around=None, window=None, mark=None)
        start, end = flight.resolve_range(from_to, meta)
        self.assertEqual(end - start, 300000)

    def test_switch_classification(self):
        meta = flight.scan_inputs([self.path])
        events, _ = flight.read_data([self.path], meta["clock"], 0, 10_000_000)
        switches = flight.classify_switches(events)
        self.assertEqual([s["cls"] for s in switches], ["still", "cursor-only", "touch"])
        self.assertEqual(switches[0]["dec"].nRects, 0)

    def test_view_writes_html(self):
        output = os.path.join(self.tmp, "view.html")
        code = flight.main(["view", "--file", self.path, "-o", output])
        self.assertEqual(code, 0)
        with open(output, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("<!DOCTYPE html>", text)
        self.assertIn("const DATA=", text)
        self.assertIn('"startMs"', text)
        self.assertIn('"fps"', text)
        self.assertIn('"stages"', text)

    def test_summary_and_frames_run(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(flight.main(["summary", "--file", self.path]), 0)
            self.assertIn("range:", out.getvalue())
            self.assertIn("switches:", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(flight.main(["frames", "--file", self.path, "--csv"]), 0)
        self.assertTrue(out.getvalue().startswith("time,pts,rep,presented,"))
        self.assertEqual(len(out.getvalue().strip().splitlines()), 3)


if __name__ == "__main__":
    unittest.main()
