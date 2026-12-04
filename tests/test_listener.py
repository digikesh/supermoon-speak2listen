"""The listener, on scripted speech timelines (no Silero, no audio hardware)."""
import random
import unittest

import numpy as np

from s2l.listener import CHUNK_S, PLAIN, Listener, take_class

PLAIN_LINES = {n for n, _ in PLAIN}
WIDE_ONLY = {"yeah", "right", "okay", "i_see", "mmhmm_x2", "yeah_x2", "mm_x2"}
NUDGES = {"go_on", "keep_going", "and_then", "tell_me_more", "im_listening",
          "mm_go_on", "yeah_go_on", "really"}

# Kesh's recordings, one take each, plus "really" which must never play by default
LINES = {n: ["1"] for n in ("mmhmm", "uhhuh", "mm", "yeah", "right", "i_see", "oh", "go_on",
                            "keep_going", "and_then", "mm_go_on", "yeah_go_on", "really")}
# a fuller set with soft and full takes
RICH = {n: ["1", "2", "soft_1", "full_1"] for n in LINES}

NEUTRAL = {"pitch_move_st": 0.0, "low_pitch_ms": 0.0, "loud_z": 0.0, "rel_db": 0.0,
           "pitch_var": 0.0, "pitch_sd": 0.0, "filler": False, "level_db": -30.0}


class FakeProsody:
    """Stands in for the pitch tracker: the test says what the phrase end sounded like."""
    def __init__(self):
        self.cues = dict(NEUTRAL)

    def update(self, t, samples, speaking):
        pass

    def phrase_end_cues(self):
        return dict(self.cues)

    def stats(self):
        return {}


def cfg(**listener):
    base = {"output_latency_ms": 0}
    base.update(listener)
    return {"listener": base,
            "leds": {"stage_levels": [1.0, 1.0, 1.0, 1.0, 0.75, 0.50, 0.28, 0.10, 0.0]}}


class Sim:
    """Drives a Listener chunk by chunk; plays every reply for `play_s`."""
    def __init__(self, seed=0, lines=None, play_s=0.6, real_prosody=False, **listener):
        self.l = Listener(cfg(**listener), LINES if lines is None else lines,
                          rng=random.Random(seed))
        if not real_prosody:
            self.fake = self.l.prosody = FakeProsody()
        self.t = 0.0
        self.play_s = play_s
        self.replies = []          # (t, Reply)

    def step(self, prob, samples=None):
        self.t = round(self.t + CHUNK_S, 6)
        self.l.chunk(self.t, prob, samples)
        r = self.l.tick(self.t)
        if r is not None:
            self.replies.append((self.t, r))
            self.l.played(r, self.t, self.t + self.play_s)
        return r

    def speak(self, secs, samples=None):
        for _ in range(int(round(secs / CHUNK_S))):
            self.step(0.9, samples)

    def quiet(self, secs, samples=None):
        got = []
        for _ in range(int(round(secs / CHUNK_S))):
            r = self.step(0.05, samples)
            if r is not None:
                got.append(r)
        return got

    def warm(self, secs=16.0, pause=0.5):
        """Talk past the warm-up with `pause` s mid-sentence breaths (no reply fits in them),
        then pause for one reply so the next phrase starts fresh: stage 1 used, and the
        visitor's pauses learned (0.5 s breaths: median pause ~0.51 s, safe wait ~0.66 s)."""
        n = 0
        while n < secs:
            self.speak(2.0)
            self.quiet(pause)
            n += 2.0
        self.speak(2.0)
        assert len(self.quiet(4.0)) == 1
        self.replies.clear()
        self.l.pop_events()

    def phrase(self, secs, cues=None, pause=4.0):
        """One phrase ending with the given cues, then a pause; returns replies in it."""
        if cues is not None:
            self.fake.cues = {**NEUTRAL, **cues}
        self.speak(secs)
        return self.quiet(pause)


FAST_CUES = {"pitch_move_st": -3.0, "loud_z": 0.5}     # a clear fall, trailing off


def fast_wait(l):
    """The fast lane's wait for this listener's learned tempo (output latency 0)."""
    c = l.c
    return min(l.safe_wait(), max(c["end_wait_min_s"], l.median_pause() + c["safe_margin_s"]))


