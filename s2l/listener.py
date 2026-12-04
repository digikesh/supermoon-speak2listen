"""The listener (brief section 4): when to reply, and with what.

Pure logic. The caller feeds one 32 ms chunk at a time (`chunk`), asks often whether a
reply is due (`tick`) and reports what it actually played (`played`). Time comes only
from the arguments and randomness only from the injected `rng`, so scripted timelines
can test it exactly.

Stages: `stage` counts used-up slots of the decay table (section 3). A reply uses one
up; from slot 5 on, 45 s of the visitor's speech without a reply also uses one up; and
slot 9 is used up at the moment reply 9 would have played. After reply 8 (`finished`)
nothing more is played.
"""
import random
import statistics
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from .prosody import Prosody

CHUNK_S = 512 / 16000      # one Silero chunk
START_CHUNKS = 3           # speech starts after this many speaking chunks in a row
END_CHUNKS = 6             # ...and ends after this many quiet ones
MASK_TAIL_S = 0.25         # own line masked this long after it ends
PAUSE_RANGE = (0.2, 4.0)   # pauses kept for the tempo median
PAUSE_KEEP = 12
LONG_TALK_S = 15.0         # this much speech since the last reply: shorter slow wait
NUDGE_TALK_S = 8.0         # gap nudges only after this much speech since the last reply

DEFAULTS = {
    "voice": "session", "voices": ["low", "mid", "high", "small", "blend"],
    "wait_min_s": 0.6, "wait_max_s": 1.6, "default_pause_s": 0.6,
    "default_safe_s": 1.0,     # until 4 of their pauses are known
    "safe_pct": 90,            # "safe" = just past this percentile of their mid-sentence pauses
    "safe_margin_s": 0.15,
    "end_wait_min_s": 0.45,    # quickest reply after an audible phrase end
    "fast_lane": True, "output_latency_ms": 80,
    "pitch_move_st": 2.0, "pitch_low_pct": 26, "pitch_low_ms": 110,
    "filler_extra_s": 0.6, "warmup_speech_s": 6, "min_run_s": 0.6,
    "wide_pool_pause_s": 1.0, "oh_loud_z": 1.0, "mirror": 0.33,
    "min_talk_s": 1.5, "min_spacing_s": 2.0, "silence_nudge_s": 7.0,
    "first_silence_nudge_s": 8.0, "max_silence_nudges": 2, "nudge_share": 0.3,
    "stage_gains_db": [0, 0, 0, 0, -4, -8, -13, -22], "stage_dwell_s": 45,
    "dwell_from_stage": 5, "fade_from_stage": 5, "speech_threshold": 0.5, "use_really": False,
    "fall_st": 1.0,            # "a clear fall" for the wide pool / quiet rule
    "take_class_db": 4.0,      # last 500 ms this far under / over their usual: soft / full
    "mirror_max_db": 3.0,
    "leak_db": -30.0,          # mic level of the earpiece leak while a line plays
    "mask_margin_db": 10.0,    # speech over our own line must be this much louder
}
LED_DEFAULT = [1.0, 1.0, 1.0, 1.0, 0.75, 0.50, 0.28, 0.10, 0.0]

# line pools, as (line name, weight); missing lines are skipped
PLAIN = [("mmhmm", 3), ("uhhuh", 2), ("mm", 2)]
WIDE = PLAIN + [("yeah", 2), ("right", 1), ("okay", 1), ("i_see", 2),
                ("mmhmm_x2", 1), ("yeah_x2", 1), ("mm_x2", 1)]
OH = [("oh", 2), ("oh_low", 1)]
QUIET = [("mm", 2), ("mmhmm", 2), ("mm_low", 2)]
GAP_NUDGE = [("mm_go_on", 3), ("yeah_go_on", 3), ("go_on", 1), ("keep_going", 1),
             ("and_then", 1), ("tell_me_more", 1), ("im_listening", 1)]
SILENCE_NUDGE = [("go_on", 1), ("keep_going", 1), ("tell_me_more", 1),
                 ("im_listening", 1), ("and_then", 1)]
NUDGE_LINES = {n for n, _ in GAP_NUDGE + SILENCE_NUDGE} | {"really"}


@dataclass
class Reply:
    line: str
    take: str
    kind: str            # "backchannel" | "nudge" | "silence_nudge"
    stage: int           # the slot this reply uses (1..8)
    gain_db: float       # stage gain + loudness mirror trim
    lane: str            # "fast" | "slow" | "silence"
    gap_s: float
    wait_s: float
    median_pause_s: float
    voice: str
    take_class: str      # "soft" | "normal" | "full"
    pool: str = ""
    trim_db: float = 0.0
    warmup: bool = False
    cues: dict = field(default_factory=dict)


