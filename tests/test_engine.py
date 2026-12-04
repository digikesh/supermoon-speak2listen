"""The call flow (brief section 2), with a fake clock, fake audio, fake mic and fake hook
events. engine.step(now) is called every 20 ms of fake time, so nothing waits for real.

Most tests use a scripted listener (FakeListener) to get to any stage quickly; the first
test walks the whole flow with the real s2l/listener.py and fake speech."""
import math
import queue
import random
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from s2l import config
from s2l.engine import (CONSENT, ECHO_MURMUR, IDLE, INTRO, PARKED, RESET, TALKING,
                        WAIT_PRESS, Engine)
from s2l.hook import HANGUP, HOLD, PICKUP, RELEASE, RESUME, TAP, Event
from s2l.listener import Reply
from s2l.store import Store

STEP = 0.02
LINES = {"mmhmm": ["1", "2", "soft_1", "soft_2"], "uhhuh": ["1", "soft_1"],
         "mm": ["1", "soft_1"], "yeah": ["1"], "isee": ["1"], "okay": ["1"], "right": ["1"],
         "goon": ["1"], "keepgoing": ["1"], "tellmemore": ["1"], "listening": ["1"],
         "andthen": ["1"], "mm_goon": ["1"], "yeah_goon": ["1"]}
LENGTHS = {"consent": 3.0, "intro": 12.0, "repeat": 5.0}   # anything else: 0.6 s


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Handle:
    def __init__(self, clock, secs):
        self.clock, self.end, self.killed = clock, clock() + secs, False
        self.started = clock()

    def poll(self):
        return 0 if self.clock() >= self.end else None

    def kill(self, fade_s=0.015):
        self.killed, self.end = True, min(self.end, self.clock() + fade_s)


class FakeAudio:
    simulated, speed = True, 1.0   # files need not exist

    def alive(self):
        return True

    def __init__(self, clock):
        self.clock, self.played, self.ops, self.handles = clock, [], [], {}

    def play(self, path, duck=False, gain_db=0.0):
        name = Path(path).stem
        self.played.append((name, round(gain_db, 1), self.clock()))
        h = self.handles[name] = Handle(self.clock, LENGTHS.get(name, 0.6))
        return h

    def record(self, path, max_s=None, period_ms=None):
        self.ops.append(("record", Path(path).name))
        return None

    def __getattr__(self, op):   # rest, ambience, echo_*, murmur_*, hush, live
        return lambda *a: self.ops.append((op, *a, self.clock()))

    def op_times(self, name):
        return [o[-1] for o in self.ops if o[0] == name]


class FakeMic:
    """48 kHz PCM in fake real time: a voiced tone at -20 dBFS while talking(t) is true."""

    def __init__(self, clock, talking=lambda t: False):
        self.clock, self.talking, self.n = clock, talking, 0

    def __call__(self, path):
        self.t = self.clock()
        return self

    def read(self):
        k = int((self.clock() - self.t) * 48000)
        self.t += k / 48000
        i = np.arange(self.n, self.n + k)
        self.n += k
        x = np.full(k, 0.0)
        if k and self.talking(self.t):
            ph = 2 * math.pi * 180 * i / 48000
            x = 4000 * (np.sin(ph) + 0.3 * np.sin(2 * ph))
        return x.astype("<i2").tobytes()