class Lanes(unittest.TestCase):
    def test_safe_wait_learns_their_mid_sentence_pauses(self):
        s = Sim()
        self.assertAlmostEqual(s.l.safe_wait(), 1.0)            # default until 4 are known
        s.warm()                                                 # 0.5 s breaths
        self.assertAlmostEqual(s.l.safe_wait(), 0.512 + 0.15, delta=0.02)
        slow = Sim()
        slow.warm(pause=1.3)                                     # long thinker: up to the cap
        self.assertAlmostEqual(slow.l.safe_wait(), 1.3 + 0.15, delta=0.04)
        fast = Sim()
        fast.warm(pause=0.25)                                    # quick breaths: the floor
        self.assertAlmostEqual(fast.l.safe_wait(), 0.6)

    def test_fast_lane_on_falling_pitch_with_support(self):
        s = Sim()
        s.warm()
        r = s.phrase(2.5, FAST_CUES)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0].lane, "fast")
        self.assertAlmostEqual(r[0].wait_s, fast_wait(s.l), delta=0.002)
        self.assertLessEqual(r[0].wait_s, s.l.safe_wait() + 1e-9)
        self.assertGreaterEqual(r[0].wait_s, 0.45)
        self.assertGreaterEqual(r[0].gap_s, r[0].wait_s)
        self.assertLess(r[0].gap_s, r[0].wait_s + CHUNK_S + 1e-6)

    def test_fast_wait_floor_and_safe_ceiling(self):
        # very quick breaths: safe is the 0.6 s floor, the fast wait the 0.45 s floor
        s = Sim()
        s.warm(pause=0.25)
        r = s.phrase(2.5, FAST_CUES)[0]
        self.assertEqual(r.lane, "fast")
        self.assertAlmostEqual(r.wait_s, 0.45, delta=0.002)
        # all pauses alike: median + margin equals safe, so the fast lane is never sooner
        s = Sim()
        s.warm(pause=0.9)
        r = s.phrase(2.5, FAST_CUES)[0]
        self.assertEqual(r.lane, "fast")
        self.assertAlmostEqual(r.wait_s, s.l.safe_wait(), delta=0.002)

    def test_waits_minus_output_latency(self):
        s = Sim(output_latency_ms=100)
        s.warm()
        r = s.phrase(2.5, FAST_CUES)[0]
        self.assertEqual(r.lane, "fast")
        self.assertAlmostEqual(r.wait_s, fast_wait(s.l) - 0.1, delta=0.002)
        r = s.phrase(2.5, {"loud_z": 2.0})[0]
        self.assertEqual(r.lane, "slow")
        self.assertAlmostEqual(r.wait_s, s.l.safe_wait() - 0.1, delta=0.002)

    def test_low_pitch_cue_also_counts(self):
        s = Sim()
        s.warm()
        r = s.phrase(2.5, {"low_pitch_ms": 150, "loud_z": 0.5})[0]
        self.assertEqual(r.lane, "fast")

    def test_long_run_is_a_supporting_cue(self):
        s = Sim()
        s.warm()                                   # runs of 2 s so far
        r = s.phrase(4.0, {"pitch_move_st": -2.5, "loud_z": 1.5})[0]   # loud, but long
        self.assertEqual(r.lane, "fast")

    def test_pitch_cue_without_support_is_slow(self):
        s = Sim(min_talk_s=1.0)
        s.warm()
        r = s.phrase(1.5, {"pitch_move_st": -3.0, "loud_z": 1.5})[0]   # short run, loud
        self.assertEqual(r.lane, "slow")

    def test_rising_end_is_not_a_fast_cue(self):
        s = Sim()
        s.warm()
        r = s.phrase(4.0, {"pitch_move_st": 3.0, "loud_z": -0.5})[0]   # long, trailing off
        self.assertEqual(r.lane, "slow")
        self.assertAlmostEqual(r.wait_s, s.l.safe_wait(), delta=0.002)

    def test_no_cue_is_slow_lane(self):
        s = Sim()
        s.warm()
        r = s.phrase(2.5, {"loud_z": 2.0})[0]
        self.assertEqual(r.lane, "slow")
        self.assertAlmostEqual(r.wait_s, s.l.safe_wait(), delta=0.002)
        self.assertGreaterEqual(r.gap_s, r.wait_s)
        self.assertLess(r.gap_s, r.wait_s + 2 * CHUNK_S)

    def test_filler_is_slow_and_adds_extra(self):
        s = Sim()
        s.warm()
        r = s.phrase(2.5, {**FAST_CUES, "filler": True})[0]
        self.assertEqual(r.lane, "slow")
        self.assertAlmostEqual(r.wait_s, s.l.safe_wait() + 0.6, delta=0.002)
        self.assertTrue(r.cues["filler"])

    def test_warmup_is_slow_lane(self):
        s = Sim()
        r = s.phrase(2.5, FAST_CUES)[0]
        self.assertEqual(r.lane, "slow")
        self.assertTrue(r.warmup)
        self.assertAlmostEqual(r.wait_s, 1.0, delta=0.002)   # default safe: no pauses known

    def test_fast_lane_off(self):
        s = Sim(fast_lane=False)
        s.warm()
        for _ in range(4):
            for r in s.phrase(2.5, FAST_CUES):
                self.assertNotEqual(r.lane, "fast")
        self.assertTrue(s.replies)

    def test_fast_talker_waits_less_than_slow_talker(self):
        def wait_for(pause):
            s = Sim()
            for _ in range(8):
                s.speak(1.5)
                s.quiet(pause)
            return s.phrase(2.0, pause=5.0)[0].wait_s
        fast, slow = wait_for(0.35), wait_for(1.1)
        self.assertAlmostEqual(fast, 0.6, delta=0.01)        # the floor
        self.assertGreater(slow, 1.2)                        # just past their 1.1 s pauses

    def test_never_replies_into_their_usual_mid_sentence_pause(self):
        """The artist's hard rule: a visitor who always pauses 0.9 s mid-sentence never
        gets a reply in such a pause, whatever the phrase end sounded like."""
        for seed in range(5):
            s = Sim(seed=seed, output_latency_ms=80)
            cues = [NEUTRAL, FAST_CUES, {"low_pitch_ms": 200, "loud_z": -1.0},
                    {"pitch_move_st": -4.0, "loud_z": -2.0}, {**FAST_CUES, "filler": True}]
            for i in range(40):
                # the first phrases teach the listener their pauses (4 are needed)
                s.fake.cues = {**NEUTRAL, **(cues[i % len(cues)] if i >= 5 else {})}
                s.speak([2.0, 3.0, 4.5, 1.2][i % 4])
                self.assertEqual(s.quiet(0.9), [], i)
            self.assertEqual(s.replies, [])
            self.assertGreater(s.l.safe_wait() - 0.08, 0.9)
            # a clearly longer silence does get its reply
            s.fake.cues = {**NEUTRAL, **FAST_CUES}
            s.speak(3.0)
            self.assertEqual(len(s.quiet(2.0)), 1)


