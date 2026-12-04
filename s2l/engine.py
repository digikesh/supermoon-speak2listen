"""Call state machine (docs/design.md section 3).

IDLE -> pickup -> LEAD_IN (void fades in, ~3 s) -> GREETING (intro, once per call)
  -> [record starts] tone_ready -> RECORDING -> tap (or max length) -> tone_sent
  -> VOID_WAIT (processing runs meanwhile) -> OUTRO (only if the message was saved)
  -> REPLY (stranger) | ECHO (own take) -> WAIT_NOTE: the line stays open and nothing is
  recorded until the visitor presses the paddle again (after_reply: "...will you send
  another note?"; silence_note once if they don't) -> tap -> tone_ready/RECORDING
  (no intro). Only the first take of a call starts by itself, right after the intro.
Hang-up is honoured everywhere: audio stops, an unsent take is deleted. A take counts as
sent from the moment the tap is confirmed (the worker owns it before the sent pips play).
One exception (HOLD_HINT): a paddle press held into a "hang-up" around the end of the
intro, while the mic still hears someone talking, is a visitor holding the paddle like a
push-to-talk button. The booth plays "release the paddle to start speaking" and records
once they let go, instead of ending the call.

Spoken nudges (docs/voice-lines.md): optional recordings, each played only if its asset
exists. With none recorded the flow is exactly the one above.
"""
import logging
import queue
import threading
import time
import wave
from pathlib import Path

from . import process, speech, vad
from .audio import wav_duration
from .hook import HANGUP, HOLD, PICKUP, RELEASE, RESUME, TAP, Event

log = logging.getLogger("s2l.engine")


class HungUp(Exception):
    """t = when the hook classifier fired the hang-up (press start + hangup_ms)."""

    def __init__(self, t=None):
        super().__init__(t)
        self.t = t


class Quit(Exception):
    pass


class RecordFailed(Exception):
    """arecord could not start or died early (USB card unplugged, device busy)."""


class _NoVoice(Exception):
    """The live speech check heard no voice at all: the take is discarded unheard."""


class _Silence(Exception):
    """Nobody has spoken since the tone: the take is dropped for the silence nudge."""


# what the take came to (set by _prepare) -> the spoken nudge for it, if recorded
NUDGES = {"no_tap": "nudge_no_tap", "unheard": "nudge_unheard", "short": "nudge_short",
          "empty": "nudge_empty"}
HISTORY_MAX = 4000     # the state history is for tests and the log, not an archive
PLAY_GRACE_S = 5.0     # a sound still "playing" this long past its length is stuck