class Recorder:
    """Fake LED client / analytics / hook: remembers every call."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def call(*a, **k):
            self.calls.append((name, a, k))
            return "sid1" if name == "start" else None
        return call

    def named(self, name):
        return [(a, k) for n, a, k in self.calls if n == name]

    def events(self, ev=None):
        return [k for n, a, k in self.calls if n == "event" and (ev is None or a[0] == ev)]


class FakeListener:
    """Replies one after another once `go` is set: 8 replies, then stage 9."""

    def __init__(self, cfg, lines, rng=None):
        self.voice, self.stage, self.go, self.waiting = "mid", 0, False, False
        self.pedal, self.chunks, self.events = [], 0, []

    finished = property(lambda self: self.stage >= 8)

    def led_level(self):
        return [1, 1, 1, 1, 1, .75, .5, .28, .1, 0][self.stage]

    def chunk(self, t, prob, x):
        self.chunks += 1

    def set_pedal(self, down):
        self.pedal.append(down)

    def tick(self, t):
        if not self.go or self.waiting:
            return None
        if self.stage == 8:
            self.stage = 9
            self.events.append({"ev": "stage", "stage": 9, "why": "no_reply"})
            return None
        self.waiting = True
        return Reply("mmhmm", "1", "backchannel", self.stage + 1, [0, 0, 0, 0, -4, -8, -13,
                     -22][self.stage], "slow", 1.5, 1.5, 0.6, self.voice, "normal")

    def played(self, reply, t0, t1):
        self.waiting, self.stage = False, self.stage + 1

    def pop_events(self):
        ev, self.events = self.events, []
        return ev

    def stats(self):
        return {"talk_s": 12.0, "speech_runs": 3}


class Base(unittest.TestCase):
    listener = FakeListener

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        cfg = self.cfg = config.load(None)
        cfg["paths"]["data_dir"] = str(self.d)
        cfg["recording"]["min_free_mb"] = 1
        cfg["echo"]["coupling_db"] = -30.0   # measured: the echo may run
        self.clock = Clock()
        self.audio = FakeAudio(self.clock)
        self.talk = lambda t: False
        self.mic = FakeMic(self.clock, lambda t: self.talk(t))
        self.leds, self.an, self.hook, self.q = Recorder(), Recorder(), Recorder(), queue.Queue()
        self.beds = [Path("bed_1.wav"), Path("bed_2.wav")]
        self.eng = Engine(cfg, self.audio, Store(cfg), self.q, random.Random(1), self.clock,
                          leds=self.leds, analytics=self.an, hook=self.hook, mic=self.mic,
                          make_listener=self.listener, lines=LINES, spawn=lambda fn: fn())
        self.eng._beds = lambda: list(self.beds)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def run_for(self, secs):
        for _ in range(int(round(secs / STEP))):
            self.clock.t += STEP
            self.eng.step(self.clock.t)

    def until(self, state, limit=600):
        for _ in range(int(limit / STEP)):
            if self.eng.state == state:
                return self.clock.t
            self.run_for(STEP)
        self.fail(f"never reached {state}: {self.eng.history}")

    def ev(self, kind, t=None):
        self.q.put(Event(kind, self.clock.t if t is None else t))
        self.run_for(STEP)

    def press(self):
        self.ev(TAP)

    def hold(self, secs, talking=False):
        """Pedal held by hand for secs (HOLD at 1.2 s), then let go."""
        t0, old = self.clock.t, self.talk
        if talking:
            self.talk = lambda t: True
        self.run_for(1.2)
        self.ev(HOLD, t0)
        self.run_for(secs - 1.2)
        self.ev(RELEASE)
        self.talk = old

    def hang_up(self):
        t0 = self.clock.t
        self.run_for(1.2)
        self.ev(HOLD, t0)
        self.run_for(8.8)
        self.ev(HANGUP)

    def to_talking(self):
        self.ev(PICKUP)
        self.until(WAIT_PRESS)
        self.press()
        self.assertEqual(self.eng.state, TALKING)

    def to_echo(self):
        self.to_talking()
        self.eng.s.listener.go = True
        self.talk = lambda t: int(t) % 10 < 5   # keeps speaking now and then: no timeout
        return self.until(ECHO_MURMUR)

    def ends(self):
        return [a[0] for a, k in self.an.named("end")]

    def layer(self, name):
        """(args..., time) of every call of one mixer op, without the op name."""
        return [o[1:] for o in self.audio.ops if o[0] == name]

    def walk_stages(self):
        """FakeListener from the press to stage 9: {stage: first time it was reached}."""
        self.to_talking()
        lst, seen = self.eng.s.listener, {}
        lst.go = True
        self.talk = lambda t: int(t) % 10 < 5
        while lst.stage < 9:
            self.run_for(STEP)
            seen.setdefault(self.eng.s.stage, self.clock.t)
        return seen


class FlowTests(Base):
    def test_pickup_consent_intro_wait(self):
        self.ev(PICKUP)
        self.assertEqual(self.eng.state, CONSENT)
        self.assertEqual(self.audio.played, [])                  # a quiet moment first
        self.run_for(self.cfg["flow"]["consent_delay_s"] + 0.1)
        self.assertEqual(self.audio.played[0][0], "consent")
        self.assertEqual(self.an.named("start")[0][0], ("lift",))
        self.assertIn(("record", "sid1.wav"), self.audio.ops)   # the mic is live from pickup
        t_intro = self.until(INTRO)
        self.run_for(self.cfg["flow"]["pickup_lead_s"] + 0.1)   # soundscape lead-in
        self.assertEqual(self.audio.played[1][0], "intro")
        self.assertGreaterEqual(self.audio.played[1][2] - t_intro, 1.4)
        t_wait = self.until(WAIT_PRESS)
        self.assertEqual(self.an.events("intro_done")[0]["cut"], False)
        self.run_for(20.1)
        self.assertEqual([p[0] for p in self.audio.played].count("repeat"), 1)
        self.run_for(60)
        self.assertEqual([p[0] for p in self.audio.played].count("repeat"), 1)  # once only
        self.assertEqual(self.eng.state, WAIT_PRESS)
        self.assertGreater(self.clock.t - t_wait, 80)

    def test_whole_ending_timeline(self):
        self.to_talking()
        lst = self.eng.s.listener
        lst.go = True
        self.talk = lambda t: int(t) % 10 < 5
        while lst.stage < 9:
            self.run_for(STEP)
        t9 = self.clock.t
        gains = [g for n, g, _ in self.audio.played if n == "mmhmm_1"]
        self.assertEqual(gains, [0, 0, 0, 0, -4, -8, -13, -22])   # the stage gains, applied
        levels = [a for a, k in self.leds.named("level")]
        self.assertEqual(levels[-1], (0, 12.0))                    # the last glide: 12 s
        self.assertIn((0.75, 8.0), levels)
        t_echo = self.until(ECHO_MURMUR)
        self.assertAlmostEqual(t_echo - t9, 12.0, delta=0.1)
        self.assertEqual(self.audio.op_times("echo_gain")[-1], t_echo)   # up to full
        self.assertEqual(self.an.events("echo_start"), [{"stage": 3, "db": -20.0}])
        self.assertEqual(len(self.audio.op_times("murmur_bed")), 1)   # low since stage 4
        self.run_for(9.5)
        self.assertLess(self.audio.op_times("murmur_gain")[-1], t_echo)
        self.run_for(1.0)
        self.assertAlmostEqual(self.audio.op_times("murmur_gain")[-1] - t_echo, 10.0,
                               delta=0.05)
        self.assertEqual(len(self.audio.op_times("murmur_bed")), 1)
        self.assertEqual(self.an.events("stage"), [{"stage": 9, "why": "no_reply"}])
        self.run_for(60)
        self.assertEqual(self.eng.state, ECHO_MURMUR)              # stays until the hang-up
        self.hang_up()
        self.assertEqual(self.eng.history[-2:], [RESET, IDLE])
        self.assertEqual(self.leds.named("level")[-1][0], (1.0, 6.0))
        self.assertEqual(self.ends(), ["hangup"])
        end = self.an.named("end")[0][1]
        self.assertEqual(end["held_s"], 10.0)
        self.assertEqual(end["talk_time_s"], 12.0)
        self.assertGreater(end["echo_s"], 60)
        self.assertGreater(end["murmur_s"], 50)
        self.assertIn(("murmur_stop", 0.3), [o[:2] for o in self.audio.ops])

    def test_empty_pool_no_murmur_nothing_else_changes(self):
        self.beds = []
        t_echo = self.to_echo()
        self.run_for(15)
        self.assertEqual(self.audio.op_times("murmur_bed"), [])
        self.assertEqual(self.audio.op_times("echo_gain")[-1], t_echo)
        self.assertEqual(self.an.events("murmur_start"), [{"skipped": True, "why": "no_bed"}])
        self.assertEqual(self.eng.state, ECHO_MURMUR)

    def test_echo_off_until_measured_murmur_still_comes(self):
        self.cfg["echo"]["coupling_db"] = -99.0
        with self.assertLogs("s2l.engine", "WARNING") as logs:
            t_echo = self.to_echo()
            self.run_for(11)
        self.assertEqual(self.audio.op_times("echo_gain"), [])
        self.assertEqual(self.an.events("echo_start"), [])
        self.assertFalse(self.eng.s.echo_on)
        self.assertNotIn("live", [o[0] for o in self.audio.ops])   # no mic fed to it
        self.assertEqual(sum("echo stays off" in m for m in logs.output), 1)   # one warning
        self.assertLess(self.audio.op_times("murmur_bed")[0], t_echo)   # low from stage 4
        self.assertAlmostEqual(self.audio.op_times("murmur_gain")[-1] - t_echo, 10,
                               delta=0.05)

    def test_echo_and_murmur_creep_in_with_the_stages(self):
        seen = self.walk_stages()
        t_echo = self.until(ECHO_MURMUR)
        self.run_for(11)
        echo = self.layer("echo_gain")
        self.assertEqual([e[:2] for e in echo], [(-20.0, 6.0), (-11.0, 6.0), (0.0, 30.0)])
        self.assertEqual([e[2] for e in echo], [seen[3], seen[4], t_echo])
        mur = self.layer("murmur_gain")
        self.assertEqual([m[:2] for m in mur], [(-12.0, 6.0), (0.0, 30.0)])
        self.assertEqual(mur[0][2], seen[4])
        self.assertAlmostEqual(mur[1][2] - t_echo, 10.0, delta=0.05)
        self.assertEqual(self.audio.op_times("murmur_bed"), [seen[4]])
        self.assertEqual(self.an.events("echo_start"), [{"stage": 3, "db": -20.0}])
        self.assertEqual([e.get("stage") for e in self.an.events("murmur_start")], [4])

    def test_echo_feeds_from_its_first_stage_without_a_reset(self):
        self.to_talking()
        lst = self.eng.s.listener
        lst.go = True
        self.talk = lambda t: int(t) % 10 < 5
        while self.eng.s.stage < 3:
            self.assertFalse(self.eng.s.echo_on)
            self.run_for(STEP)
        self.run_for(1.0)
        self.assertEqual(self.eng.state, TALKING)
        self.assertTrue(self.eng.s.echo_on)
        self.assertIn("live", [o[0] for o in self.audio.ops])   # the mic goes to the echo
        self.assertEqual(len(self.audio.op_times("echo_reset")), 1)   # only at the pickup

    def test_from_stage_zero_keeps_the_old_ending(self):
        self.cfg["echo"]["from_stage"] = self.cfg["murmur"]["from_stage"] = 0
        t_echo = self.to_echo()
        self.run_for(11)
        self.assertEqual(self.layer("echo_gain"), [(0.0, 30.0, t_echo)])
        self.assertAlmostEqual(self.audio.op_times("murmur_bed")[0] - t_echo, 10, delta=0.05)

    def test_hang_up_from_every_state(self):
        for reach in (CONSENT, INTRO, WAIT_PRESS, TALKING, ECHO_MURMUR):
            self.setUp()
            if reach == ECHO_MURMUR:
                self.to_echo()
            elif reach == TALKING:
                self.to_talking()
            else:
                self.ev(PICKUP)
                self.until(reach)
            self.hang_up()
            self.assertEqual(self.eng.state, IDLE, reach)
            self.assertEqual(self.ends(), ["hangup"], reach)
            self.assertIn("hush", [o[0] for o in self.audio.ops])
            self.assertIsNone(self.eng.s)
            self.tearDown()

    def test_holding_and_talking_changes_nothing(self):
        for state in (TALKING, ECHO_MURMUR):
            self.setUp()
            self.to_echo() if state == ECHO_MURMUR else self.to_talking()
            self.hold(20, talking=True)
            self.assertEqual(self.eng.state, state)
            alive = self.hook.named("keep_alive")
            self.assertGreater(len(alive), 100)    # the hang-up timer kept restarting
            self.assertEqual(self.an.events("pedal")[-1]["speech_during"], True)
            self.assertEqual(self.an.events("pedal")[-1]["held_s"], 20.0)
            self.tearDown()

    def test_a_held_pedal_is_passed_to_the_listener(self):
        self.to_talking()
        self.hold(3)
        self.assertEqual(self.eng.s.listener.pedal, [False, True, False])

    def test_close_speech_before_the_press_also_keeps_the_hold_alive(self):
        self.ev(PICKUP)
        self.talk = lambda t: True
        self.run_for(1.0)
        self.assertTrue(self.hook.named("keep_alive"))
        self.talk = lambda t: False
        n = len(self.hook.named("keep_alive"))
        self.run_for(1.0)
        self.assertEqual(len(self.hook.named("keep_alive")), n)   # silence: no keep-alive

    def test_no_press_timeout_parks(self):
        self.ev(PICKUP)
        t = self.until(WAIT_PRESS)
        t_park = self.until(PARKED)
        self.assertAlmostEqual(t_park - t, 120, delta=0.1)
        self.assertEqual(self.ends(), ["timeout_no_press"])
        self.assertEqual(self.leds.named("level")[-1][0], (1.0, 6.0))

    def test_no_speech_timeout_parks(self):
        self.to_talking()
        t = self.clock.t
        self.talk = lambda x: x < t + 5
        t_park = self.until(PARKED)
        self.assertAlmostEqual(t_park - (t + 5), 120, delta=0.2)
        self.assertEqual(self.ends(), ["timeout_no_speech"])

    def test_press_in_the_first_4_s_of_the_intro_only_thocks(self):
        self.ev(PICKUP)
        self.until(INTRO)
        self.run_for(1.6)        # lead-in done, intro playing
        self.press()
        self.run_for(1.0)
        self.assertEqual(self.eng.state, INTRO)
        self.run_for(3.0)
        self.press()             # now past 4 s: cuts the intro
        self.assertEqual(self.eng.state, TALKING)
        self.assertTrue(self.audio.handles["intro"].killed)
        self.assertEqual(self.an.events("intro_done"), [{"cut": True, "voice": "mid"}])

    def test_press_during_the_consent_does_nothing(self):
        self.ev(PICKUP)
        self.press()
        self.assertEqual(self.eng.state, CONSENT)

    def test_a_long_hold_counts_as_the_press_on_release(self):
        self.ev(PICKUP)
        self.until(WAIT_PRESS)
        self.hold(3)
        self.assertEqual(self.eng.state, TALKING)

    def test_presses_after_the_start_only_thock(self):
        self.to_talking()
        for _ in range(6):
            self.press()
            self.run_for(0.5)
        self.assertEqual(self.eng.state, TALKING)
        self.assertEqual(len(self.an.events("pedal")), 6)
        self.assertEqual(self.eng.history.count(TALKING), 1)

    def test_parked_press_starts_a_fresh_session(self):
        self.ev(PICKUP)
        self.until(PARKED)
        self.press()
        self.assertEqual(self.eng.state, CONSENT)
        self.assertEqual(self.an.named("start")[-1][0], ("rearm",))

    def test_hang_up_while_parked_goes_idle(self):
        self.ev(PICKUP)
        self.until(PARKED)
        self.hang_up()
        self.assertEqual(self.eng.state, IDLE)
        self.assertEqual(self.ends(), ["timeout_no_press"])   # the session ended at PARKED

    def test_crash_restart_mid_call_is_parked(self):
        self.ev(RESUME)
        self.assertEqual(self.eng.state, PARKED)
        self.assertIsNone(self.eng.s)

    def test_no_consent_when_switched_off(self):
        self.cfg["flow"]["consent"] = False
        self.ev(PICKUP)
        self.assertEqual(self.eng.state, INTRO)

    def test_missing_listener_module_still_walks(self):
        self.eng.make_listener = lambda *a, **k: 1 / 0
        self.to_talking()
        self.run_for(5)
        self.assertEqual(self.eng.state, TALKING)

    def test_quit_ends_the_session(self):
        import threading
        self.to_talking()
        self.q.put(Event("quit", self.clock.t))
        self.eng.run(threading.Event())
        self.assertEqual(self.ends(), ["service_stop"])


class RealListenerTests(Base):
    """The whole flow with the real listener: speak 3 s, pause 3 s, again and again."""
    listener = None

    def setUp(self):
        from s2l.listener import Listener
        self.listener = Listener
        super().setUp()

    def test_full_walk(self):
        self.to_talking()
        t0 = self.clock.t
        self.talk = lambda t: (t - t0) % 6 < 3
        self.until(ECHO_MURMUR, limit=900)
        replies = self.an.events("reply")
        self.assertEqual(len(replies), 8)
        self.assertEqual([r["stage"] for r in replies], list(range(1, 9)))
        self.assertEqual([round(r["gain_db"]) <= 0 for r in replies], [True] * 8)
        self.assertEqual(self.leds.named("level")[-1][0], (0.0, 12.0))
        self.run_for(11)
        self.assertTrue(self.audio.op_times("murmur_bed"))
        self.hang_up()
        self.assertEqual(self.eng.state, IDLE)
        end = self.an.named("end")[0][1]
        self.assertGreater(end["talk_time_s"], 20)
        self.assertGreater(end["speech_runs"], 8)


class TestButtonTests(Base):
    """The status page's test buttons, with the real listener."""
    listener = None

    def setUp(self):
        from s2l.listener import Listener
        self.listener = Listener
        super().setUp()

    def btn(self, action):
        self.eng.test(action)
        self.run_for(STEP)

    def test_buttons_walk_the_states(self):
        self.btn("pickup")
        self.assertEqual(self.eng.state, CONSENT)
        self.btn("talk")
        self.assertEqual(self.eng.state, TALKING)
        self.talk = lambda t: int(t) % 10 < 5    # no no-speech timeout
        self.btn("reply")
        self.assertEqual([r["stage"] for r in self.an.events("reply")], [1])
        self.run_for(4)
        self.btn("stage3")
        self.assertEqual(self.eng.s.listener.stage, 3)
        self.run_for(1)
        self.btn("reply")
        self.assertEqual(self.an.events("reply")[-1]["stage"], 4)
        self.btn("ending")
        self.until(ECHO_MURMUR)
        self.btn("murmur")
        self.run_for(1)
        self.assertTrue(self.audio.op_times("murmur_bed"))
        self.btn("hangup")
        self.assertEqual(self.eng.state, IDLE)

    def test_stage_buttons_set_and_fade_the_echo_and_murmur(self):
        self.btn("talk")
        self.talk = lambda t: int(t) % 10 < 5
        self.btn("stage3")
        self.run_for(STEP)
        self.assertEqual(self.layer("echo_gain")[-1][:2], (-20.0, 6.0))
        self.assertEqual(self.layer("murmur_bed"), [])
        self.btn("stage4")
        self.run_for(STEP)
        self.assertEqual(self.layer("echo_gain")[-1][:2], (-11.0, 6.0))
        self.assertEqual(self.layer("murmur_gain")[-1][:2], (-12.0, 6.0))
        self.btn("stage1")   # back below: both fade out
        self.run_for(STEP)
        self.assertEqual(self.layer("echo_mute")[-1][:1], (6.0,))
        self.assertEqual(self.layer("murmur_stop")[-1][:1], (6.0,))
        self.assertFalse(self.eng.s.echo_on)
        self.assertIsNone(self.eng.s.murmur_t)
        self.btn("stage4")   # and in again, straight to the stage-4 levels
        self.run_for(STEP)
        self.assertEqual(self.layer("echo_gain")[-1][:2], (-11.0, 6.0))
        self.assertEqual(len(self.layer("murmur_bed")), 2)
        self.assertEqual(len(self.an.events("echo_start")), 1)   # once per session
        self.btn("ending")
        self.until(ECHO_MURMUR)
        self.assertEqual(self.layer("echo_gain")[-1][:2], (0.0, 30.0))

    def test_stage_button_starts_a_call(self):
        self.btn("stage2")
        self.assertEqual(self.eng.state, TALKING)
        self.assertEqual(self.eng.s.listener.stage, 2)

    def test_unknown_button_refused(self):
        with self.assertRaises(ValueError):
            self.eng.test("rm -rf")


if __name__ == "__main__":
    unittest.main()
