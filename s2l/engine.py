"""Call state machine (docs/design.md section 3).

IDLE -> pickup -> GREETING (once per call) -> [record starts] tone_ready -> RECORDING
  -> tap (or max length) -> tone_sent -> VOID_WAIT (processing runs meanwhile)
  -> REPLY (stranger) | ECHO (own take) -> back to tone_ready/RECORDING (no greeting)
Hang-up is honoured everywhere: audio stops, an unsent take is deleted.
"""
import logging
import queue
import threading
import time
from pathlib import Path

from . import process
from .audio import wav_duration
from .hook import HANGUP, PICKUP, RESUME, TAP

log = logging.getLogger("s2l.engine")


class HungUp(Exception):
    pass


class Quit(Exception):
    pass


class Engine:
    def __init__(self, cfg, audio, store, light, events: queue.Queue, rng,
                 clock=time.monotonic):
        self.cfg, self.audio, self.store, self.light = cfg, audio, store, light
        self.events, self.rng, self.clock = events, rng, clock
        self.assets = store.assets
        self.device_errors = 0
        self.history = []  # (state, info) for tests/logging

    # ---------- helpers ----------
    def _note(self, state, info=""):
        self.history.append((state, info))
        log.info("state %s %s", state, info)

    def _wait(self, proc=None, seconds=None, accept_tap=False, tap_after=None):
        """Wait for proc to finish / timeout / tap. Hang-up raises HungUp.
        Taps whose press started before `tap_after` are ignored."""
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
                if ev.kind == HANGUP:
                    if proc:
                        proc.kill()
                    raise HungUp()
                if ev.kind == TAP and accept_tap and (tap_after is None or ev.t >= tap_after):
                    return ("tap", ev.t)
            if proc is not None and proc.poll() is not None:
                return ("done", None)
            if deadline is not None and self.clock() >= deadline:
                return ("timeout", None)

    def _play(self, path):
        path = Path(path)
        if not path.exists():
            log.warning("missing audio %s", path.name)
            return
        proc = self.audio.play(path)
        self._wait(proc)
        rc = proc.poll()
        if rc not in (0, None):
            self.device_errors += 1
            log.warning("playback failed (rc=%s) for %s", rc, path.name)
        else:
            self.device_errors = 0

    def _drain(self):
        """Drop queued taps/pickups (keep hang-ups and quits)."""
        keep = []
        while True:
            try:
                ev = self.events.get_nowait()
            except queue.Empty:
                break
            if ev.kind in (HANGUP, "quit"):
                keep.append(ev)
        for ev in keep:
            self.events.put(ev)

    # ---------- main loop ----------
    def run(self, stop=None):
        self.light.set("idle")
        while stop is None or not stop.is_set():
            try:
                ev = self.events.get(timeout=0.2)
            except queue.Empty:
                continue
            if ev.kind == "quit":
                return
            if ev.kind in (PICKUP, RESUME):
                try:
                    self.call(greet=(ev.kind == PICKUP))
                except Quit:
                    return

    def call(self, greet=True):
        v = self.cfg["void"]
        sent_ids, heard_ids = [], []
        last_good = self.clock()
        untapped = 0
        take = None
        self._note("CALL", "pickup" if greet else "resume")
        self.light.set("offhook")
        try:
            if greet:
                self._note("GREETING")
                self._play(self.assets / "greeting.wav")
            while True:
                if self.clock() - last_good > v["idle_park_s"] or untapped >= 2:
                    self._park()
                take, info = self._record()
                self._play(self.assets / "tone_sent.wav")
                result = {}
                worker = threading.Thread(target=self._prepare, args=(take, info, sent_ids,
                                                                      heard_ids, result),
                                          daemon=True)
                worker.start()
                take = None  # owned by the worker now: a hang-up must not delete it
                self._void_wait(worker)
                if result.get("tapped") is False:
                    untapped += 1
                else:
                    untapped = 0
                if result.get("valid"):
                    last_good = self.clock()
                out = result.get("render")
                if out:
                    self.light.set("playback")
                    self._note(result["branch"], result.get("reply_id", ""))
                    try:
                        self._play(out)
                    finally:
                        Path(out).unlink(missing_ok=True)
                    if result.get("reply_id"):
                        self.store.mark_played(result["reply_id"])
                else:
                    self._note("NOTHING", result.get("error", ""))
                self.light.set("offhook")
        except HungUp:
            self._note("HANGUP")
            if take is not None:  # unsent take: never reaches the void
                Path(take).unlink(missing_ok=True)
        finally:
            self.light.set("idle")
            self._drain()

    def _record(self):
        """Start capture, play the 'speak now' tone, record until tap / max length."""
        m = self.cfg["message"]
        path = self.store.new_take_path()
        rec_t0 = self.clock()
        rec = self.audio.record(path, m["max_s"])
        tone = self.assets / "tone_ready.wav"
        try:
            # capture is already open while the tone plays, so the first syllable
            # isn't lost to arecord start-up; the tone itself is skipped in analysis
            self._wait(seconds=0.12)
            self._play(tone)
            tone_end = self.clock()
            self.light.set("recording")
            self._note("RECORDING")
            how, press_t = self._wait(rec, seconds=m["max_s"], accept_tap=True,
                                      tap_after=tone_end)
            if how == "tap":
                self._wait(seconds=self.cfg["audio"]["postroll_ms"] / 1000)
            rec.stop()
        except BaseException:
            rec.kill()
            Path(path).unlink(missing_ok=True)
            raise
        # map monotonic times onto file time (capture starts shortly after spawn)
        ignore_head = max(0.0, tone_end - rec_t0 - 0.1)
        end_limit = None
        if how == "tap" and press_t is not None:
            end_limit = max(ignore_head + 0.2, press_t - rec_t0)
        if getattr(self.audio, "simulated", False):
            ignore_head, end_limit = 0.0, None
        info = {"tapped": how == "tap", "ignore_head": ignore_head, "end_limit": end_limit,
                "how": how}
        self._note("SENT", how)
        return path, info

    def _prepare(self, take, info, sent_ids, heard_ids, result):
        """Runs detached: a sent message is stored even if the caller hangs up now."""
        v, cfg = self.cfg["void"], self.cfg
        result["tapped"] = info["tapped"]
        tmp = self.store.tmp
        try:
            try:
                prep = process.prepare_take(take, cfg, tmp, info["ignore_head"],
                                            info["end_limit"])
                processed, valid = prep["processed"], prep["valid"]
            except process.SoxError as e:
                log.error("processing failed, echoing raw take: %s", e)
                processed, valid = Path(take), False
            # takes that ran to max length without a tap are never stored (an abandoned
            # handset must not record the room)
            store_it = valid and info["tapped"] and self.store.can_store()
            result["valid"] = valid
            own = processed
            if store_it:
                mid = self.store.add(processed, raw=take)
                sent_ids.append(mid)
                own = self.store.messages / f"{mid}.wav"
            branch, pick = "ECHO", None
            if valid and info["tapped"] and self.rng.random() < v["reply_probability"]:
                pick = self.store.choose(self.rng, exclude_ids=sent_ids + heard_ids,
                                         fresh_exclude_s=v.get("fresh_exclude_s", 900),
                                         recent_exclude=v.get("recent_exclude", 3))
                if pick:
                    branch = "REPLY"
            out = tmp / f"render-{Path(take).stem}.wav"
            if branch == "REPLY":
                heard_ids.append(pick["id"])
                result["reply_id"] = pick["id"]
                process.render_reply(pick["path"], out, cfg, self.assets, self.rng)
            else:
                process.render_echo(own, out, cfg, self.assets, self.rng)
            result["branch"], result["render"] = branch, out
        except Exception as e:
            log.exception("prepare failed")
            result["error"] = str(e)
        finally:
            # never leave an unsent/invalid take behind
            for p in (Path(take), tmp / f"{Path(take).stem}.proc.wav"):
                if p.exists() and p.parent == tmp:
                    p.unlink(missing_ok=True)

    def _void_wait(self, worker):
        v = self.cfg["void"]
        self.light.set("wait")
        self._note("VOID_WAIT")
        secs = self.rng.uniform(v["wait_min_s"], v["wait_max_s"])
        seg = self.store.tmp / "wait.wav"
        try:
            process.render_wait(seg, secs, self.cfg, self.assets, self.rng)
            self._play(seg)
            while worker.is_alive():  # processing slower than the wait: keep the void going
                process.render_wait(seg, 2.0, self.cfg, self.assets, self.rng)
                self._play(seg)
        finally:
            seg.unlink(missing_ok=True)

    def _park(self):
        """Handset left off: quiet bed until hang-up (HungUp propagates)."""
        self._note("PARKED")
        self.light.set("idle")
        seg = self.store.tmp / "park.wav"
        while True:
            process.bed_segment(self.assets, 20.0, self.cfg["void"]["bed_level_db"] - 6,
                                seg, self.rng, fade=2.0)
            self._play(seg)