class Timing(unittest.TestCase):
    def test_resume_cancels(self):
        s = Sim()
        s.warm()
        before = s.l.stats()["cancelled"]
        s.speak(2.5)
        s.quiet(0.4)                       # shorter than the ~0.66 s safe wait
        s.speak(1.0)
        ev = s.l.pop_events()
        self.assertTrue(any(e["ev"] == "reply_cancelled" for e in ev))
        self.assertEqual(s.replies, [])
        self.assertEqual(s.l.stats()["cancelled"], before + 1)

    def test_resume_on_final_chunk_drops_reply(self):
        s = Sim()
        s.warm()
        s.speak(2.5)
        # a single speaking chunk lands exactly on the chunk where the wait runs out
        wait = s.l.safe_wait()
        n = int(np.ceil(wait / CHUNK_S - 1e-6)) - 1
        for _ in range(n):
            s.step(0.05)
        s.step(0.9)
        s.quiet(3.0)
        self.assertEqual(s.replies, [])
        self.assertTrue(any(e["ev"] == "reply_cancelled" for e in s.l.pop_events()))

    def test_short_run_gets_no_reply(self):
        s = Sim()
        s.speak(3.0)
        s.quiet(0.4)
        self.assertEqual(s.phrase(0.5), [])                  # under min_run_s 0.6
        self.assertEqual(len(s.phrase(0.8)), 1)

    def test_needs_min_talk_since_last_reply(self):
        s = Sim()
        self.assertEqual(len(s.phrase(2.5, pause=5.0)), 1)
        self.assertEqual(s.phrase(1.2, pause=2.5), [])      # only 1.2 s since the reply
        self.assertEqual(len(s.phrase(1.0, pause=2.5)), 1)  # 2.2 s now

    def test_min_spacing(self):
        s = Sim(play_s=0.3, min_talk_s=0.9)
        self.assertEqual(s.l.c["min_spacing_s"], 2.0)
        s.warm()
        self.assertEqual(len(s.phrase(1.0, FAST_CUES, pause=0.8)), 1)
        # that reply ended ~0.96 s into the pause; the next would come ~1.8 s after it
        self.assertEqual(s.phrase(1.0, FAST_CUES, pause=0.8), [])
        self.assertEqual(len(s.phrase(1.0, FAST_CUES, pause=0.8)), 1)

    def test_spacing_counts_from_the_end_of_the_reply(self):
        s = Sim(play_s=1.6, min_talk_s=0.9)       # a reply with its long reverb tail
        s.warm()
        self.assertEqual(len(s.phrase(1.0, FAST_CUES, pause=3.0)), 1)
        # 1.6 s tail, ~2.3 s pause after it ends, then 1 s talk: 3.3 s after the end
        self.assertEqual(len(s.phrase(1.0, FAST_CUES, pause=3.0)), 1)
        s2 = Sim(play_s=2.5, min_talk_s=0.9)
        s2.warm()
        self.assertEqual(len(s2.phrase(1.0, FAST_CUES, pause=2.6)), 1)
        # the reply ended ~0.6 s before they spoke again; next gap ~1.7 s after its end
        self.assertEqual(s2.phrase(1.0, FAST_CUES, pause=2.6), [])

    def test_nothing_while_speaking(self):
        s = Sim()
        s.speak(60.0)
        self.assertEqual(s.replies, [])


