import csv
import io
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from s2l.analytics import Analytics, read_events

T0 = time.mktime((2026, 12, 4, 10, 0, 0, 0, 0, -1))


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


def scripted(a, clk, stages=9, why="hangup"):
    """One visitor: consent, intro, press, speech, replies up to `stages`, echo, hang-up."""
    sid = a.start("lift")
    clk.now += 4; a.event("consent_played", cut=False)
    clk.now += 12; a.event("intro_done", cut=False, voice="A")
    clk.now += 3; a.event("press", since_intro_s=3.0)
    clk.now += 1.5; a.event("first_speech", latency_s=1.5)
    for n in range(1, min(stages, 8) + 1):
        clk.now += 10; a.event("reply", stage=n, line="mm", kind="backchannel", lane="slow")
    clk.now += 2; a.event("reply_cancelled", gap_s=0.8, wait_s=1.2)
    clk.now += 2; a.event("pedal", state="TALKING", held_s=2.5, speech_during=True)
    if stages >= 9:
        clk.now += 5; a.event("stage", stage=9, why="stage_9")
        a.event("echo_start")
        clk.now += 40
    else:
        clk.now += 5
    return sid, a.end(why, held_s=10.0, talk_time_s=50.0, recording=None)


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.clk = Clock()
        self.a = Analytics(self.d, clock=self.clk)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_scripted_session_events_and_summary(self):
        sid, s = scripted(self.a, self.clk)
        ev = read_events(self.d / "analytics" / "events_20261204.jsonl")
        self.assertEqual([e["ev"] for e in ev][:5],
                         ["pickup", "consent_played", "intro_done", "press", "first_speech"])
        self.assertTrue(all(e["sid"] == sid for e in ev))
        self.assertEqual(ev[0]["t"], 0)
        self.assertEqual(ev[0]["via"], "lift")
        self.assertEqual(ev[0]["ts"], "2026-12-04T10:00:00")
        end = ev[-1]
        self.assertEqual((end["ev"], end["why"], end["held_s"]), ("end", "hangup", 10.0))
        self.assertEqual(s["duration_s"], 149.5)
        self.assertEqual(s["consent_s"], 4)
        self.assertTrue(s["pressed"])
        self.assertEqual(s["furthest_stage"], 9)
        self.assertEqual((s["replies"], s["cancelled"]), (8, 1))
        self.assertEqual(s["time_to_stage_5_s"], 70.5)
        self.assertEqual(s["echo_listen_s"], 40)
        self.assertEqual((s["pedal_presses_after_start"], s["pedal_holds"], s["longest_hold_s"]),
                         (1, 1, 2.5))
        self.assertEqual((s["voice"], s["talk_time_s"]), ("A", 50.0))
        self.assertIsNone(self.a.sid)

    def test_csv_one_row_per_session_and_daily(self):
        scripted(self.a, self.clk)
        self.clk.now += 60
        scripted(self.a, self.clk, stages=3, why="timeout_no_speech")
        self.clk.now += 60
        self.a.start("lift")          # still in progress
        out = self.a.export_csv(self.d / "sessions.csv")
        rows = list(csv.DictReader(io.StringIO(out.read_text())))
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["furthest_stage"] for r in rows], ["9", "3"])
        d = self.a.daily()
        self.assertEqual((d["pickups"], d["starts"], d["open"]), (3, 2, 1))
        self.assertEqual(d["funnel"]["stage_9"], 1)
        self.assertEqual(d["funnel"]["echo_30s"], 1)
        self.assertEqual(d["funnel"]["consent"], 2)
        self.assertEqual(d["endings"], {"hangup": 1, "timeout_no_speech": 1})
        self.assertEqual(d["hangup_stage"], {"9+": 1})
        self.assertEqual(d["by_hour"], {"10": 3})
        self.assertIsNotNone(d["median_duration_s"])

    def test_truncated_last_line_is_skipped(self):
        scripted(self.a, self.clk)
        self.clk.now += 30
        self.a.start("lift")
        p = self.d / "analytics" / "events_20261204.jsonl"
        with open(p, "a") as f:
            f.write('{"ts":"2026-12-04T10:05:00","t":3,"sid":"x","ev":"pre')   # power cut
        d = self.a.daily("20261204")
        self.assertEqual(d["pickups"], 2)
        self.assertEqual(d["endings"], {"hangup": 1})

    def test_background_event_outside_session(self):
        e = self.a.event("murmur_ingest", fragments_added=3, pool_fragments=10, pool_sessions=4)
        self.assertIsNone(e["sid"])
        self.assertIsNone(e["t"])
        self.assertEqual(self.a.daily()["murmur_ingest"]["pool_fragments"], 10)
        self.assertEqual(self.a.end("hangup"), {})

    def test_session_stays_in_its_start_day(self):
        self.clk.now = T0 + 14 * 3600 - 10   # 23:59:50
        self.a.start("lift")
        self.clk.now += 30
        self.a.end("hangup")
        lines = (self.d / "analytics" / "events_20261204.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(lines[-1])["ev"], "end")
        self.assertFalse((self.d / "analytics" / "events_20261205.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