class Engine:
    def __init__(self, cfg, audio, store, light, events: queue.Queue, rng,
                 clock=time.monotonic):
        self.cfg, self.audio, self.store, self.light = cfg, audio, store, light
        self.events, self.rng, self.clock = events, rng, clock
        self.assets = store.assets
        self.device_errors = 0
        self.history = []  # (state, info) for tests/logging
        self._released_t = None   # last PICKUP (paddle released) seen while in a call
        self._held_t = None       # hang-up seen while the intro played on (hold_through_intro)
        self._intro_end = None
        self._hint_used = False
        self._silence_nudged = False
        self._pending = None      # an event handed back to run() (pickup during hang-up)
        self._hung = None         # (state, t) of the last hang-up, for the long-press nudge
        # for the status monitor (s2l/status.py)
        self.state, self.state_t, self.call_t = "IDLE", clock(), None
        self.calls_today, self._calls_day, self.last_take = 0, None, None

    # ---------- helpers ----------
    def _note(self, state, info=""):
        self.history.append((state, info))
        if len(self.history) > HISTORY_MAX:
            del self.history[:HISTORY_MAX // 2]
        self.state, self.state_t = state, self.clock()
        log.info("state %s %s", state, info)

    def _wait(self, proc=None, seconds=None, accept_tap=False, tap_after=None, hold_ok=False,
              accept_hold=False):
        """Wait for proc to finish / timeout / tap. Hang-up raises HungUp.
        Taps whose press started before `tap_after` are ignored.
        hold_ok: a hang-up is only noted in self._held_t (the intro plays on; the caller
        decides afterwards whether it was a held paddle or a real hang-up).
        accept_hold: a HOLD (paddle down 1.2 s, reset_ms mode) returns ("hold", press
        start). Anywhere else a hold means nothing: only the reset (HANGUP) counts."""
        deadline = None if seconds is None else self.clock() + seconds
        while True:
            try:
                ev = self.events.get(timeout=0.02)
            except queue.Empty:
                ev = None
            if ev is not None:
                if ev.kind == "quit":
                    if proc:
                        proc.kill()
                    raise Quit()
                if ev.kind == HANGUP and hold_ok:
                    self._held_t, self._released_t = ev.t, None
                    continue
                if ev.kind == HANGUP:
                    if proc:
                        proc.kill()
                    raise HungUp(ev.t)
                if ev.kind in (PICKUP, RELEASE):  # paddle released again (after a hold)
                    self._released_t = ev.t
                if ev.kind == HOLD and accept_hold:
                    return ("hold", ev.t)
                if ev.kind == TAP and accept_tap and (tap_after is None or ev.t >= tap_after):
                    return ("tap", ev.t)
            if proc is not None and proc.poll() is not None:
                return ("done", None)
            if deadline is not None and self.clock() >= deadline:
                return ("timeout", None)

    def _play(self, path, duck=False, hold_ok=False):
        """duck=True for voices: the ambience dips under them.
        Returns True if the sound played through. False (missing file, device lost, player
        stuck) returns at once, so callers that loop on it must pause themselves."""
        path = Path(path)
        if not path.exists():
            log.warning("missing audio %s", path.name)
            return False
        try:
            proc = self.audio.play(path, duck=duck)
        except Exception as e:  # e.g. the player could not be spawned
            self.device_errors += 1
            log.warning("playback could not start for %s: %s", path.name, e)
            return False
        # a player that never reports the end must not hold the call forever
        limit = wav_duration(path) * getattr(self.audio, "speed", 1.0) + PLAY_GRACE_S
        how, _ = self._wait(proc, seconds=limit, hold_ok=hold_ok)
        if how == "timeout":
            proc.kill()
            self.device_errors += 1
            log.error("playback stuck for %s: stopped after %.0f s", path.name, limit)
            return False
        rc = proc.poll()
        if rc not in (0, None):
            self.device_errors += 1
            log.warning("playback failed (rc=%s) for %s", rc, path.name)
            return False
        self.device_errors = 0
        return True

    def _drain(self, hung=False, first=None):
        """Clear the queue after a call. Taps are always dropped.
        first: an event to count as if it had been queued before all the others.
        hung=True (the call ended in a hang-up): keep a quit, and a pickup only if no
        hang-up follows it, because that pickup is the handset being lifted again.
        hung=False (the call ended any other way): keep hang-ups, pickups and quits in
        order, so whatever runs next still sees the handset go down."""
        evs = [first] if first else []
        while True:
            try:
                evs.append(self.events.get_nowait())
            except queue.Empty:
                break
        if hung:
            quits = [ev for ev in evs if ev.kind == "quit"]
            pickup = None
            for ev in evs:
                if ev.kind == HANGUP:
                    pickup = None
                elif ev.kind in (PICKUP, RESUME):
                    pickup = ev
            evs = quits + ([pickup] if pickup else [])
        else:
            evs = [ev for ev in evs if ev.kind != TAP]
        for ev in evs:
            self.events.put(ev)

    # ---------- main loop ----------
    def run(self, stop=None):
        self.light.set("idle")
        # the open line: runs under everything, never silent. The live generative scape
        # (s2l/scape.py) if built, else a fixed loop
        for amb in (self.assets / "mix" / "scape" / "manifest.json",
                    self.assets / "mix" / "ambience.wav"):
            if amb.exists():
                self.audio.ambience(amb, 0.0, 3.0)
                break
        self._rest(True, 0.0)   # on-hook: nobody hears the line, so it rests until a pickup
        faults = 0
        while stop is None or not stop.is_set():
            ev, self._pending = self._pending, None
            if ev is None:
                try:
                    ev = self.events.get(timeout=0.2)
                except queue.Empty:
                    # the output mixer process is gone and nothing brings it back: leave,
                    # so systemd starts the service (and the mixer) again
                    if not getattr(self.audio, "alive", lambda: True)():
                        log.error("audio output process died: exiting for a restart")
                        return "audio"
                    continue
            if ev.kind == "quit":
                return
            if ev.kind in (PICKUP, RESUME):
                nudge = "nudge_press" if ev.kind == PICKUP and self._long_press(ev) else None
                try:
                    self.call(greet=(ev.kind == PICKUP and not nudge), nudge=nudge)
                    faults = 0
                except Quit:
                    return
                except Exception:
                    # never let one bad call kill the booth. The handset is still up: carry
                    # on once at the tone; if that fails too, hold the open line (the
                    # ambience keeps running) until the handset goes down
                    faults += 1
                    log.exception("call failed (%d)", faults)
                    try:
                        if faults == 1:
                            self._wait(seconds=1.0)
                            self._pending = Event(RESUME, self.clock())
                        else:
                            self._hold_until_hangup()
                            faults = 0
                    except HungUp:
                        faults = 0
                        self._note("IDLE")
                    except Quit:
                        return

    def _rest(self, rest, fade_s):
        try:
            getattr(self.audio, "rest", lambda *a: None)(rest, fade_s)
        except Exception as e:   # never let the idle optimisation break a call
            log.warning("rest(%s): %s", rest, e)

    def _hold_until_hangup(self):
        self._note("FAULT")
        self.light.set("idle")
        self._rest(False, 1.0)   # the handset is still up: keep the line open
        try:
            self._wait()   # returns only by raising HungUp / Quit
        finally:
            self._rest(True, 3.0)

    def _long_press(self, ev):
        """Was this pickup the release of a long press during a recording? The visitor
        held the yellow button to send, it read as a hang-up, and they are still there.
        Only acted on if the nudge is recorded (otherwise: a new call, as before)."""
        hung, self._hung = self._hung, None
        if not hung or hung[0] != "RECORDING" or hung[1] is None:
            return False
        if not 0 <= ev.t - hung[1] <= self.cfg["void"]["long_press_s"]:
            return False
        return self._asset("nudge_press.wav").exists()

    def call(self, greet=True, nudge=None):
        v = self.cfg["void"]
        sent_ids, heard_ids = [], []
        last_good = self.clock()
        untapped = rec_fails = 0
        take = result = requeue = None
        hung = need_press = heard = False
        self._intro_end, self._hint_used, self._released_t = None, False, None
        self._held_t = None
        self._silence_nudged, self._hung = False, None
        self._tail = None
        self._sent_ids, self._heard_ids = sent_ids, heard_ids   # for the voices in the wait
        voices_now = False
        day = time.strftime("%Y%m%d")
        if day != self._calls_day:
            self._calls_day, self.calls_today = day, 0
        self.calls_today += 1
        self.call_t = self.clock()
        self._note("CALL", "pickup" if greet else nudge or "resume")
        self.light.set("offhook")
        self._rest(False, 2.0)   # the line wakes and fades in under the lead-in
        try:
            first_wait = False
            if greet:
                self._lead_in()
                self._intro()
                # the first note waits for a press too (time to think what to say), unless
                # the visitor was just told "release the paddle to start speaking"
                if self.cfg["void"].get("first_needs_press", True) and not self._hint_used:
                    need_press = first_wait = True
            elif nudge:
                self._nudge(nudge)
            while True:
                if (self.clock() - last_good > v["idle_park_s"] or untapped >= 2
                        or rec_fails >= 2):
                    self._park()
                if need_press:   # every note starts with a paddle press (first_needs_press)
                    self._await_press(heard, first=first_wait, voices_now=voices_now)
                    need_press = heard = first_wait = voices_now = False
                try:
                    take, info = self._record()
                except HungUp as h:
                    if not self._held_talking(h):
                        raise
                    self._hold_hint()
                    continue
                except _NoVoice:    # nobody spoke: nothing kept, nothing played back
                    untapped += 1
                    if (self.assets / "mix" / "error.wav").exists():   # lost
                        self._play(self.assets / "mix" / "error.wav")
                    self._nudge("nudge_unheard")
                    self._note("NOTHING", "no voice")
                    # dropped: no going back to a silent wait, the voices come in
                    need_press, heard, voices_now = True, False, True
                    continue
                except _Silence:    # nobody spoke: say so, then the tone again
                    self._nudge("nudge_silence")
                    continue
                except RecordFailed as e:   # no capture: never loop hot on a dead device
                    rec_fails += 1
                    self.device_errors += 1
                    log.error("recording failed (%d): %s", rec_fails, e)
                    self._wait(seconds=1.5)
                    continue
                rec_fails = 0
                # the take goes to the worker (process + store) and the visitor carries on:
                # nothing here waits for it, except without the live speech check
                stored = {}
                sent_ids.append(Path(take).stem)   # never handed back as their own reply
                worker = threading.Thread(target=self._prepare,
                                          args=(take, info, sent_ids, stored), daemon=True)
                worker.start()
                take = None  # sent: owned by the worker now, a hang-up must not delete it
                self._play(self._asset("tone_sent.wav"))
                voiced, why = info.get("voiced"), None
                if voiced is None:   # no live check: the worker's verdict, during the void
                    if not self._void_wait(worker):
                        log.error("processing timed out: treating the take as unheard")
                        why = "processing timed out"
                    voiced = bool(stored.get("valid"))
                    kept = bool(stored.get("stored"))
                else:                # live check: known now, the worker stores meanwhile
                    length = info.get("length_s")
                    long_enough = (length is None
                                   or length >= self.cfg["message"]["min_length_s"])
                    kept = bool(info["tapped"] and voiced and long_enough)
                untapped = 0 if info["tapped"] else untapped + 1
                if voiced:
                    last_good = self.clock()
                if kept:     # "received", then the outro
                    self._play_if_present("OUTRO", "outro.wav")
                else:        # lost: not kept
                    if (self.assets / "mix" / "error.wav").exists():
                        self._play(self.assets / "mix" / "error.wav")
                    self._nudge(NUDGES.get("unheard" if not voiced else
                                           "no_tap" if not info["tapped"] else "short"))
                # never their own voice back. A stranger's note, or the line itself
                pick = None
                if voiced and info["tapped"] and self.rng.random() < v["reply_probability"]:
                    pick = self.store.choose(self.rng, exclude_ids=sent_ids + heard_ids,
                                             fresh_exclude_s=v.get("fresh_exclude_s", 900),
                                             recent_exclude=v.get("recent_exclude", 3))
                out = None
                if pick:
                    heard_ids.append(pick["id"])
                    result = {}
                    out = self._reply_render(pick, result,
                                             self._party_others(pick, sent_ids + heard_ids))
                if out:
                    self.light.set("playback")
                    self._note("REPLY", pick["id"])
                    try:
                        self._play(out, duck=True)
                    finally:
                        Path(out).unlink(missing_ok=True)
                    self.store.mark_played(pick["id"])
                    heard = True
                else:   # silence: the open line is enough; silence_note follows if no press
                    self._note("NOTHING", why or ("no reply" if voiced else "no voice"))
                    voices_now = not voiced   # a dropped take: voices, not a silent wait
                result = None
                need_press = True
                self.light.set("offhook")
        except HungUp as h:
            self._hung = (self.state, h.t)
            self._note("HANGUP")
            if take is not None:  # unsent take: never reaches the void
                Path(take).unlink(missing_ok=True)
            # the paddle was let go again while the booth was still deciding whether this
            # was a hang-up (_held_talking): the handset is up, so that is a new pickup
            if h.t is not None and self._released_t is not None and self._released_t > h.t:
                requeue = Event(PICKUP, self._released_t)
            hung = True
        finally:
            self.light.set("idle")
            if result is not None:   # hang-up while waiting or during the outro
                self._abandon(result)
            self._drain(hung=hung, first=requeue)
            self.call_t = None
            self._rest(True, 3.0)
            self._note("IDLE")
        if hung:
            self._hang_up_sound()

    @staticmethod
    def _abandon(result):
        """Nobody will hear this take's render: whoever comes second, this thread or the
        worker (_prepare), deletes it."""
        result["abandoned"] = True
        if result.get("render"):
            Path(result["render"]).unlink(missing_ok=True)

    def _record(self):
        """Start capture, play the 'speak now' tone, record until the take ends:
        tap        the visitor pressed to send
        end        (live speech model) they spoke, then went quiet for end_silence_s:
                   holding the handset without pressing. Sent, with the chime.
        cap        max_s (5 min) reached. Sent if the speech model is running (it decides
                   later whether a voice is in it); without it, never stored, as before.
        no_voice   (live speech model) nobody has spoken for no_voice_s: _NoVoice, the
                   take is discarded unheard.
        The live check reads the take while arecord writes it (s2l/speech.py Stream)."""
        m = self.cfg["message"]
        path = self.store.new_take_path()
        rec_t0 = self.clock()
        try:
            rec = self.audio.record(path, m["max_s"])
        except Exception as e:   # arecord missing, out of memory, ...
            raise RecordFailed(f"capture could not start: {e}") from e
        tone = self._asset("tone_ready.wav")
        # silence nudge: only if recorded, once per call (off: exactly the old wait)
        nudge_s = self.cfg["void"]["silence_nudge_s"]
        if (self._silence_nudged or not 0 < nudge_s < m["max_s"]
                or not self._asset("nudge_silence.wav").exists()):
            nudge_s = 0
        live = None
        if m["speech_check"] and not getattr(self.audio, "simulated", False):
            live = speech.Stream(self.cfg["audio"]["record_rate"], m["speech_threshold"])
            if not live.ok:
                live = None
        press_t = None
        try:
            # capture is already open while the tone plays, so the first syllable
            # isn't lost to arecord start-up; the tone itself is skipped in analysis
            self._wait(seconds=0.12)
            self._play(tone)
            tone_end = self.clock()
            # a press straight after the tone would send nothing: paddle spam, not a send
            self._tap_from = tone_end + (self.cfg["hook"].get("min_take_ms", 1000) / 1000
                                         * getattr(self.audio, "speed", 1.0))
            self.light.set("recording")
            self._note("RECORDING")
            mx = self.cfg["mix"]   # the line stays open while they speak, but further back
            self.audio.ambience_level(mx["ambience_rec_db"] - mx["ambience_db"], 0.8)
            if live is None:
                how, press_t = self._record_level(rec, path, rec_t0, tone_end, nudge_s)
            else:
                self._tail = _Tail(path)
                how, press_t = self._record_live(rec, path, rec_t0, tone_end, nudge_s, live)
            if how == "done" and self.clock() - rec_t0 < m["max_s"]:
                # arecord runs 5 s past max_s, so it only ends by itself this early when
                # it failed: card unplugged, device busy, disk full
                raise RecordFailed(f"arecord ended by itself (rc={rec.poll()})")
            if how == "no_voice":
                raise _NoVoice()
            if how in ("tap", "end"):
                self._wait(seconds=self.cfg["audio"]["postroll_ms"] / 1000)
            rec.stop()
            if live is not None:   # the last half second, written after the last look
                try:
                    tail = self._tail.read()
                    if tail:
                        live.feed(tail)
                except Exception as e:
                    log.warning("live speech check (tail): %s", e)
        except BaseException:
            rec.kill()
            Path(path).unlink(missing_ok=True)
            raise
        finally:
            self.audio.ambience_level(0.0, 1.2)
        if how == "timeout":
            how = "cap"
        # map monotonic times onto file time (capture starts shortly after spawn)
        ignore_head = max(0.0, tone_end - rec_t0 - 0.1)
        end_limit = None
        if how == "tap" and press_t is not None:
            end_limit = max(ignore_head + 0.2, press_t - rec_t0)
        if getattr(self.audio, "simulated", False):
            ignore_head, end_limit = 0.0, None
        length_s = (end_limit if end_limit is not None else self.clock() - rec_t0) - ignore_head
        if how == "end":   # what counts is the talking, not the quiet hold after it
            length_s = live.last + m["pad_after_s"]
        if getattr(self.audio, "simulated", False):
            length_s = None  # mock: measured from the file instead
        sent = how in ("tap", "end") or (how == "cap" and live is not None)
        # did the live check hear a voice? (None: no live check, the worker decides)
        voiced = None if live is None else (live.first is not None
                                            and live.speech_s >= m["min_speech_s"])
        info = {"tapped": sent, "ignore_head": ignore_head, "end_limit": end_limit,
                "how": how, "length_s": length_s, "voiced": voiced}
        self._note("SENT", how)
        return path, info

    def _record_level(self, rec, path, rec_t0, tone_end, nudge_s):
        """No speech model: wait for a tap or max length (the silence nudge on level)."""
        m = self.cfg["message"]
        how, press_t = self._note_wait(rec, nudge_s or m["max_s"])
        if nudge_s and how == "timeout":
            if self._silent_so_far(path, tone_end - rec_t0, nudge_s):
                self._silence_nudged = True
                raise _Silence()
            how, press_t = self._note_wait(rec, m["max_s"] - nudge_s)
        return how, press_t

    def _note_wait(self, rec, seconds):
        """_wait while a note records: a tap sends; a hold (paddle down 1.2 s) plays
        "release the paddle", and letting go sends the note, cut where the press began,
        so neither the hint nor the paddle is in it. Held to reset_ms: the reset."""
        how, press_t = self._wait(rec, seconds=seconds, accept_tap=True,
                                  tap_after=self._tap_from, accept_hold=True)
        if how == "hold":
            return self._hold_in_note(rec, press_t)
        return how, press_t

    def _hold_in_note(self, rec, press_t):
        self._released_t = None
        self._note("HOLD_HINT")
        hint = self._asset("hold_hint.wav")
        proc = None
        if hint.exists():
            try:
                proc = self.audio.play(hint, duck=True)
            except Exception as e:
                log.warning("hint could not play: %s", e)
        try:
            while self._released_t is None:   # the reset (HungUp) ends this otherwise
                self._wait(seconds=0.05)
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
        self._note("RELEASED")
        return "tap", press_t

    def _record_live(self, rec, path, rec_t0, tone_end, nudge_s, live):
        """Listen to the take as it is written: tap / end of speech / cap / no voice."""
        m = self.cfg["message"]
        rate = self.cfg["audio"]["record_rate"]
        cap = rec_t0 + m["max_s"]
        skip = int(max(0.0, tone_end - rec_t0) * rate) * 2   # bytes of the tone to skip
        reader = self._tail
        while True:
            left = cap - self.clock()
            if left <= 0:
                return "cap", None
            how, press_t = self._note_wait(rec, min(0.5, left))
            if how != "timeout":
                return how, press_t
            data = reader.read()
            if skip and data:
                cut = min(skip, len(data))
                data, skip = data[cut:], skip - cut
            if data:
                try:
                    live.feed(data)
                except Exception as e:   # never lose a take to the live check
                    log.warning("live speech check stopped: %s", e)
                    return self._note_wait(rec, max(0.0, cap - self.clock()))
            heard = live.t              # seconds analysed since the tone
            if live.last is None:       # nobody has spoken yet
                if nudge_s and heard >= nudge_s and not self._silence_nudged:
                    self._silence_nudged = True
                    raise _Silence()
                if heard >= m["no_voice_s"]:
                    log.info("no voice %.0f s after the tone: discarding", heard)
                    return "no_voice", None
            elif heard - live.last >= m["end_silence_s"]:
                log.info("quiet %.0f s after the last words: sending", heard - live.last)
                return "end", None

    def _silent_so_far(self, path, skip_s, expect_s):  # (no speech model: level only)
        """Has the mic heard no voice since the tone? Reads the take while arecord is
        still writing it. Any doubt (file unreadable, too little captured yet, room
        noise) answers False: the take just carries on, as it would without the nudge."""
        v = self.cfg["void"]
        rate = self.cfg["audio"]["record_rate"]
        snap = self.store.tmp / "silence.wav"
        try:
            data = Path(path).read_bytes()
            i = data.find(b"data", 0, 4096)
            body = data[i + 8:] if i >= 0 else data[44:]
            body = body[int(max(0.0, skip_s) * rate) * 2:]
            body = body[:len(body) - len(body) % 2]
            if len(body) < 0.6 * expect_s * rate * 2:
                return False
            with wave.open(str(snap), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(body)
            heard = vad.voice_band_s(snap, v["silence_nudge_db"])
            log.info("silence check after %.0f s: %.2f s in the voice band above %.0f dB",
                     expect_s, heard, v["silence_nudge_db"])
            return heard < v["silence_voiced_s"]
        except Exception as e:
            log.warning("silence check failed: %s", e)
            return False
        finally:
            snap.unlink(missing_ok=True)

    def _await_press(self, heard, first=False, voices_now=False):
        """The open line between notes: nothing records until the paddle is pressed.
        heard: a reply/echo just played -> after_reply ("You heard back, a message from the
        void. Will you send another note?"). No press for note_wait_s -> silence_note once
        ("Silence... I see. I wonder if another note will help."). Each plays only if Kesh
        recorded it, and a press during either starts the note at once. No press for
        idle_park_s -> parked (until hang-up).
        first: the wait after the intro, before any note: the quiet line there is
        press_to_begin ("...press the paddle when you're ready"), not silence_note."""
        v = self.cfg["void"]
        self._note("WAIT_NOTE")
        self.light.set("offhook")
        t0 = self.clock()
        if heard and self._prompt("after_reply", tap_after=t0):
            return
        # no press for voices_after_s: strangers' voices drift in over the soundscape (a
        # party line), again every voices_after_s after each, until a press. The line is
        # never left silent. (voices_after_s = 0: the old quiet wait with silence_note)
        gap = v.get("voices_after_s", 7.0)
        next_voice = None
        if gap > 0:
            next_voice = self.clock() + (1.0 if voices_now else gap)
        quiet = v["note_wait_s"]
        silence_at = t0 + quiet if quiet > 0 and next_voice is None else None
        park_at = t0 + v["idle_park_s"]
        while True:
            until = min(t for t in (next_voice, silence_at, park_at) if t is not None)
            how, _ = self._wait(seconds=max(0.0, until - self.clock()), accept_tap=True,
                                tap_after=t0)
            if how == "tap":
                self._note("PRESSED")
                return
            if self.clock() >= park_at:
                self._park()     # returns only by raising HungUp / Quit
            if next_voice is not None and self.clock() >= next_voice:
                if self._voice_in(t0):
                    self._note("PRESSED")
                    return
                next_voice = self.clock() + gap
                continue
            if silence_at is not None and self.clock() >= silence_at:
                silence_at = None
                if self._prompt("press_to_begin" if first else "silence_note", tap_after=t0):
                    return
                self._note("WAIT_NOTE", "after the silence line")
            elif self.clock() >= park_at:
                self._park()     # returns only by raising HungUp / Quit

    def _voice_in(self, tap_after):
        """One stranger's note (a party line) drifting in while the line waits for a press.
        A press during the render or the voice cuts it off: True (start the note)."""
        v = self.cfg["void"]
        exclude = self._sent_ids + self._heard_ids
        pick = self.store.choose(self.rng, exclude_ids=exclude,
                                 fresh_exclude_s=v.get("fresh_exclude_s", 900),
                                 recent_exclude=v.get("recent_exclude", 3))
        if pick is None and self._heard_ids:   # heard them all: let them come round again
            self._heard_ids.clear()
            pick = self.store.choose(self.rng, exclude_ids=self._sent_ids,
                                     fresh_exclude_s=v.get("fresh_exclude_s", 900),
                                     recent_exclude=v.get("recent_exclude", 3))
        if pick is None:
            return False
        result = {}
        out = self.store.tmp / f"render-voices-{pick['id']}-{int(self.clock() * 1000)}.wav"
        others = self._party_others(pick, exclude)

        def work():
            try:
                process.render_reply(pick["path"], out, self.cfg, self.assets, self.rng,
                                     others=others)
                result["render"] = out
            except Exception as e:
                log.error("voices render failed: %s", e)
            finally:
                if result.get("abandoned"):
                    out.unlink(missing_ok=True)
        th = threading.Thread(target=work, daemon=True)
        th.start()
        try:
            give_up = self.clock() + v.get("worker_max_wait_s", 30)
            while th.is_alive() and self.clock() < give_up:   # the soundscape carries on
                how, _ = self._wait(seconds=0.1, accept_tap=True, tap_after=tap_after)
                if how == "tap":
                    return True
            if not result.get("render"):
                return False
            self._heard_ids.append(pick["id"])
            self._note("VOICES", pick["id"])
            self.light.set("playback")
            proc = self.audio.play(out, duck=True)
            limit = wav_duration(out) * getattr(self.audio, "speed", 1.0) + PLAY_GRACE_S
            how, _ = self._wait(proc, seconds=limit, accept_tap=True, tap_after=tap_after)
            if how != "done":
                proc.kill()
            self.store.mark_played(pick["id"])
            return how == "tap"
        finally:
            self.light.set("offhook")
            self._abandon(result)

    def _prompt(self, name, tap_after=None):
        """Play a recorded line while listening for the paddle. True if pressed during it."""
        path = self._asset(f"{name}.wav")
        if not path.exists():
            return False
        self._note("NUDGE", name)
        try:
            proc = self.audio.play(path, duck=True)
        except Exception as e:
            log.warning("playback could not start for %s: %s", path.name, e)
            return False
        limit = wav_duration(path) * getattr(self.audio, "speed", 1.0) + PLAY_GRACE_S
        how, _ = self._wait(proc, seconds=limit, accept_tap=True, tap_after=tap_after)
        if how != "done":
            proc.kill()
        if how == "tap":
            self._note("PRESSED", "during " + name)
            return True
        return False

    def _nudge(self, name):
        """A spoken nudge, if Kesh has recorded it (docs/voice-lines.md). No file: nothing."""
        if not name:
            return False
        path = self._asset(f"{name}.wav")
        if not path.exists():
            return False
        self._note("NUDGE", name)
        return self._play(path, duck=True)

    def _prepare(self, take, info, sent_ids, result):
        """Runs detached (the visitor never waits on it): process the take and store it if
        it holds a voice, was sent, and is long enough. A sent message is stored even if
        the caller hangs up now. Nothing is rendered back: the booth never echoes."""
        cfg = self.cfg
        result["tapped"] = info["tapped"]
        tmp = self.store.tmp
        prep = None
        try:
            try:
                prep = process.prepare_take(take, cfg, tmp, info["ignore_head"],
                                            info["end_limit"])
                processed, valid = prep["processed"], prep["valid"]
            except process.SoxError as e:
                log.error("processing failed, take dropped: %s", e)
                processed, valid = Path(take), False
            # takes under min_length_s (tone to send) are deleted, not stored
            length = info.get("length_s")
            if length is None:
                length = max(0.0, wav_duration(take) - info["ignore_head"])
            result["length_s"] = length
            long_enough = length >= cfg["message"]["min_length_s"]
            if valid and info["tapped"] and not long_enough:
                log.info("take %s: %.1f s < %.0f s minimum: not stored", Path(take).stem,
                         length, cfg["message"]["min_length_s"])
            can = self.store.can_store()
            store_it = valid and info["tapped"] and long_enough and can
            why = ("" if store_it else "no voice" if not valid
                   else "not sent" if not info["tapped"]
                   else f"under {cfg['message']['min_length_s']:.0f} s" if not long_enough
                   else "storage full")
            result["valid"] = valid
            if store_it:
                try:
                    mid = self.store.add(processed, raw=take)
                    if mid not in sent_ids:
                        sent_ids.append(mid)
                except OSError as e:
                    log.error("could not store %s: %s", Path(take).stem, e)
                    store_it, why = False, "storage error"
            an = prep["analysis"] if prep else {}
            self.last_take = {"length_s": round(length, 1), "kind": an.get("kind"),
                              "voiced_s": an.get("voiced_s"),
                              "speech_s": an.get("speech_s"), "how": info.get("how"),
                              "stored": store_it, "why": why, "at": time.strftime("%H:%M:%S")}
            result["stored"] = store_it
            log.info("take %s: %s", Path(take).stem, "stored" if store_it else f"dropped ({why})")
        except Exception as e:
            log.exception("prepare failed")
            result["error"] = str(e)
        finally:
            # never leave an unsent / invalid take behind
            for p in (Path(take), tmp / f"{Path(take).stem}.proc.wav"):
                if p.exists() and p.parent == tmp:
                    p.unlink(missing_ok=True)

    def _party_others(self, pick, exclude):
        """Notes the stranger's note can share the line with (phrases of them join in):
        never the caller's own, never the lead, no fresher than any reply may be."""
        p = self.cfg.get("party", {})
        if not p.get("on", True):
            return []
        v, picks, ex = self.cfg["void"], [], list(exclude) + [pick["id"]]
        for _ in range(int(p.get("others", 2))):
            o = self.store.choose(self.rng, exclude_ids=ex,
                                  fresh_exclude_s=v.get("fresh_exclude_s", 900),
                                  recent_exclude=v.get("recent_exclude", 3))
            if not o:
                break
            picks.append(o["path"])
            ex.append(o["id"])
        return picks

    def _reply_render(self, pick, result, others=()):
        """Render the stranger's note in a thread while the void plays; returns the file,
        or None (render failed, or the call ended meanwhile)."""
        out = self.store.tmp / f"render-reply-{pick['id']}-{int(self.clock() * 1000)}.wav"

        def work():
            try:
                process.render_reply(pick["path"], out, self.cfg, self.assets, self.rng,
                                     others=others)
                result["render"] = out
            except Exception as e:
                log.error("reply render failed: %s", e)
                result["error"] = str(e)
            finally:
                if result.get("abandoned"):
                    out.unlink(missing_ok=True)
        th = threading.Thread(target=work, daemon=True)
        th.start()
        if not self._void_wait(th):
            self._abandon(result)
            return None
        return result.get("render")

    def _asset(self, name):
        """mix/<name> (soundscape: levelled and dressed) if built, else the plain asset."""
        m = self.assets / "mix" / name
        return m if m.exists() else self.assets / name

    def _play_if_present(self, state, name):
        path = self._asset(name)
        if path.exists():
            self._note(state)
            self._play(path, duck=True)

    def _intro(self):
        """The intro (Kesh's recording; robot greeting.wav as fallback), once per call."""
        path = self._asset("intro.wav")
        if not path.exists():
            path = self.assets / "greeting.wav"
        self._note("GREETING")
        dur = wav_duration(path) * getattr(self.audio, "speed", 1.0) if path.exists() else 0
        self._intro_end = self.clock() + dur  # expected; corrected when it really ends
        self._held_t = None
        # a long press during the intro does not cut it: the intro plays to the end, then
        # the paddle is checked (hold_through_intro; off = the old behaviour)
        hold_ok = (self.cfg["void"].get("hold_through_intro", True)
                   and not self._reset_mode()
                   and self._asset("hold_hint.wav").exists())
        try:
            self._play(path, duck=True, hold_ok=hold_ok)
        except HungUp as h:
            if not self._held_talking(h):
                raise
            self._hold_hint()
            return
        self._intro_end = self.clock()
        held, self._held_t = self._held_t, None
        if held is not None and (self._released_t is None or self._released_t < held):
            # still held as the intro ends: "release the paddle". Never let go within
            # hold_release_timeout_s -> it was a real hang-up after all
            if self._hint_used:
                raise HungUp(held)
            self._hold_hint()

    def _held_talking(self, h):
        """A hang-up fired: is it really someone holding the paddle down while talking?
        Both must hold: (1) the press started in the window around the end of the intro,
        (2) the mic, listened to now (paddle still held), hears fluctuating speech."""
        v = self.cfg["void"]
        if (self._reset_mode() or self._hint_used or self._intro_end is None
                or h.t is None):
            return False
        press_t = h.t - self.cfg["hook"]["hangup_ms"] / 1000
        if not (self._intro_end - v["hold_window_before_s"] <= press_t
                <= self._intro_end + v["hold_window_after_s"]):
            return False
        self._released_t = None
        if not v.get("hold_needs_talking", False):   # held in the window: just ask
            log.info("paddle held %.1fs after the intro end -> hint", press_t - self._intro_end)
            return True
        path = self.store.tmp / "listen.wav"
        rec = self.audio.record(path, v["hold_listen_s"] + 2)
        try:
            self._wait(seconds=v["hold_listen_s"])
        finally:
            rec.stop()
        try:
            talking = vad.is_talking(path)
        except Exception as e:  # unreadable capture: treat as a real hang-up
            log.warning("hold check failed: %s", e)
            talking = False
        finally:
            path.unlink(missing_ok=True)
        log.info("paddle held %.1fs after the intro end: %s", press_t - self._intro_end,
                 "TALKING -> hint" if talking else "quiet -> real hang-up")
        return talking

    def _reset_mode(self):
        """reset_ms set: a hang-up is 5 s down, and the hint is the note's own (HOLD)."""
        h = self.cfg["hook"]
        return h.get("reset_ms", 0) > h["hangup_ms"]

    def _hold_hint(self):
        """'Release the paddle to start speaking', then wait for the release."""
        v = self.cfg["void"]
        self._hint_used = True
        self._play_if_present("HOLD_HINT", "hold_hint.wav")
        deadline = self.clock() + v["hold_release_timeout_s"]
        while self._released_t is None:
            if self.clock() >= deadline:  # never let go: it was a hang-up after all
                raise HungUp(None)
            self._wait(seconds=0.05)
        self._note("RELEASED")

    def _lead_in(self):
        """Buffer between lifting the handset and the greeting (it has to reach the ear)."""
        secs = self.cfg["void"]["pickup_lead_s"]
        if secs <= 0:
            return
        self._note("LEAD_IN")
        seg = self.store.tmp / "lead.wav"
        try:
            process.render_lead_in(seg, secs, self.cfg, self.assets, self.rng)
            self._play(seg)
        except process.SoxError as e:  # never block a call on the filler
            log.warning("lead-in failed, plain pause instead: %s", e)
            self._wait(seconds=secs)
        finally:
            seg.unlink(missing_ok=True)

    def _void_wait(self, worker):
        v = self.cfg["void"]
        self.light.set("wait")
        self._note("VOID_WAIT")
        secs = self.rng.uniform(v["wait_min_s"], v["wait_max_s"])
        give_up = self.clock() + v["worker_max_wait_s"]
        seg = self.store.tmp / "wait.wav"
        try:
            self._bed(process.render_wait, seg, secs)
            # processing slower than the wait: keep the void going, but not forever
            while worker.is_alive():
                if self.clock() >= give_up:
                    log.error("processing still running after %.0f s: moving on",
                              v["worker_max_wait_s"])
                    return False
                self._bed(process.render_wait, seg, 2.0)
        finally:
            seg.unlink(missing_ok=True)
        return True

    def _bed(self, render, seg, secs):
        """Render and play one stretch of void. If the render or the playback fails
        (sox error, disk full, card unplugged) the time still passes, in plain waiting:
        nothing that loops on this may spin, and the call must not die on a filler."""
        t0 = self.clock()
        try:
            render(seg, secs, self.cfg, self.assets, self.rng)
            if self._play(seg):
                return
        except (process.SoxError, OSError) as e:
            log.warning("void bed failed, plain pause instead: %s", e)
        left = secs * getattr(self.audio, "speed", 1.0) - (self.clock() - t0)
        if left > 0:
            self._wait(seconds=left)

    def _park(self):
        """Handset left off: quiet bed until hang-up (HungUp propagates)."""
        self._note("PARKED")
        self.light.set("idle")
        every = self.cfg["void"]["park_nudge_every_s"]
        next_nudge = self.clock()
        seg = self.store.tmp / "park.wav"
        try:
            while True:
                # "hang up, and lift again": on parking, then every park_nudge_every_s
                if next_nudge is not None and self.clock() >= next_nudge:
                    if self._nudge("nudge_parked"):
                        self._note("PARKED", "after the nudge")
                    next_nudge = self.clock() + every if every > 0 else None
                self._bed(process.render_park, seg, 20.0)
        finally:
            seg.unlink(missing_ok=True)

    def _hang_up_sound(self):
        """The line folding shut (after the hang-up; events stay queued for the next call)."""
        path = self.assets / "mix" / "hang_up.wav"
        if not path.exists():
            return
        try:
            proc = self.audio.play(path)
            end = self.clock() + wav_duration(path) + 1.0
            while proc.poll() is None and self.clock() < end:
                try:
                    ev = self.events.get(timeout=0.02)
                except queue.Empty:
                    continue
                # lifted again already: stop folding the line shut and answer at once
                if ev.kind in (PICKUP, RESUME, "quit"):
                    self._pending = ev
                    break
            proc.kill()
        except Exception as e:
            log.warning("hang-up sound: %s", e)


class _Tail:
    """Reads a WAV file that arecord is still writing: each read() returns the new PCM
    bytes (whole 16-bit samples) since the last one."""

    def __init__(self, path):
        self.path, self.pos = Path(path), None

    def read(self):
        try:
            with open(self.path, "rb") as f:
                if self.pos is None:
                    head = f.read(4096)
                    i = head.find(b"data")
                    if i < 0:
                        return b""
                    self.pos = i + 8
                f.seek(self.pos)
                data = f.read()
        except OSError:
            return b""
        data = data[:len(data) - len(data) % 2]
        self.pos += len(data)
        return data