class Choice(unittest.TestCase):
    def test_warmup_only_plain_continuers(self):
        for seed in range(30):
            s = Sim(seed=seed)
            r = s.phrase(4.0, {"pitch_move_st": -3.0, "loud_z": 2.0, "pitch_var": 3.0,
                               "pitch_sd": 1.0})
            self.assertEqual(len(r), 1)
            self.assertIn(r[0].line, PLAIN_LINES)
            self.assertEqual(r[0].pool, "plain")

    def test_fast_lane_only_backchannels(self):
        for seed in range(20):
            s = Sim(seed=seed, nudge_share=1.0)
            s.warm()
            r = s.phrase(2.5, FAST_CUES)[0]
            self.assertEqual(r.kind, "backchannel")   # never a nudge on a quick reply

    def _strong(self, seed, **cues):
        # a falling end after a long run would be fast-lane with the fast lane on, so the
        # strong-boundary slow lane is tested with it off; 0.9 s breaths make the safe
        # wait ~1.05 s, past the 1 s the wide pool needs
        s = Sim(seed=seed, nudge_share=0.0, lines=RICH, fast_lane=False)
        s.warm(pause=0.9)
        c = {"pitch_move_st": -1.5, "loud_z": -0.5, **cues}
        r = s.phrase(3.0, c, pause=4.0)[0]
        self.assertEqual(r.lane, "slow")
        return r

    def test_wide_pool_only_on_strong_boundary(self):
        lines = {self._strong(seed).line for seed in range(60)}
        self.assertTrue(lines & WIDE_ONLY)
        self.assertNotIn("oh", lines)
        # without the fall, or after a short phrase: plain only
        for seed in range(40):
            self.assertIn(self._strong(seed, pitch_move_st=0.0).line, PLAIN_LINES)
            s = Sim(seed=seed, nudge_share=0.0, min_talk_s=1.0, fast_lane=False)
            s.warm(pause=0.9)
            r = s.phrase(1.2, {"pitch_move_st": -1.5, "loud_z": -0.5})[0]
            self.assertIn(r.line, PLAIN_LINES)

    def test_wide_pool_with_fast_lane_off(self):
        lines = set()
        for seed in range(40):
            s = Sim(seed=seed, nudge_share=0.0, fast_lane=False)
            s.warm(pause=0.9)
            lines.add(s.phrase(3.0, {"pitch_move_st": -3.0, "loud_z": 0.5})[0].line)
        self.assertTrue(lines & WIDE_ONLY)

    def test_wide_pool_reachable_in_fast_lane(self):
        # a full phrase that clearly ended may get "yeah" / "I see" even on a quick reply
        lines = set()
        for seed in range(40):
            s = Sim(seed=seed, nudge_share=0.0, lines=RICH)
            s.warm()
            r = s.phrase(3.0, {"pitch_move_st": -2.5, "loud_z": -0.5}, pause=4.0)[0]
            lines.add(r.line)
        self.assertTrue(lines - set(PLAIN_LINES))

    def test_oh_only_when_loud_and_varied(self):
        loud = {"loud_z": 1.5, "pitch_var": 3.0, "pitch_sd": 1.5, "rel_db": 2.0}
        lines = {self._strong(seed, **loud).line for seed in range(80)}
        self.assertIn("oh", lines)
        for seed in range(60):
            self.assertNotEqual(self._strong(seed, **{**loud, "pitch_var": 0.5}).line, "oh")
            self.assertNotEqual(self._strong(seed, **{**loud, "loud_z": 0.5}).line, "oh")

    def test_oh_never_outside_strong_boundary(self):
        s = Sim(seed=3)
        for i in range(400):
            s.l.prosody.cues = {**NEUTRAL, "loud_z": 2.0, "pitch_var": 4.0,
                                "pitch_move_st": [-3, 0, 3][i % 3]}
            s.speak(1.2 if i % 2 else 2.5)
            s.quiet(1.5)
        self.assertNotIn("oh", {r.line for _, r in s.replies})

    def test_really_never_plays(self):
        seen = set()
        for seed in range(30):
            s = Sim(seed=seed, nudge_share=1.0)
            s.warm()
            for _ in range(3):
                s.phrase(9.0, pause=12.0)
            seen |= {r.line for _, r in s.replies}
        self.assertNotIn("really", seen)
        self.assertTrue(seen & NUDGES)

    def test_really_when_enabled(self):
        seen = set()
        for seed in range(40):
            s = Sim(seed=seed, nudge_share=1.0, use_really=True)
            s.warm()
            s.phrase(9.0, pause=3.0)
            seen |= {r.line for _, r in s.replies}
        self.assertIn("really", seen)

    def test_nudge_never_answers_a_short_pause(self):
        for seed in range(30):
            s = Sim(seed=seed, nudge_share=1.0)
            s.warm()
            r = s.phrase(9.0, FAST_CUES)[0]        # fast lane: a breath, never a nudge
            self.assertEqual(r.kind, "backchannel")
            s2 = Sim(seed=seed, nudge_share=1.0)
            s2.warm()
            r2 = s2.phrase(9.0)[0]
            self.assertEqual(r2.kind, "nudge")
            self.assertEqual(r2.lane, "slow")
            self.assertGreaterEqual(r2.gap_s, s2.l.safe_wait())
            s3 = Sim(seed=seed, nudge_share=1.0)
            s3.warm()
            s3.phrase(2.5, FAST_CUES, pause=4.5)  # a reply, then only 5 s of talk
            r3 = s3.phrase(5.0)[0]
            self.assertEqual(r3.kind, "backchannel")

    def test_nudge_share(self):
        kinds = []
        for seed in range(200):
            s = Sim(seed=seed)
            s.warm()
            kinds.append(s.phrase(9.0)[0].kind)
        share = kinds.count("nudge") / len(kinds)
        self.assertGreater(share, 0.18)
        self.assertLess(share, 0.42)

    def test_take_class_follows_loudness(self):
        for rel, want in ((-7.0, "soft"), (0.0, "normal"), (7.0, "full")):
            s = Sim(seed=2, lines=RICH, nudge_share=0.0)
            s.warm()
            r = s.phrase(2.5, {**FAST_CUES, "rel_db": rel, "loud_z": 0.5})[0]
            self.assertEqual(r.take_class, want, rel)
            self.assertEqual(take_class(r.take), want)
            self.assertAlmostEqual(r.trim_db, max(-3.0, min(3.0, 0.33 * rel)), places=2)
            self.assertAlmostEqual(r.gain_db, r.trim_db, places=2)   # stage 1: 0 dB

    def test_one_take_per_line_still_mirrors_with_gain(self):
        s = Sim(seed=2, lines={"mmhmm": ["1"], "mm": ["1"]})
        s.warm()
        r = s.phrase(2.5, {**FAST_CUES, "rel_db": -12.0})[0]
        self.assertEqual(r.take_class, "normal")
        self.assertAlmostEqual(r.gain_db, -3.0)

    def test_missing_lines_are_skipped(self):
        s = Sim(lines={"mmhmm": ["1"], "uhhuh": ["2"]}, nudge_share=1.0)
        for _ in range(30):
            s.speak(2.5)
            s.quiet(4.0)
        self.assertTrue(s.replies)
        self.assertLessEqual({r.line for _, r in s.replies}, {"mmhmm", "uhhuh"})

    def test_no_lines_no_crash(self):
        s = Sim(lines={})
        for _ in range(5):
            s.speak(2.5)
            s.quiet(12.0)
        self.assertEqual(s.replies, [])

    def test_no_line_twice_running_and_not_in_last_three(self):
        for seed in range(10):
            s = Sim(seed=seed, lines=RICH, stage_gains_db=[0] * 40)
            for _ in range(60):
                s.speak(2.5)
                s.quiet(4.5)
            lines = [r.line for _, r in s.replies]
            self.assertGreater(len(lines), 20)
            for a, b in zip(lines, lines[1:]):
                self.assertNotEqual(a, b)
            # the plain pool has 3 lines, so "not in the last 3" is relaxed to "not the last"
            for i in range(3, len(lines)):
                if s.replies[i][1].pool not in ("plain", "fade", "quiet"):
                    self.assertNotIn(lines[i], lines[i - 3:i])

    def test_takes_not_repeated_where_possible(self):
        s = Sim(seed=4, lines={"mmhmm": ["1", "2", "3"], "mm": ["1", "2", "3"]},
                stage_gains_db=[0] * 6)
        for _ in range(12):
            s.speak(2.5)
            s.quiet(4.5)
        taken = [(r.line, r.take) for _, r in s.replies]
        self.assertEqual(len(taken), 6)
        self.assertEqual(len(set(taken)), 6)

    def test_stages_5_to_8_only_soft_plain_continuers(self):
        for seed in range(10):
            s = Sim(seed=seed, lines=RICH, nudge_share=1.0)
            s.warm()
            for _ in range(12):
                s.phrase(9.0, {"pitch_move_st": -3.0, "loud_z": 2.0, "pitch_var": 4.0,
                               "rel_db": 8.0}, pause=4.5)
            late = [r for _, r in s.replies if r.stage >= 5]
            self.assertEqual(len(late), 4)
            for r in late:
                self.assertIn(r.line, PLAIN_LINES)
                self.assertEqual(r.take_class, "soft")
                self.assertEqual(r.kind, "backchannel")


    def test_four_reply_booth(self):
        """The booth setting: 4 replies, soft from reply 3, then nothing."""
        for seed in range(6):
            s = Sim(seed=seed, lines=RICH, nudge_share=1.0, stage_gains_db=[0, 0, -9, -20],
                    fade_from_stage=3)
            s.warm()
            for _ in range(10):
                s.phrase(9.0, {"pitch_move_st": -3.0, "loud_z": 2.0, "pitch_var": 4.0,
                               "rel_db": 8.0}, pause=4.5)
            rs = [r for _, r in s.replies]
            self.assertEqual([r.stage for r in rs][-2:], [3, 4])   # warm() may take reply 1
            self.assertEqual([r.gain_db for r in rs if r.stage >= 3], [-9, -20])
            for r in rs[-2:]:
                self.assertIn(r.line, PLAIN_LINES)
                self.assertEqual(r.take_class, "soft")
            self.assertTrue(s.l.finished)

