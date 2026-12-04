"""The call, as a state machine (v3 brief, section 2).

IDLE -> handset lifted -> CONSENT ("this call is recorded", plain voice, not skippable)
  -> INTRO (soundscape lead-in, then the intro; a press after intro_skip_after_s cuts it)
  -> WAIT_PRESS (the repeat prompt once after repeat_after_s) -> press and release
  -> TALKING (the listener replies; its stage sets the reply gain and the light; from
     [echo] from_stage the caller's own echo creeps in faintly, from [murmur] from_stage
     the murmur of past callers too, a little louder each stage)
  -> the last stage: the light glides to zero -> ECHO_MURMUR (the echo rises to full; the
     murmur 10 s later, if any beds exist), until the hang-up.
Hang-up (pedal down 10 s with no close speech, s2l/hook.py) -> RESET -> IDLE: the light
glides back up, the recording is filed and the murmur job runs, in the background.
No press, or no speech, for 2 min -> PARKED (soundscape only, light up). A press there
starts a fresh session; a hang-up there goes to IDLE.

step(now) does everything: hook events, new mic audio, timers. run() calls it every 20 ms;
tests call it with their own clock. Calls into the mixer, the sound files and the murmur
job are kept in the ADAPTER section at the bottom, so their names are easy to change.
"""
import dataclasses
import logging
import os
import queue
import random
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from . import speech
from .hook import HANGUP, HOLD, PICKUP, RELEASE, RESUME, TAP, Event

log = logging.getLogger("s2l.engine")

IDLE, CONSENT, INTRO, WAIT_PRESS = "IDLE", "CONSENT", "INTRO", "WAIT_PRESS"
TALKING, ECHO_MURMUR, PARKED, RESET = "TALKING", "ECHO_MURMUR", "PARKED", "RESET"
SECS = {INTRO: "intro_s", WAIT_PRESS: "wait_press_s", TALKING: "talking_s",
        ECHO_MURMUR: "echo_s"}   # seconds per state, for the session summary
MAX_REC_S = 4 * 3600   # arecord's own limit: far longer than any visit
PLAY_GRACE_S = 5.0     # a sound still "playing" this long past its length is stuck
ECHO_PATH_DB = -14.0   # the echo path's own gain (brief 6.2), for the loop-gain check
TAIL_S = 2.0           # a recording ends this long after the last close speech


class Quit(Exception):
    pass


class _Null:
    """Stands in for a missing LED client / analytics / status page: calls do nothing."""

    def __getattr__(self, name):
        return lambda *a, **k: None


def _session(**kw):
    """Everything one visit needs; thrown away when it ends."""
    s = SimpleNamespace(rec=None, tail=None, plays=[], intro_due=None, intro_t=None,
                        wait_t=None, repeated=False, press_t=None, last_close_t=None,
                        close_run=0.0, speech_s=0.0, first_speech=False, hold_t=None,
                        hold_spoke=False, stage=0, replies=0, led=1.0,
                        final_t=None, consent_due=None, echo_on=False, echo_db=None,
                        echo_started=False, echo_warned=False, murmur_due=None, murmur_t=None,
                        murmur_db=None, murmur_skipped=False, murmur_bed=None, secs={})
    s.__dict__.update(kw)
    return s