def take_class(take):
    """Takes named soft_* / full_* (or *_soft / *_full) are soft / full; others normal."""
    t = str(take).lower()
    for c in ("soft", "full"):
        if t.startswith(c) or t.endswith(c) or f"_{c}_" in t:
            return c
    return "normal"


class Listener:
    def __init__(self, cfg, lines, rng=None):
        cfg = cfg or {}
        self.c = {**DEFAULTS, **(cfg.get("listener") or {})}
        self.led_levels = list((cfg.get("leds") or {}).get("stage_levels", LED_DEFAULT))
        self.gains = list(self.c["stage_gains_db"])
        self.lines = {k: list(v) for k, v in (lines or {}).items() if v}
        self.rng = rng or random.Random()
        voices = list(self.c["voices"]) or ["mid"]
        mode = self.c["voice"]
        self.voice = self.rng.choice(voices) if mode in ("session", "reply") else mode
        self.prosody = Prosody()
        self.events = []              # reply_cancelled / stage events for analytics

        self.t0 = None                # first time seen (the press)
        self.t = 0.0
        self.pedal = False
        self._stage = 0
        # speech run detection
        self.in_run = False
        self.on_count = self.off_count = 0
        self.run_start = None
        self.last_speech_t = None     # end of the last speaking chunk inside a run
        self.last_end = None          # end of the last finished run
        self.last_chunk_speaking = False
        # tempo
        self.pauses = deque(maxlen=PAUSE_KEEP)
        self.runs = []
        self.all_pauses = []
        self.longest_silence = 0.0
        # speech totals
        self.talk_s = 0.0
        self.talk_since_reply = 0.0
        self.talk_since_stage = 0.0
        # replies
        self.gap = None               # the pending reply decision
        self.last_reply_t = None      # when the last reply was handed out (tick)
        self.last_reply_end = None    # when the last reply finished playing
        self.mask_until = None
        self.mask_from = None
        self.recent_lines = deque(maxlen=3)
        self.used_takes = set()
        self.silence_run = 0          # silence nudges in a row
        self.silence_total = 0
        self.replies = 0
        self.cancelled = 0
        self.lanes = {"fast": 0, "slow": 0, "silence": 0}

    # ---- public state ---------------------------------------------------------------
    @property
    def stage(self):
        return self._stage

    @property
    def finished(self):
        return self._stage >= len(self.gains)

    def led_level(self):
        if self._stage <= 0:
            return 1.0
        return float(self.led_levels[min(self._stage, len(self.led_levels)) - 1])

    def set_pedal(self, down):
        self.pedal = bool(down)

    def pop_events(self):
        """Analytics events since the last call: reply_cancelled, stage."""
        ev, self.events = self.events, []
        return ev

    def median_pause(self):
        if len(self.pauses) >= 4:
            return statistics.median(self.pauses)
        return float(self.c["default_pause_s"])

    def safe_wait(self):
        """Silence long enough that this visitor is not just pausing mid-sentence: just past
        the longest of their usual in-sentence pauses (the pauses they carried on from)."""
        c = self.c
        mid = sorted(x for x in self.all_pauses[-30:] if x < 1.5)
        if len(mid) < 4:
            base = c["default_safe_s"]
        else:
            base = mid[min(len(mid) - 1, int(len(mid) * c["safe_pct"] / 100))] + c["safe_margin_s"]
        return min(max(base, c["wait_min_s"]), c["wait_max_s"])

    def stats(self):
        elapsed = (self.t - self.t0) if self.t0 is not None else 0.0
        out = {
            "talk_s": round(self.talk_s, 2),
            "speech_ratio": round(self.talk_s / elapsed, 3) if elapsed > 0 else 0.0,
            "speech_runs": len(self.runs),
            "mean_run_s": round(statistics.mean(self.runs), 2) if self.runs else 0.0,
            "median_pause_s": round(statistics.median(self.all_pauses), 2)
            if self.all_pauses else None,
            "longest_silence_s": round(self.longest_silence, 2),
            "replies": self.replies, "cancelled": self.cancelled,
            "silence_nudges": self.silence_total, "stage": self._stage,
            "lanes": dict(self.lanes), "voice": self.voice,
        }
        out.update(self.prosody.stats())
        return out

    # ---- input ----------------------------------------------------------------------
    def chunk(self, t, speech_prob, samples):
        """One 32 ms chunk ending at time t."""
        if self.t0 is None:
            self.t0 = t - CHUNK_S
        self.t = t
        speaking = speech_prob >= self.c["speech_threshold"]
        if speaking and self._masked(t):
            level = None
            if samples is not None and len(samples):
                x = np.asarray(samples, dtype=np.float64)
                level = 10 * np.log10(np.mean(x * x) + 1e-12)
            if level is None or level < self.c["leak_db"] + self.c["mask_margin_db"]:
                speaking = False
        if samples is not None:
            self.prosody.update(t, samples, speaking)
        self.last_chunk_speaking = speaking

        if speaking:
            self.talk_s += CHUNK_S
            self.talk_since_reply += CHUNK_S
            self.talk_since_stage += CHUNK_S
            self.off_count = 0
            self.on_count += 1
            if self.in_run:
                self.last_speech_t = t
            elif self.on_count >= START_CHUNKS:
                self._run_starts(t - START_CHUNKS * CHUNK_S)
                self.last_speech_t = t
        else:
            self.on_count = 0
            if self.in_run:
                self.off_count += 1
                if self.off_count >= END_CHUNKS:
                    self._run_ends()
        self._dwell()

    def _masked(self, t):
        return (self.mask_from is not None
                and self.mask_from - CHUNK_S <= t <= self.mask_until + MASK_TAIL_S)

    def _run_starts(self, start):
        self.in_run = True
        self.run_start = start
        if self.gap is not None:      # they started again before the reply: drop it
            self.cancelled += 1
            self.events.append({"ev": "reply_cancelled",
                                "gap_s": round(start - self.gap["t_end"], 3),
                                "wait_s": round(self.gap["wait"], 3)})
            self.gap = None
        if self.last_end is not None:
            p = start - self.last_end
            self.all_pauses.append(p)
            if PAUSE_RANGE[0] <= p <= PAUSE_RANGE[1]:
                self.pauses.append(p)
        quiet_from = max(x for x in (self.last_end, self.last_reply_end, self.t0)
                         if x is not None)
        self.longest_silence = max(self.longest_silence, start - quiet_from)

    def _run_ends(self):
        c = self.c
        self.in_run = False
        t_end = self.last_speech_t
        run = t_end - self.run_start
        median_run = statistics.median(self.runs) if self.runs else None
        self.runs.append(run)
        self.last_end = t_end
        if run >= c["min_run_s"]:   # real talking (not a cough or a blip) re-arms the nudges
            self.silence_run = 0
        if self.finished and self._stage > len(self.gains):
            return                     # stage 9 already reached: nothing left to decide
        if run < c["min_run_s"] or self.talk_since_reply < c["min_talk_s"]:
            return
        cues = self.prosody.phrase_end_cues()
        warmup = self.talk_s < c["warmup_speech_s"]
        filler = bool(cues.get("filler"))
        p = self.median_pause()
        # Never answer mid-sentence. This visitor's own mid-sentence pauses are the pauses
        # they resumed from (under 1.5 s); a reply only comes once the silence is clearly
        # longer than those ("safe"), or a little sooner when the phrase audibly ended
        # (pitch fell or dropped low, and it was not an "um").
        safe = self.safe_wait()
        long_run = median_run is not None and run > median_run
        pitch_cue = (cues["pitch_move_st"] <= -c["fall_st"]
                     or cues["low_pitch_ms"] >= c["pitch_low_ms"])
        support = cues["loud_z"] <= 0.5 or long_run   # trailing off, or a full phrase
        lane, wait = "slow", safe
        if filler:
            wait = safe + c["filler_extra_s"]
        elif (c["fast_lane"] and not warmup and pitch_cue and support
              and sum(1 for x in self.all_pauses[-30:] if x < 1.5) >= 4):
            # (only once their own pauses are known: before that, always the full safe wait)
            lane = "fast"
            wait = min(safe, max(c["end_wait_min_s"], p + c["safe_margin_s"]))
        wait = max(0.0, wait - c["output_latency_ms"] / 1000.0)
        self.gap = {"t_end": t_end, "wait": wait, "lane": lane, "run": run,
                    "long_run": long_run, "warmup": warmup, "filler": filler,
                    "pitch_cue": pitch_cue, "cues": cues, "median_pause": p,
                    "talk": self.talk_since_reply}

    def _dwell(self):
        """From slot dwell_from_stage on, this much speech with no reply uses a stage up."""
        c = self.c
        if (c["stage_dwell_s"] and self._stage + 1 >= c["dwell_from_stage"]
                and self._stage <= len(self.gains)
                and self.talk_since_stage >= c["stage_dwell_s"]):
            self._advance("dwell")

    def _advance(self, why):
        self._stage += 1
        self.talk_since_stage = 0.0
        if why != "reply":
            self.events.append({"ev": "stage", "stage": self._stage, "why": why})

    # ---- output ---------------------------------------------------------------------
    def tick(self, t):
        """A reply to play now, or None."""
        self.t = max(self.t, t)
        if self.t0 is None:
            self.t0 = t
        if self._stage > len(self.gains):
            return None
        if self.gap is not None and not self.in_run:
            if t - self.gap["t_end"] >= self.gap["wait"]:
                gap, self.gap = self.gap, None
                if self.last_chunk_speaking or self.on_count:   # starting again: drop it
                    self.cancelled += 1
                    self.events.append({"ev": "reply_cancelled",
                                        "gap_s": round(t - gap["t_end"], 3),
                                        "wait_s": round(gap["wait"], 3)})
                    return None
                if not self._spaced(t):
                    return None
                return self._deliver(lambda: self._gap_reply(t, gap), t)
            return None
        if self.in_run or self.on_count or self.pedal:
            return None
        if self.silence_run >= self.c["max_silence_nudges"] or not self._spaced(t):
            return None
        quiet_from = max(x for x in (self.last_end, self.last_reply_end, self.t0)
                         if x is not None)
        need = (self.c["first_silence_nudge_s"] if self.silence_total == 0
                else self.c["silence_nudge_s"])
        if t - quiet_from >= need:
            self.silence_run += 1
            self.silence_total += 1
            return self._deliver(lambda: self._silence_reply(t, quiet_from), t)
        return None

    def _spaced(self, t):
        if self.last_reply_t is None:
            return True
        end = self.last_reply_end if self.last_reply_end is not None else self.last_reply_t
        return t - end >= self.c["min_spacing_s"]

    def _deliver(self, make, t):
        if self.finished:              # reply 9 would have played: the dark stage
            self._advance("no_reply")
            return None
        reply = make()
        if reply is None:
            return None
        self.last_reply_t = t
        self.last_reply_end = None
        self.talk_since_reply = 0.0
        self.recent_lines.append(reply.line)
        self.used_takes.add((reply.line, reply.take))
        self.lanes[reply.lane] += 1
        if self.c["voice"] == "reply":
            self.voice = self.rng.choice(list(self.c["voices"]))
            reply.voice = self.voice
        return reply

    def force(self, t):
        """A reply right now, whatever the timing (the status page's test button)."""
        def make():
            slot = self._stage + 1
            soft = slot >= self.c["fade_from_stage"]
            r = self._pick(PLAIN, "soft" if soft else "normal")
            if r is None:
                return None
            line, take = r
            return Reply(line=line, take=take, kind="backchannel", stage=slot,
                         gain_db=float(self.gains[min(slot, len(self.gains)) - 1]),
                         lane="slow", gap_s=0.0, wait_s=0.0,
                         median_pause_s=round(self.median_pause(), 3), voice=self.voice,
                         take_class=take_class(take), pool="test", trim_db=0.0,
                         warmup=False)
        return self._deliver(make, t)

    def jump(self, stage):
        """Set the stage directly (test button): 0 = no replies yet, len(gains)+1 = over."""
        self._stage = max(0, min(int(stage), len(self.gains) + 1))
        self.talk_since_stage = 0.0
        self.silence_run = 0
        self.events.append({"ev": "stage", "stage": self._stage, "why": "test"})

    def played(self, reply, t_start, t_end):
        """The engine played `reply` from t_start to t_end: mask it, use the stage up."""
        self.mask_from, self.mask_until = t_start, t_end
        self.last_reply_end = t_end
        self.replies += 1
        if reply.kind != "silence_nudge":   # only answers to talking use up the fade
            self._advance("reply")

    # ---- choosing a line ------------------------------------------------------------
    def _gap_reply(self, t, gap):
        c, cues = self.c, gap["cues"]
        slot = self._stage + 1
        gap_s = t - gap["t_end"]
        fall = cues["pitch_move_st"] <= -c["fall_st"]
        quiet = cues["rel_db"] <= -c["take_class_db"]
        # a full phrase that clearly ended: the wider words ("yeah", "I see") fit here
        strong = gap["long_run"] and fall and not gap["filler"]
        kind, cls = "backchannel", self._mirror_class(cues)
        if slot >= self.c["fade_from_stage"]:
            pool, name, cls = PLAIN, "fade", "soft"
        elif gap["warmup"] or (gap["lane"] == "fast" and not strong):
            pool, name = PLAIN, "plain"
        elif (gap["lane"] == "slow" and gap["talk"] > NUDGE_TALK_S
              and self.rng.random() < c["nudge_share"]):   # a nudge never answers a breath
            pool, name, kind = self._nudges(GAP_NUDGE), "nudge", "nudge"
        elif quiet and fall:
            pool, name, cls = QUIET, "quiet", "soft"
        elif strong and cues["loud_z"] > c["oh_loud_z"] and cues["pitch_var"] >= max(
                cues["pitch_sd"], 1e-6):
            pool, name = WIDE + OH, "wide_oh"
        elif strong:
            pool, name = WIDE, "wide"
        else:
            pool, name = PLAIN, "plain"
        trim = 0.0 if name == "fade" else self._trim(cues)
        r = self._pick(pool, cls)
        if r is None and pool is not PLAIN:     # none of those lines recorded
            r = self._pick(PLAIN, cls)
            kind, name = "backchannel", "plain"
        if r is None:
            return None
        line, take = r
        return Reply(line=line, take=take, kind=kind, stage=slot,
                     gain_db=round(self.gains[min(slot, len(self.gains)) - 1] + trim, 2),
                     lane=gap["lane"], gap_s=round(gap_s, 3), wait_s=round(gap["wait"], 3),
                     median_pause_s=round(gap["median_pause"], 3), voice=self.voice,
                     take_class=take_class(take), pool=name, trim_db=round(trim, 2),
                     warmup=gap["warmup"],
                     cues={"pitch_move_st": cues["pitch_move_st"],
                           "low_pitch_ms": cues["low_pitch_ms"], "loud_z": cues["loud_z"],
                           "long_run": gap["long_run"], "filler": gap["filler"]})

    def _silence_reply(self, t, quiet_from):
        slot = self._stage + 1
        if slot >= self.c["fade_from_stage"]:
            pool, name, cls = PLAIN, "fade", "soft"
        else:
            pool, name, cls = self._nudges(SILENCE_NUDGE), "silence", "normal"
        r = self._pick(pool, cls)
        if r is None:
            return None
        line, take = r
        return Reply(line=line, take=take, kind="silence_nudge", stage=slot,
                     gain_db=float(self.gains[min(slot, len(self.gains)) - 1]),
                     lane="silence", gap_s=round(t - quiet_from, 3), wait_s=0.0,
                     median_pause_s=round(self.median_pause(), 3), voice=self.voice,
                     take_class=take_class(take), pool=name, trim_db=0.0,
                     warmup=self.talk_s < self.c["warmup_speech_s"])

    def _nudges(self, pool):
        return pool + ([("really", 1)] if self.c["use_really"] else [])

    def _mirror_class(self, cues):
        d = self.c["take_class_db"]
        if cues["rel_db"] <= -d:
            return "soft"
        if cues["rel_db"] >= d:
            return "full"
        return "normal"

    def _trim(self, cues):
        m = self.c["mirror_max_db"]
        return float(np.clip(self.c["mirror"] * cues["rel_db"], -m, m))

    def _pick(self, pool, cls):
        """(line, take) from the pool: not the last line, not in the last 3 if avoidable,
        a take of the wanted loudness class, and a take not used yet if possible."""
        avail = [(n, w) for n, w in pool
                 if n in self.lines and (self.c["use_really"] or n != "really")]
        last = self.recent_lines[-1] if self.recent_lines else None
        choices = ([(n, w) for n, w in avail if n not in self.recent_lines]
                   or [(n, w) for n, w in avail if n != last])
        if not choices:
            return None
        total = sum(w for _, w in choices)
        x = self.rng.random() * total
        for line, w in choices:
            x -= w
            if x < 0:
                break
        takes = self.lines[line]
        for want in (cls, "normal", None):
            pick = [tk for tk in takes if want is None or take_class(tk) == want]
            if pick:
                fresh = [tk for tk in pick if (line, tk) not in self.used_takes]
                return line, self.rng.choice(fresh or pick)
        return line, self.rng.choice(takes)