class Voice(unittest.TestCase):
    def test_session_voice_is_fixed(self):
        s = Sim(seed=5)
        self.assertIn(s.l.voice, ["low", "mid", "high", "small", "blend"])
        for _ in range(6):
            s.phrase(2.5, pause=4.5)
        self.assertEqual({r.voice for _, r in s.replies}, {s.l.voice})

    def test_named_voice(self):
        self.assertEqual(Sim(voice="blend").l.voice, "blend")

    def test_reply_voice_varies(self):
        s = Sim(seed=1, voice="reply")
        for _ in range(8):
            s.phrase(2.5, pause=4.5)
        self.assertGreater(len({r.voice for _, r in s.replies}), 1)


class Stages(unittest.TestCase):
    def test_gains_follow_table_and_nothing_after_8(self):
        s = Sim(seed=0)
        for _ in range(14):
            s.speak(2.5)
            s.quiet(4.5)
        gains = [r.gain_db for _, r in s.replies]
        self.assertEqual(gains, [0, 0, 0, 0, -4, -8, -13, -22])
        self.assertEqual([r.stage for _, r in s.replies], list(range(1, 9)))
        self.assertTrue(s.l.finished)
        self.assertEqual(s.l.stage, 9)                        # the reply that never came
        ev = s.l.pop_events()
        self.assertIn({"ev": "stage", "stage": 9, "why": "no_reply"}, ev)
        self.assertEqual(s.l.led_level(), 0.0)

    def test_led_levels(self):
        s = Sim(seed=0)
        levels = [s.l.led_level()]
        for _ in range(9):
            s.speak(2.5)
            s.quiet(4.5)
            levels.append(s.l.led_level())
        self.assertEqual(levels, [1.0, 1.0, 1.0, 1.0, 1.0, 0.75, 0.5, 0.28, 0.10, 0.0])

    def test_dwell_rule_from_stage_5(self):
        s = Sim(seed=0)
        s.speak(120.0)                         # one long monologue: no reply, stage 0
        self.assertEqual(s.l.stage, 0)
        for _ in range(4):
            s.speak(2.5)
            s.quiet(4.5)
        self.assertEqual(s.l.stage, 4)
        s.speak(44.0)
        self.assertEqual(s.l.stage, 4)
        s.speak(1.5)
        self.assertEqual(s.l.stage, 5)
        self.assertIn({"ev": "stage", "stage": 5, "why": "dwell"}, s.l.pop_events())
        s.speak(45.5 * 4)
        self.assertEqual(s.l.stage, 9)
        self.assertTrue(s.l.finished)
        s.speak(100.0)
        self.assertEqual(s.l.stage, 9)

    def test_dwell_off(self):
        s = Sim(seed=0, stage_dwell_s=0)
        for _ in range(4):
            s.speak(2.5)
            s.quiet(4.5)
        s.speak(200.0)
        self.assertEqual(s.l.stage, 4)