class Engine:
    def __init__(self, cfg, audio, store, events: queue.Queue, rng=None, clock=time.monotonic,
                 *, leds=None, analytics=None, hook=None, mic=None, make_listener=None,
                 lines=None, spawn=None):
        self.cfg, self.audio, self.store, self.events = cfg, audio, store, events
        self.rng, self.clock = rng or random.Random(), clock
        self.leds, self.analytics = leds or _Null(), analytics or _Null()
        self.hook = hook                 # keep_alive(t) while the pedal is held (brief 2.1)
        self.mic = mic or speech.Tail    # mic(wav being recorded) -> .read() new PCM
        self.make_listener, self.lines = make_listener, lines   # lines None: built lines
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        self.status = _Null()            # main.py puts the status page here
        self.assets = Path(store.assets)
        self.s, self.state, self.state_t, self.call_t = None, IDLE, clock(), None
        self.history, self.beat_t, self._echo_w, self._bad = [], -1e9, None, set()

    # ---------- main loop ----------
    def run(self, stop=None):
        self.leds.idle()
        for amb in (self.assets / "mix" / "scape" / "manifest.json",
                    self.assets / "mix" / "ambience.wav"):
            if amb.exists():
                self.audio.ambience(amb, self.cfg["mix"].get("ambience_trim_db", 0.0), 3.0)
                break
        self._rest(True, 0.0)   # on the cradle nobody hears the line: it rests
        faults = 0
        try:
            while stop is None or not stop.is_set():
                try:
                    self.step()
                    faults = 0
                except Quit:
                    return None
                except Exception:   # one bad moment must never kill the booth
                    faults += 1
                    log.exception("engine step failed (%d)", faults)
                    if faults >= 20 and self.s:
                        self._park("error", self.clock())
                if not getattr(self.audio, "alive", lambda: True)():
                    log.error("audio output process died: exiting for a restart")
                    return "audio"
                time.sleep(0.02)
        finally:
            if self.s:
                self._finish("service_stop", self.clock())
        return None

    def step(self, now=None):
        now = self.clock() if now is None else now
        while True:
            try:
                ev = self.events.get_nowait()
            except queue.Empty:
                break
            self._event(ev, now)
        if self.s:
            self._listen()
            self._timers(now)
        if now - self.beat_t >= 5.0:
            self.beat_t = now
            self.leds.heartbeat()

    # ---------- hook events ----------
    def _event(self, ev, now):
        s, st = self.s, self.state
        if ev.kind == "quit":
            raise Quit()
        if ev.kind.startswith("test:"):
            self._test(ev.kind[5:], now)
            return
        if ev.kind == HANGUP:
            if s:
                self._reset(now, None if s.hold_t is None else round(ev.t - s.hold_t, 1))
            elif st == PARKED:
                self._enter(IDLE)
                self._rest(True, 3.0)
        elif ev.kind == RESUME and not s:   # crash restart mid-call: never half a call
            self._enter(PARKED)
        elif ev.kind == PICKUP and not s:
            self._start("lift", now)
        elif ev.kind == HOLD and s:
            s.hold_t, s.hold_spoke = ev.t, False
            self._lst("set_pedal", True)
        elif ev.kind in (TAP, RELEASE) and not s:
            if st == PARKED:
                self._start("rearm", now)
        elif ev.kind in (TAP, RELEASE):
            pressed_t = ev.t if ev.kind == TAP or s.hold_t is None else s.hold_t
            self._lst("set_pedal", False)
            if st == INTRO and s.intro_t is not None and \
                    pressed_t >= s.intro_t + self.cfg["flow"]["intro_skip_after_s"]:
                self._stop_plays()
                self.analytics.event("intro_done", cut=True, voice=s.voice)
                self._press(now)
            elif st == WAIT_PRESS:
                self._stop_plays()
                self._press(now)
            elif st in (TALKING, ECHO_MURMUR):   # after the start the pedal only thocks
                self.analytics.event("pedal", state=st, speech_during=s.hold_spoke,
                                     held_s=None if ev.kind == TAP else round(ev.t - pressed_t, 1))
            s.hold_t, s.hold_spoke = None, False

    # ---------- test buttons (status page) ----------
    TESTS = ("pickup", "talk", "reply", "stage0", "stage1", "stage2", "stage3", "stage4",
             "ending", "murmur", "hangup")

    def test(self, action):
        """A status-page test button. Any thread: it is queued and run on the engine's."""
        if action not in self.TESTS:
            raise ValueError(action)
        self.events.put(Event("test:" + action, self.clock()))

    def _test(self, action, now):
        log.info("test button: %s", action)
        s = self.s
        if s:
            self.analytics.event("test_button", action=action, state=self.state)
        if action == "hangup":
            if s:
                self._reset(now, None)
            elif self.state == PARKED:
                self._enter(IDLE)
                self._rest(True, 3.0)
            return
        if not s:   # every other button starts a call first
            self._start("test", now)
            s = self.s
        if action == "pickup":
            return
        if self.state in (CONSENT, INTRO, WAIT_PRESS):   # skip straight to talking
            self._stop_plays()
            if self.state == CONSENT:
                s.consent_due = None
                self._rest(False, 1.0)
            self._press(now)
        lst, n = s.listener, len(self.cfg["listener"]["stage_gains_db"])
        live = self.state == TALKING and s.final_t is None and lst is not None
        if action == "reply" and live:
            r = lst.force(now)
            if r is not None:
                self._reply(r, now)
            for e in self._lst("pop_events") or ():
                self.analytics.event(e.pop("ev"), **e)
        elif action.startswith("stage") and live:
            lst.jump(int(action[5:]))
        elif action == "ending" and live:
            lst.jump(n + 1)
        elif action == "murmur" and self.state == ECHO_MURMUR and s.murmur_db != 0.0:
            s.murmur_due = now

    # ---------- the session ----------
    def _start(self, via, now):
        sid = self.analytics.start(via) or secrets.token_hex(4)
        lst = self._new_listener()
        s = self.s = _session(sid=sid, t0=now, listener=lst, voice=getattr(lst, "voice", None),
                              last_speech_t=now, rec_t0=now,
                              rec_path=Path(self.store.tmp) / f"{sid}.wav",
                              stream=speech.Stream(self.cfg["audio"]["record_rate"],
                                                   self.cfg["listener"]["speech_threshold"]))
        self.call_t = now
        try:   # the mic is live from pickup: the hang-up check needs it in every state
            s.rec = self.audio.record(s.rec_path, MAX_REC_S, 20)   # 20 ms periods: prompt audio
            s.tail = self.mic(s.rec_path)
        except Exception as e:
            log.error("recording could not start: %s (no mic this session)", e)
        self._mixer("echo_reset")   # the line stays quiet under the consent (no soundscape)
        self._led(1.0, 0.5)
        self._enter(CONSENT)
        # a quiet moment after the lift, then the consent line (_timers starts it)
        s.consent_due = now + self.cfg["flow"].get("consent_delay_s", 1.5)
        if not self.cfg["flow"].get("consent", True):
            self._after_consent(now, played=False)

    def _after_consent(self, now, played=True):
        if played:
            self.analytics.event("consent_played", cut=False)
        self._enter(INTRO)
        lead_s = self.cfg["flow"]["pickup_lead_s"]
        self._rest(False, lead_s)   # the soundscape opens up, then the intro
        self.s.intro_due = now + lead_s

    def _press(self, now):
        s = self.s
        self.analytics.event("press", since_intro_s=None if s.intro_t is None
                             else round(now - s.intro_t, 1))
        s.press_t = s.last_speech_t = now
        self._enter(TALKING)
        self._lst("tick", now)   # the listener's clock starts at the press

    def _timers(self, now):
        s, fl = self.s, self.cfg["flow"]
        for p in [p for p in s.plays if p.h.poll() is not None or now - p.t0 > p.limit]:
            s.plays.remove(p)
            if p.kind == "reply":   # the mixer's own start / end times, for masking
                self._lst("played", p.reply, getattr(p.h, "started", None) or p.t0,
                          getattr(p.h, "ended", None) or now)
        busy = {p.kind for p in s.plays}
        if self.state == CONSENT and s.consent_due is not None:
            if now >= s.consent_due:
                s.consent_due = None
                if not self._play(self._prompt(s.voice, "consent"), "consent", now):
                    self._after_consent(now, played=False)
        elif self.state == CONSENT and "consent" not in busy:
            self._after_consent(now)
        elif self.state == INTRO and s.intro_t is None and now >= s.intro_due:
            s.intro_t = now   # no intro file: straight on to WAIT_PRESS
            self._play(self._prompt(s.voice, "intro"), "intro", now)
        elif self.state == INTRO and s.intro_t is not None and "intro" not in busy:
            self.analytics.event("intro_done", cut=False, voice=s.voice)
            self._enter(WAIT_PRESS)
            s.wait_t = now
        elif self.state == WAIT_PRESS:
            if fl["repeat_after_s"] and not s.repeated and now - s.wait_t >= fl["repeat_after_s"]:
                s.repeated = True
                self._play(self._prompt(s.voice, "repeat"), "repeat", now)
                self.analytics.event("repeat_prompt")
            if now - s.wait_t >= fl["no_press_timeout_s"]:
                self._park("timeout_no_press", now)
        elif self.state in (TALKING, ECHO_MURMUR):
            self._talk(now)

    def _talk(self, now):
        s, lst, lc = self.s, self.s.listener, self.cfg["leds"]
        if self.state == TALKING and s.final_t is None and lst is not None:
            reply = self._lst("tick", now)
            if reply is not None:
                self._reply(reply, now)
            for e in self._lst("pop_events") or ():   # reply_cancelled, stage used up
                self.analytics.event(e.pop("ev"), **e)
            final = lst.stage > len(self.cfg["listener"]["stage_gains_db"])
            if lst.stage != s.stage:   # stage 9 is the reply that never comes
                s.stage = lst.stage
                self._led(lst.led_level(), lc["final_glide_s" if final else "glide_s"])
                if not final:   # test-button jumps land here too, back down included
                    self._stage_levels(now)
            if final:
                s.final_t = now
        if self.state == TALKING and s.final_t is not None and not s.plays \
                and now - s.final_t >= lc["final_glide_s"]:
            self._enter(ECHO_MURMUR)
            self._final_levels(now)
        if s.murmur_due is not None and now >= s.murmur_due:
            s.murmur_due = None
            self._murmur_to(0.0, self.cfg["murmur"]["fade_in_s"], now)
        if now - s.last_speech_t >= self.cfg["flow"]["no_speech_timeout_s"]:
            self._park("timeout_no_speech", now)

    def _reply(self, reply, now):
        s = self.s
        s.replies += 1
        fields = dataclasses.asdict(reply) if dataclasses.is_dataclass(reply) else vars(reply)
        self.analytics.event("reply", led=s.led, **fields)
        if not self._play(self._line(reply.voice or s.voice, reply.line, reply.take), "reply",
                          now, reply.gain_db, reply):
            self._lst("played", reply, now, now)   # a missing file still uses up its stage
        self._publish()

    def _listen(self):
        """New mic audio: speech, close speech (the hang-up check), the listener, the echo."""
        s, h, thr = self.s, self.cfg["hook"], self.cfg["listener"]["speech_threshold"]
        pcm = s.tail.read() if s.tail else b""
        if not pcm:
            return
        for c in s.stream.feed(pcm):
            t = s.rec_t0 + c.t
            loud = speech.band_db(c.x) >= h["close_db"]
            prob = c.prob if c.prob is not None else float(loud)   # no model: level alone
            if prob >= thr and loud:   # close speech: a mouth at the handset
                s.close_run += speech.CHUNK_S
                s.last_close_t = t
                if s.close_run >= h["close_min_s"]:
                    if self.hook is not None:
                        self.hook.keep_alive(t)
                    s.hold_spoke = s.hold_spoke or s.hold_t is not None
            else:
                s.close_run = 0.0
            if s.press_t is None:
                continue
            if prob >= thr:
                s.last_speech_t = max(s.last_speech_t, t)
                s.speech_s += speech.CHUNK_S
                if not s.first_speech:
                    s.first_speech = True
                    self.analytics.event("first_speech", latency_s=round(t - s.press_t, 1))
            self._lst("chunk", t, prob, c.x)
            if s.echo_on:
                self._mixer("echo_speaking", prob >= thr and loud)
        if s.echo_on:
            self._echo_feed(pcm)

    # ---------- endings ----------
    def _park(self, why, now):
        self._finish(why, now, fade=3.0)
        self._enter(PARKED)
        self._led(1.0, self.cfg["leds"]["reset_glide_s"])

    def _reset(self, now, held_s):
        self._finish("hangup", now, held_s=held_s)
        self._enter(RESET)
        self._led(1.0, self.cfg["leds"]["reset_glide_s"])   # the glide carries on by itself
        self._rest(True, 0.3)
        self._enter(IDLE)

    def _finish(self, why, now, held_s=None, fade=0.3):
        """Close the session: sounds off, summary written, recording filed in the background."""
        s, r, m = self.s, self.cfg["recording"], self.cfg["murmur"]
        self._enter(self.state)   # counts the last state's seconds
        self.s = self.call_t = None
        self._mixer("hush", fade)   # voices, echo and murmur out; the soundscape stays
        self._mixer("echo_mute", fade)
        self._mixer("murmur_stop", fade)
        keep = (s.rec is not None and s.press_t is not None and self.store.can_record()
                and s.speech_s >= r["min_speech_s"])
        stem = self.store.session_stem(s.sid)
        summary = dict(s.secs, held_s=held_s, voice=s.voice, murmur_bed=s.murmur_bed,
                       murmur_s=round(now - s.murmur_t, 1) if s.murmur_t else 0,
                       recording=f"{stem}.{r['format']}" if keep else None)
        try:
            st = s.listener.stats() if s.listener else {}
            st["talk_time_s"] = st.pop("talk_s", None)
            summary.update({k: v for k, v in st.items() if k not in ("stage", "replies")})
        except Exception as e:
            log.warning("listener stats: %s", e)
        trips = self._mixer("echo_trips")
        if trips:   # the feedback watchdog muted the echo during this session
            self.analytics.event("echo_guard", count=trips)
        self.analytics.end(why, **summary)
        ingest =keep and m["enabled"] and s.speech_s >= m["min_session_speech_s"]
        start = None if s.press_t is None else max(0.0, s.press_t - s.rec_t0)
        end = None if s.last_close_t is None else s.last_close_t - s.rec_t0 + TAIL_S
        self.spawn(lambda: self.store.finish_recording(
            s.rec, s.rec_path, stem, start, end, keep,
            (lambda wav: self._murmur_ingest(wav, s.sid)) if ingest else None))

    # ---------- small helpers ----------
    def _enter(self, state):
        now = self.clock()
        if self.s and self.state in SECS:
            k = SECS[self.state]
            self.s.secs[k] = round(self.s.secs.get(k, 0) + now - self.state_t, 1)
        if state != self.state:
            log.info("state %s", state)
            self.history = self.history[-4000:] + [state]
        self.state, self.state_t = state, now
        self._publish()

    def _publish(self):
        s = self.s
        try:
            self.status.set(state=self.state, stage=s.stage if s else 0,
                            replies=s.replies if s else 0, led=s.led if s else 1.0,
                            echo=bool(s and s.echo_on), murmur=bool(s and s.murmur_t),
                            sid=s.sid if s else None)
        except Exception as e:
            log.debug("status: %s", e)

    def _lst(self, name, *a):
        lst = self.s.listener if self.s else None
        try:
            return None if lst is None else getattr(lst, name)(*a)
        except Exception:   # logged once per kind, not every 20 ms
            (log.debug if name in self._bad else log.exception)("listener.%s failed", name)
            self._bad.add(name)
            return None

    def _new_listener(self):
        try:
            if self.make_listener is None:
                from .listener import Listener
                self.make_listener = Listener
            return self.make_listener(self.cfg, self.lines if self.lines is not None
                                      else self._lines(), rng=self.rng)
        except Exception:
            log.exception("no listener this session")
            return None

    def _led(self, level, glide_s):
        if self.s:
            self.s.led = level
            self._publish()
        self.leds.level(level, glide_s)

    def _play(self, path, kind, now, gain_db=0.0, reply=None):
        h = self._sound(path, gain_db)
        if h is not None:
            from .audio import wav_duration
            limit = (wav_duration(path) or 30.0) * getattr(self.audio, "speed", 1.0)
            self.s.plays.append(SimpleNamespace(h=h, kind=kind, t0=now, reply=reply,
                                                limit=limit + PLAY_GRACE_S))
        return h is not None

    def _stop_plays(self):
        for p in self.s.plays:
            self._stop(p.h)
        self.s.plays.clear()

    def _rest(self, rest, fade_s):
        try:
            self.audio.rest(rest, fade_s)
        except Exception as e:
            log.warning("rest(%s): %s", rest, e)

    def _stage_db(self, section, stage):
        """[echo] / [murmur] level for a listener stage before the final, relative dB
        (0 = full), or None = silent. stage_db[0] is for from_stage, the last entry
        holds for every later stage; a single number holds for all. from_stage 0: off."""
        c = self.cfg[section]
        first = c.get("from_stage", 0)
        if not first or stage < first:
            return None
        tab = c.get("stage_db", 0.0)
        tab = list(tab) if isinstance(tab, (list, tuple)) else [tab]
        return float(tab[min(stage - first, len(tab) - 1)]) if tab else 0.0

    def _stage_levels(self, now):
        """The listener's stage moved (a reply, or a test button): echo and murmur follow."""
        e, m = self.cfg["echo"], self.cfg["murmur"]
        self._echo_to(self._stage_db("echo", self.s.stage), e.get("stage_ramp_s", 6.0))
        if m["enabled"]:
            self._murmur_to(self._stage_db("murmur", self.s.stage), m.get("stage_ramp_s", 6.0), now)

    def _final_levels(self, now):
        """The light is out: the echo rises to full, the murmur start_after_echo_s later."""
        self._echo_to(0.0, self.cfg["echo"]["fade_in_s"])
        if self.cfg["murmur"]["enabled"]:
            self.s.murmur_due = now + self.cfg["murmur"]["start_after_echo_s"]

    def _echo_safe(self):
        e = self.cfg["echo"]
        return e["coupling_db"] > -90 and e["coupling_db"] + ECHO_PATH_DB <= -e["loop_margin_db"]

    def _echo_to(self, db, ramp_s):
        """Echo to db (relative to [echo] level_db) over ramp_s; None fades it out. It
        never comes on unless the coupling is measured and the loop gain is safe."""
        s, e = self.s, self.cfg["echo"]
        if db is None:
            if s.echo_on:
                s.echo_on, s.echo_db = False, None
                self._mixer("echo_mute", ramp_s)
                self._publish()
            return
        if not e["enabled"] or (s.echo_on and s.echo_db == db):
            return
        if not self._echo_safe():
            if not s.echo_warned:
                s.echo_warned = True
                log.warning("echo stays off: coupling_db not measured, or the loop gain too high")
            return
        s.echo_on, s.echo_db = True, db   # _listen feeds the mic to it from now on
        self._mixer("echo_gain", db, ramp_s)
        if not s.echo_started:
            s.echo_started = True
            self.analytics.event("echo_start", stage=s.stage, db=db)
        self._publish()

    def _murmur_to(self, db, ramp_s, now):
        """Murmur to db (relative to the beds as built) over ramp_s, starting a bed if
        none plays yet; None fades it out."""
        s = self.s
        if db is None:
            if s.murmur_t is not None:
                self._mixer("murmur_stop", ramp_s)
                s.murmur_t = s.murmur_db = None
                self._publish()
            return
        if s.murmur_t is None:
            self._murmur_start(now, db, ramp_s)
        elif s.murmur_db != db:
            s.murmur_db = db
            self._mixer("murmur_gain", db, ramp_s)

    def _murmur_start(self, now, db, ramp_s):
        s, beds = self.s, self._beds()
        if not beds:
            if not s.murmur_skipped:
                s.murmur_skipped = True
                self.analytics.event("murmur_start", skipped=True, why="no_bed")
            return
        bed = self.rng.choice(beds)
        s.murmur_t, s.murmur_bed, s.murmur_db = now, Path(bed).name, db
        self._mixer("murmur_bed", [bed] + [b for b in beds if b != bed])
        self._mixer("murmur_gain", db, ramp_s)
        self.analytics.event("murmur_start", bed=Path(bed).name, stage=s.stage, db=db)
        self._publish()

    # ---------- ADAPTER: names in other modules (fix here if they change) ----------
    def _sound(self, path, gain_db=0.0):
        """One-shot voice at gain_db relative to its built level; a handle with poll()/kill()."""
        if path is None or not (Path(path).exists() or getattr(self.audio, "simulated", False)):
            log.warning("missing sound %s", path)
            return None
        try:
            try:
                return self.audio.play(path, duck=False, gain_db=gain_db)
            except TypeError:   # a backend without a gain offset
                return self.audio.play(path, duck=False)
        except Exception as e:
            log.warning("playback could not start for %s: %s", path, e)
            return None

    def _stop(self, h):
        try:
            h.kill(0.3)   # a 0.3 s fade
        except Exception as e:
            log.warning("stop: %s", e)

    def _mixer(self, op, *a):
        """echo_reset(), echo_gain(db, ramp_s), echo_mute(ramp_s), echo_speaking(flag),
        murmur_bed(paths), murmur_gain(db, ramp_s), murmur_stop(fade_s), hush(fade_s),
        live() -> fd. Gains are relative to the configured / built level (0 = full)."""
        fn = getattr(self.audio, op, None)
        try:
            return fn(*a) if fn else log.info("audio has no %s(): skipped", op)
        except Exception as e:
            log.warning("%s: %s", op, e)
            return None

    def _echo_feed(self, pcm):
        """Mic PCM to the mixer's echo layer, through the pipe audio.live() opens."""
        if self._echo_w is None:
            self._echo_w = self._mixer("live") or -1
        if self._echo_w >= 0:
            try:
                os.write(self._echo_w, pcm)
            except BlockingIOError:
                pass   # the mixer is behind: drop it, the delay line absorbs the gap
            except OSError as e:
                log.warning("echo pipe: %s", e)
                self._echo_w = None

    def _soundscape(self, name, *a, default=None):
        try:
            from . import soundscape
            return getattr(soundscape, name)(self.assets, *a)
        except Exception as e:
            log.debug("soundscape.%s: %s", name, e)
            return default

    def _lines(self):
        return self._soundscape("listener_lines", default={}) or {}

    def _line(self, voice, line, take):
        return self._soundscape("listener_path", voice, line, take)

    def _prompt(self, voice, name):   # consent (plain voice: None), intro, repeat
        return self._soundscape("prompt_path", voice, name,
                                default=self.assets / "mix" / f"{name}.wav")

    def _beds(self):
        try:
            from . import murmur
            return list(murmur.beds(Path(self.cfg["paths"]["data_dir"])))
        except Exception as e:
            log.debug("murmur beds: %s", e)
            return []

    def _murmur_ingest(self, wav, sid):
        """Cut the session into the murmur pool and rebuild a bed, at the lowest priority.
        Runs on the filing thread, so waiting for it never holds up the booth."""
        cfg_path = self.cfg["paths"].get("config")
        cmd = [sys.executable, "-m", "s2l.murmur", *(["--config", cfg_path] if cfg_path else []),
               "ingest", str(wav), sid]
        try:
            subprocess.run(cmd, capture_output=True, timeout=3600,
                           preexec_fn=(lambda: os.nice(19)) if hasattr(os, "nice") else None,
                           cwd=str(Path(__file__).resolve().parent.parent))
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("murmur ingest: %s", e)
            return
        try:   # what the job did, for the analytics log (outside any session)
            from . import murmur
            st = murmur.status(self.store.root)
            for ev, key in (("murmur_ingest", "last_ingest"), ("murmur_bed", "last_build")):
                info = dict(st.get(key) or {})
                if info:
                    info["at"] = info.pop("t", None)   # keep the event's own clock field
                    self.analytics.event(ev, **info)
        except Exception as e:
            log.debug("murmur status: %s", e)