class Silence(unittest.TestCase):
    def test_silence_nudges_capped_at_two(self):
        s = Sim(seed=0, play_s=0.8)
        got = s.quiet(60.0)
        self.assertEqual(len(got), 2)
        self.assertTrue(all(r.kind == "silence_nudge" and r.lane == "silence" for r in got))
        self.assertTrue(all(r.line in NUDGES - {"really"} for r in got))
        t1, t2 = s.replies[0][0], s.replies[1][0]
        self.assertAlmostEqual(t1, 8.0, delta=CHUNK_S * 2)      # first one: 8 s
        self.assertAlmostEqual(t2 - (t1 + 0.8), 7.0, delta=CHUNK_S * 2)
        self.assertEqual(s.l.stage, 0)   # silence nudges do not use up the fade
        # a blip of sound does not re-arm them; real talking does
        s.speak(0.3)
        self.assertEqual(len(s.quiet(9.0)), 0)
        s.speak(1.0)                     # a real run (>= 0.6 s), too little talk to answer
        got = s.quiet(9.0)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].kind, "silence_nudge")
        self.assertEqual(s.l.stage, 0)

    def test_pedal_blocks_silence_nudges_not_replies(self):
        s = Sim(seed=0)
        s.l.set_pedal(True)
        self.assertEqual(s.quiet(30.0), [])
        self.assertEqual(len(s.phrase(2.5, pause=4.0)), 1)
        self.assertEqual(s.quiet(30.0), [])
        s.l.set_pedal(False)
        self.assertGreaterEqual(len(s.quiet(1.0)), 1)   # long silence already: at once


class Masking(unittest.TestCase):
    def test_own_line_is_not_speech(self):
        s = Sim(seed=0, play_s=1.5)
        s.speak(2.5)
        r = s.quiet(2.0)
        self.assertEqual(len(r), 1)
        talk = s.l.talk_s
        leak = np.full(512, 0.01, np.float32)          # -40 dBFS: the earpiece leak
        s.speak(0.5, samples=leak)                     # Silero hears our own "mm-hmm"
        self.assertEqual(s.l.talk_s, talk)
        self.assertFalse(s.l.in_run)
        s.quiet(1.5)
        s.speak(0.5, samples=leak)                     # after the mask: it is the visitor
        self.assertGreater(s.l.talk_s, talk)

    def test_loud_speech_over_the_line_counts(self):
        s = Sim(seed=0)
        s.speak(2.5)
        s.quiet(2.0)
        talk = s.l.talk_s
        s.speak(0.5, samples=np.full(512, 0.2, np.float32))     # -14 dBFS: a real voice
        self.assertGreater(s.l.talk_s, talk)

    def test_no_samples_while_playing_is_masked(self):
        s = Sim(seed=0, play_s=1.5)
        s.speak(2.5)
        s.quiet(2.0)
        talk = s.l.talk_s
        s.speak(0.5)
        self.assertEqual(s.l.talk_s, talk)


class RealProsody(unittest.TestCase):
    """End to end with the real pitch tracker on synthetic voice-like tones."""
    @staticmethod
    def voice(f0, secs, semitones=0.0, amp=0.1):
        n = int(secs * 16000)
        f = f0 * 2 ** (np.linspace(0, semitones, n) / 12)
        ph = 2 * np.pi * np.cumsum(f) / 16000
        x = sum(np.sin(h * ph) / h for h in range(1, 7))
        return (amp * x / np.max(np.abs(x))).astype(np.float32)

    def run_phrases(self, end):
        s = Sim(seed=0, real_prosody=True, nudge_share=0.0)
        silence = np.zeros(512, np.float32)
        rng = np.random.default_rng(0)

        def say(x):
            for i in range(0, len(x) - 511, 512):
                s.step(0.9, x[i:i + 512])

        for _ in range(8):                         # 16 s of varied "speech" for warm-up
            say(np.concatenate([self.voice(rng.uniform(120, 170), 1.0),
                                self.voice(rng.uniform(120, 170), 1.0)]))
            for _ in range(12):
                s.step(0.05, silence)
        s.replies.clear()
        say(end)
        for _ in range(int(4.0 / CHUNK_S)):
            s.step(0.05, silence)
        return [r for _, r in s.replies]

    def test_falling_long_end_goes_fast(self):
        end = np.concatenate([self.voice(140, 2.5, amp=0.2),
                              self.voice(140, 0.3, semitones=-4, amp=0.2)])
        r = self.run_phrases(end)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0].lane, "fast")
        self.assertLessEqual(r[0].cues["pitch_move_st"], -1.0)

    def test_rising_loud_end_goes_slow(self):
        end = np.concatenate([self.voice(140, 2.5, amp=0.2),
                              self.voice(140, 0.3, semitones=4, amp=0.2)])
        r = self.run_phrases(end)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0].lane, "slow")
        self.assertGreaterEqual(r[0].cues["pitch_move_st"], 2.0)

    def test_held_um_goes_slow(self):
        end = np.concatenate([self.voice(140, 1.6, amp=0.2),
                              self.voice(140, 0.3, semitones=-4, amp=0.2),
                              self.voice(140 * 2 ** (-4 / 12), 0.5, amp=0.2)])
        r = self.run_phrases(end)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0].lane, "slow")
        self.assertTrue(r[0].cues["filler"])


class Stats(unittest.TestCase):
    def test_stats(self):
        s = Sim(seed=0)
        for _ in range(5):
            s.speak(2.0)
            s.quiet(0.5)
        st = s.l.stats()
        self.assertAlmostEqual(st["talk_s"], 10.0, delta=0.1)
        self.assertEqual(st["speech_runs"], 5)
        self.assertAlmostEqual(st["mean_run_s"], 2.0, delta=0.1)
        self.assertAlmostEqual(st["median_pause_s"], 0.5, delta=0.1)
        self.assertGreater(st["speech_ratio"], 0.7)
        for k in ("replies", "cancelled", "voice", "stage", "longest_silence_s"):
            self.assertIn(k, st)


if __name__ == "__main__":
    unittest.main()
