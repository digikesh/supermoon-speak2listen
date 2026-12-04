"""sox-based processing: take preparation, reply/echo/wait renders, generated assets.

One processing pass per take (docs/design.md section 6):
  clean (light noisered from a ROOM-TONE profile + 200 Hz-4 kHz band) -> analyse
  -> edge-trim (padded, never inside) -> gentle compand -> 24 kHz
  -> phrase leveler (every phrase to -20 dBFS, boost capped +30 dB; s2l/level.py)
  -> fast limiter for plosives, -1 dBFS peak -> edge fades.
The noise profile is never taken from the take itself, and there is only one
light denoise pass: those two things are where the AHG build lost real voices.
"""
import logging
import math
import random
import shutil
import subprocess
from pathlib import Path

import numpy as np

from . import level as leveler
from . import synth
from . import speech, vad
from .audio import wav_duration

log = logging.getLogger("s2l.process")

COMPAND = ["compand", "0.02,0.3", "6:-70,-70,-40,-40,-20,-28,0,-18", "0", "-90", "0.05"]
MAX_GAIN_DB = 18.0
PHONE_BAND = ["sinc", "250-3800"]
# Approved by Kesh 20261130 (greeting A). Pauses are SSML breaks for espeak-ng; a real
# voice recording of the same text can replace it as assets/greeting_source.wav.
GREETING_LINES = [
    ("Hello?", 700),
    ("You've reached the void.", 700),
    ("Think of someone you've been meaning to reach out to.", 600),
    ("After the tone, say what you would tell them.", 500),
    ("When you're done, press the yellow button in front of you, once, to send it.", 600),
    ("Your message will be kept here, and may be passed on to a stranger who calls after you.", 600),
    ("Then wait. Someone might reply... or you may only hear your own echo.", 800),
    ("The void is ready to receive your message.", 0),
]
GREETING_TEXT = " ".join(t for t, _ in GREETING_LINES)


def greeting_ssml():
    from xml.sax.saxutils import escape
    parts = [escape(t) + (f' <break time="{ms}ms"/>' if ms else "") for t, ms in GREETING_LINES]
    return "<speak>" + " ".join(parts) + "</speak>"


class SoxError(RuntimeError):
    pass


def sox(*args):
    cmd = ["sox", "-V1", *[str(a) for a in args]]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SoxError(f"{' '.join(cmd)}\n{r.stderr.strip()}")


def noise_profile_path(cfg):
    return Path(cfg["paths"]["data_dir"]) / "assets" / "room.prof"


def clean_take(raw, out, cfg):
    """Light denoise (room-tone profile, if calibrated) + phone band. Returns True if denoised."""
    m = cfg["message"]
    band = ["highpass", "-2", m["highpass_hz"], "lowpass", "-2", m["lowpass_hz"]]
    prof = noise_profile_path(cfg)
    amt = float(m["noise_reduction"])
    if amt > 0 and prof.exists():
        try:
            sox(raw, out, "noisered", prof, f"{min(amt, 0.3):.2f}", *band)
            return True
        except SoxError as e:  # e.g. profile from another sample rate: never lose the take
            log.warning("noisered failed, band filter only: %s", e)
    sox(raw, out, *band)
    return False


def prepare_take(raw, cfg, tmp_dir, ignore_head_s=0.0, end_limit_s=None):
    """Analyse and process a raw take. Returns dict with valid/processed/analysis."""
    m, a = cfg["message"], cfg["audio"]
    tmp_dir = Path(tmp_dir)
    stem = Path(raw).stem
    clean = tmp_dir / f"{stem}.clean.wav"
    denoised = clean_take(raw, clean, cfg)
    # analyse the cleaned take: rumble below the voice band no longer counts as speech
    # denoised: the floor is ~-80 dBFS, so the threshold may drop to vad_min_db (whispers)
    thr_min = m["vad_min_db"] if denoised else vad.THR_MIN
    an = vad.analyze(clean, start_s=ignore_head_s, end_s=end_limit_s, thr_min=thr_min)
    # edges: keep whatever EITHER analysis hears. Filtering lowers soft voices a little,
    # and the trim must never eat a quiet tail (the AHG flaw). Validity stays on `clean`.
    an_raw = vad.analyze(raw, start_s=ignore_head_s, end_s=end_limit_s)
    if an_raw["first"] is not None:
        an["first"] = an_raw["first"] if an["first"] is None else min(an["first"], an_raw["first"])
        an["last"] = an_raw["last"] if an["last"] is None else max(an["last"], an_raw["last"])
    valid = an["voiced_s"] >= m["min_voiced_s"]
    # level alone can't tell a voice from wind, a fan, music or handset noise. With the
    # speech model (s2l/speech.py) the speech model decides instead: a valid take must
    # hold min_speech_s of speech, and the trim goes to the first and last WORDS, so a
    # long silence (or wind) before the first word or after the last one is cut. Pauses
    # between phrases stay. Without the model: the level analysis, as before.
    an["speech_s"] = None
    # the speech model reads the WHOLE take, the tone included: people start talking over
    # the tone, and those first words must stay (the level check above still skips the
    # tone, it would read the tone as a voice; Silero does not)
    head = 0.0 if m.get("speech_from_start", True) else ignore_head_s
    if m["speech_check"]:
        try:
            probs = speech.probabilities(raw, head, end_limit_s)
        except Exception as e:
            log.warning("speech check failed, level check only: %s", e)
            probs = None
        if probs is not None:
            an["pauses"] = [(head + a, head + b) for a, b in
                            speech.pauses(probs, m["speech_threshold"], m["max_pause_s"])]
            an["speech_s"], first, last = speech.edges(probs, m["speech_threshold"])
            valid = an["speech_s"] >= m["min_speech_s"] and first is not None
            if first is not None:
                an["first"], an["last"] = head + first, head + last
    dur = an["duration"]
    end_cap = dur if end_limit_s is None else min(dur, end_limit_s)
    if an["first"] is None:
        start, end = ignore_head_s, end_cap
    else:
        floor = head if an["speech_s"] is not None else ignore_head_s
        start = max(floor, an["first"] - m["pad_before_s"])
        # words heard while the tone still played: the tone masks the very first ones from
        # the speech model, so the note keeps the whole tone stretch (from the start)
        if an["speech_s"] is not None and an["first"] < ignore_head_s:
            start = floor
        end = min(end_cap, an["last"] + m["pad_after_s"])
    if end - start < 0.2:  # nothing usable: keep the whole window rather than nothing
        start, end = ignore_head_s, max(end_cap, ignore_head_s + 0.2)

    mid = tmp_dir / f"{stem}.mid.wav"
    out = tmp_dir / f"{stem}.proc.wav"
    sox(clean, "-b", "16", mid, "trim", f"{start:.3f}", f"={end:.3f}",
        *COMPAND, "rate", a["store_rate"])
    clean.unlink(missing_ok=True)
    # very long pauses between words (over max_pause_s): only the edges of the pause stay,
    # the middle is cut out with a short fade on the voice. The soundscape is never touched:
    # this is the note alone, the bed goes under it at playback
    cut_s = 0.0
    if an.get("pauses") and m["max_pause_s"] > 0:
        cut_s = shorten_pauses(mid, [(a - start, b - start) for a, b in an["pauses"]],
                               m["pause_keep_s"])
    an["pause_cut_s"] = cut_s
    d = wav_duration(mid)
    fade_out = min(0.15, d / 4)
    fades = ["fade", "t", "0.03", f"{d:.3f}", f"{fade_out:.3f}"]
    if m["level"]:
        # every phrase to the same loudness, 6 dB under target (headroom), then a fast
        # limiter at -7 dBFS for plosives, then +6 dB back up, capped at the peak ceiling
        lev = tmp_dir / f"{stem}.lev.wav"
        lim = tmp_dir / f"{stem}.lim.wav"
        gains = leveler.level(mid, lev, m["target_rms_db"] - 6.0, m["level_max_gain_db"],
                              window_s=m["level_window_s"], gap_floor_db=-55.0 - 6.0,
                              thr_min=thr_min)
        sox(lev, lim, "compand", "0.001,0.08", "-7,-7,0,-7", "0", "-90", "0")
        gain = min(6.0, m["peak_ceiling_db"] - vad.analyze(lim)["peak_db"])
        sox(lim, out, "gain", f"{gain:.2f}", *fades)
        for f in (lev, lim):
            f.unlink(missing_ok=True)
        gain_desc = f"level {min(gains) + gain:+.0f}..{max(gains) + gain:+.0f} dB"
    else:
        an2 = vad.analyze(mid)
        lvl = an2["voiced_rms_db"]
        if lvl <= -100:
            # nothing clearly voiced: use the loud end of the take instead of skipping
            # the loudness step (otherwise a quiet take plays back near-silent)
            lvl = vad.loud_level_db(mid)
        gain = m["target_rms_db"] - lvl if lvl > -100 else 0.0
        gain = min(gain, m["peak_ceiling_db"] - an2["peak_db"], MAX_GAIN_DB)
        sox(mid, out, "gain", f"{gain:.2f}", *fades)
        gain_desc = f"gain {gain:+.1f} dB"
    mid.unlink(missing_ok=True)
    an["kind"] = kind_of(an.get("speech_s"), an["voiced_s"], cfg) if valid else "nothing"
    log.info("take %s: %s, voiced %.1fs, speech %s, pauses cut %.1fs, floor %.0f dB, "
             "thr %.0f dB, %s, %s, %s",
             stem, an["kind"], an["voiced_s"],
             "-" if an["speech_s"] is None else f"{an['speech_s']:.1f}s", cut_s,
             an["floor_db"], an.get("threshold_db", 0), gain_desc,
             "denoised" if denoised else "band only",
             "VALID" if valid else "invalid")
    return {"valid": valid, "processed": out, "analysis": an}


def shorten_pauses(path, pauses, keep_s=0.75, fade_s=0.25):
    """Cut the middle out of each pause (start, end), seconds in `path`: keep_s after the
    last word and keep_s before the next, joined with a fade out / fade in on the voice
    recording. Rewrites path; returns the seconds removed."""
    import wave
    with wave.open(str(path), "rb") as w:
        rate, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float64)
    if ch != 1 or sw != 2:
        return 0.0
    n, f = len(x), int(fade_s * rate)
    keep, pos, removed = [], 0, 0
    for a, b in sorted(pauses):
        a, b = int((a + keep_s) * rate), int((b - keep_s) * rate)
        if b - a < rate * 0.5 or a <= pos or b >= n:
            continue
        seg = x[pos:a].copy()
        k = min(f, len(seg))
        seg[len(seg) - k:] *= np.linspace(1, 0, k)
        keep.append(seg)
        removed += b - a
        pos = b
    if not keep:
        return 0.0
    last = x[pos:].copy()
    for seg in keep[1:] + [last]:
        k = min(f, len(seg))
        seg[:k] *= np.linspace(0, 1, k)
    y = np.concatenate(keep + [last])
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(np.clip(y, -32768, 32767).astype("<i2").tobytes())
    return removed / rate


def kind_of(speech_s, voiced_s, cfg):
    """What a kept take is, by how much was said: a "comment" (a few words: "I love
    you"), a "note", or a "conversation" (a minute or more). All three are kept."""
    m = cfg["message"]
    s = voiced_s if speech_s is None else speech_s
    return ("comment" if s <= m["comment_max_s"] else
            "conversation" if s >= m["long_min_s"] else "note")


def make_noise_profile(room_wav, cfg):
    """Build the room-tone noise profile used by clean_take (from silence, never speech)."""
    prof = noise_profile_path(cfg)
    prof.parent.mkdir(parents=True, exist_ok=True)
    tmp = prof.with_suffix(".tmp")
    sox(room_wav, "-n", "trim", "0.3", "noiseprof", tmp)
    tmp.replace(prof)
    return prof


def bed_segment(assets, seconds, level_db, out, rng, fade=0.4, fade_in=None):
    bed = Path(assets) / "bed.wav"
    bed_len = wav_duration(bed)
    seconds = max(0.2, seconds)
    fin = fade if fade_in is None else max(0.0, min(fade_in, seconds - fade))
    if bed_len <= seconds + 0.1:
        sox(bed, out, "repeat", str(int(seconds // max(bed_len, 1)) + 1),
            "trim", "0", f"{seconds:.3f}", "gain", f"{level_db:.1f}",
            "fade", "t", f"{fin:.2f}", f"{seconds:.3f}", f"{fade:.2f}")
    else:
        off = rng.uniform(0, bed_len - seconds - 0.05)
        sox(bed, out, "trim", f"{off:.3f}", f"{seconds:.3f}", "gain", f"{level_db:.1f}",
            "fade", "t", f"{fin:.2f}", f"{seconds:.3f}", f"{fade:.2f}")


def _mix_with_bed(voice, out, cfg, assets, rng):
    bed = Path(out).with_suffix(".bed.wav")
    bed_segment(assets, wav_duration(voice), cfg["void"]["bed_level_db"], bed, rng)
    sox("-G", "-m", "-v", "1", voice, "-v", "1", bed, out)
    bed.unlink(missing_ok=True)


def _mix(assets, name):
    """<assets>/mix/<name>.wav from the soundscape (s2l/soundscape.py), if built."""
    p = Path(assets) / "mix" / f"{name}.wav"
    return p if p.exists() else None


def _excerpt(src, dst, rng, cfg, min_s=2.0, max_s=8.0, look_s=24.0):
    """One phrase from another note: a run of words 2-8 s long, cut at the quiet between
    phrases (Silero), with short fades. Without the speech model: a 4-6 s window."""
    from . import speech
    d = wav_duration(src)
    if d < 0.6:
        return None
    if d <= max_s:   # a short comment joins whole
        sox(src, dst, "fade", "t", "0.03", f"{d:.3f}", f"{min(0.12, d / 3):.3f}")
        return dst
    start = rng.uniform(0, max(0.0, d - look_s))
    end = min(d, start + look_s)
    cut = None
    try:
        probs = speech.probabilities(src, start, end)
    except Exception as e:
        log.warning("party line: speech check failed on %s: %s", Path(src).stem, e)
        probs = None
    if probs:
        thr = cfg["message"].get("speech_threshold", 0.5)
        runs, a, quiet = [], None, 0
        for i, pr in enumerate(probs + [0.0] * 9):
            if pr >= thr:
                a, quiet = (i if a is None else a), 0
            elif a is not None:
                quiet += 1
                if quiet >= 8:    # ~0.25 s between phrases
                    runs.append((a, i - quiet + 1))
                    a, quiet = None, 0
        runs = [(x * speech.CHUNK_S, y * speech.CHUNK_S) for x, y in runs]
        # join neighbouring runs into phrases of min_s..max_s
        cands = []
        for i in range(len(runs)):
            a0, b0 = runs[i]
            for j in range(i, len(runs)):
                b0 = runs[j][1]
                if b0 - a0 > max_s:
                    break
                if b0 - a0 >= min_s:
                    cands.append((a0, b0))
                    break
        if not cands:   # one long unbroken run: take max_s of it, fades hide the cut
            long_runs = [(a0, b0) for a0, b0 in runs if b0 - a0 > max_s]
            if long_runs:
                a0, b0 = rng.choice(long_runs)
                a0 = rng.uniform(a0, b0 - max_s)
                cands = [(a0, a0 + rng.uniform(max(min_s, max_s * 0.6), max_s))]
        if cands:
            a0, b0 = rng.choice(cands)
            cut = (start + max(0.0, a0 - 0.08), min(end, start + b0 + 0.15))
    if cut is None:
        if probs is not None:   # the model ran and heard no phrase here
            return None
        ln = min(d, rng.uniform(4.0, 6.0))
        a0 = rng.uniform(0, d - ln)
        cut = (a0, a0 + ln)
    ln = cut[1] - cut[0]
    sox(src, dst, "trim", f"{cut[0]:.3f}", f"{ln:.3f}",
        "fade", "t", "0.03", f"{ln:.3f}", f"{min(0.12, ln / 3):.3f}")
    return dst


def _party(lead, others, out, cfg, tmp, rng):
    """The stranger's note as a party line (after the AHG soundscape's line): the lead
    speaks, and phrases from other notes join in one of three shapes, weighted
    [party] shape_weights: together (staggered overlap), answer (comes in as the previous
    voice is finishing), relay (one after the other). Now and then someone outside the
    round butts in. The handset is mono, so the AHG's left/right becomes distance: the
    others are softer, darker and further back in the reverb. Returns the voices heard."""
    from . import soundscape as sc
    p = cfg["party"]
    x = sc._read(lead)
    rate = sc.RATE
    lead_d = len(x) / rate
    sizes = [float(w) for w in p["size_weights"]][:1 + len(others)]
    size = (rng.choices(range(1, len(sizes) + 1), weights=sizes)[0] if sum(sizes) > 0
            else len(sizes))
    shape = rng.choices(["together", "answer", "relay"],
                        weights=[float(w) for w in p["shape_weights"]])[0]
    joiners, rest = others[:size - 1], others[size - 1:]
    place = []
    prev_at, prev_d = 0.0, lead_d
    for o in joiners:
        if shape == "answer":
            at = prev_at + prev_d * rng.uniform(0.5, 0.85)
        elif shape == "relay":
            at = prev_at + prev_d + rng.uniform(0.15, 0.6)
        else:
            at = prev_at + rng.uniform(p["offset_min_s"], p["offset_max_s"])
        place.append((o, at, p["gain_db"] + 20 * math.log10(rng.uniform(0.8, 1.0))))
        prev_at, prev_d = at, wav_duration(o)
    if rest and rng.random() < p["interject"]:
        o = rng.choice(rest)
        place.append((o, rng.uniform(0.4, max(0.5, lead_d * 0.7)),
                      p["gain_db"] + 20 * math.log10(rng.uniform(0.6, 0.85))))
    if not place:
        return 1, "solo"
    layers = []
    for i, (o, at, g) in enumerate(place):
        f = tmp / f"_party{i}_{Path(out).stem}.wav"
        # further away: darker, more reverb, softer than the lead
        sc.voice(o, f, cfg, tmp, wet=True, glue=False,
                 pre=[*PHONE_BAND, "lowpass", str(p["far_lowpass_hz"])],
                 target_db=cfg["mix"]["message_db"] + g)
        layers.append((sc._read(f), int(at * rate)))
        f.unlink(missing_ok=True)
    n = max([len(x)] + [a + len(y) for y, a in layers])
    mix = np.zeros(n)
    mix[:len(x)] += x
    for y, a in layers:
        mix[a:a + len(y)] += y
    synth.write(out, mix)
    return 1 + len(place), shape


def _voice_render(msg, out, cfg, assets, cue, wet, pre, target_db=None, decay_db=None,
                  others=(), rng=None):
    """Soundscape path: cue, then the voice (ethereal layer, voice loudness) over the
    message bed. Legacy messages at any level come out at the same loudness.
    others: notes to cut phrases from, joining the voice as a party line (_party)."""
    from . import soundscape as sc
    out = Path(out)
    tmp = out.parent
    v = out.with_suffix(".v.wav")
    # visitor messages: their own level (under the prompts), no second compression
    sc.voice(msg, v, cfg, tmp, wet=wet, pre=pre, glue=False,
             target_db=cfg["mix"]["message_db"] if target_db is None else target_db)
    if others and cfg.get("party", {}).get("on", True):
        rng = rng or random.Random()
        cuts = []
        for i, o in enumerate(others):
            c = _excerpt(o, tmp / f"_cut{i}_{out.stem}.wav", rng, cfg)
            if c:
                cuts.append(c)
        if cuts:
            heard, shape = _party(v, cuts, v, cfg, tmp, rng)
            log.info("reply %s: party line, %d voices (%s)", Path(msg).stem, heard, shape)
        for c in cuts:
            Path(c).unlink(missing_ok=True)
    if decay_db:
        sc.decay(v, decay_db, hold=0.3)   # full level for the first 30 %, then away
    bed = _mix(assets, "reply_bed")
    body = v
    if bed:
        body = out.with_suffix(".b.wav")
        sc.under(v, bed, body, cfg, tmp, lead_s=0.4)
    sc.concat([_mix(assets, cue), body], out, gap_s=0.2)
    # a hard ceiling on the FINISHED render (voice, reverb, bed and cue together, heard
    # through the earpiece EQ): no 0.4 s of it is ever louder than message_max_db
    took = sc.cap_loudness(out, cfg["mix"]["message_max_db"], cfg, tmp)
    if took < -0.5:
        log.info("reply %s: loudness capped (up to %.1f dB down)", Path(msg).stem, took)
    for f in (v, out.with_suffix(".b.wav")):
        if f != out:
            f.unlink(missing_ok=True)
    return out


ECHO_FX = ["echos", "0.8", "0.7", "350", "0.45", "700", "0.3", "1050", "0.18"]
# soundscape echo: the repeats fall away faster
ECHO_FX_SCAPE = ["echos", "0.8", "0.7", "350", "0.35", "700", "0.17", "1050", "0.08"]


def render_reply(msg, out, cfg, assets, rng, others=()):
    if (Path(assets) / "mix" / ".key").exists():
        return _voice_render(msg, out, cfg, assets, "reply_arrives", False,
                             [*PHONE_BAND, "pad", "0.3", "0.6"], others=others, rng=rng)
    v = Path(out).with_suffix(".v.wav")
    sox(msg, v, *PHONE_BAND, "pad", "0.5", "1.0")
    _mix_with_bed(v, out, cfg, assets, rng)
    v.unlink(missing_ok=True)


def render_echo(msg, out, cfg, assets, rng):
    if (Path(assets) / "mix" / ".key").exists():
        # your own voice returns quieter than any voice, from further away, repeating, and
        # dies away steeply: [mix] echo_db, then down to echo_fade_db by its last moment
        mx = cfg["mix"]
        return _voice_render(msg, out, cfg, assets, "echo_cue", True,
                             [*PHONE_BAND, "pad", "0.3", "2.2", *ECHO_FX_SCAPE],
                             target_db=mx["echo_db"], decay_db=mx["echo_fade_db"])
    v = Path(out).with_suffix(".v.wav")
    v2 = Path(out).with_suffix(".v2.wav")
    sox(msg, v, *PHONE_BAND, "pad", "0.3", "2.2", *ECHO_FX)
    d = wav_duration(v)
    sox(v, v2, "fade", "t", "0.02", f"{d:.3f}", f"{d * 0.4:.3f}")
    _mix_with_bed(v2, out, cfg, assets, rng)
    v.unlink(missing_ok=True)
    v2.unlink(missing_ok=True)


def render_lead_in(out, seconds, cfg, assets, rng):
    """Pickup buffer: the void fades in from silence while the handset reaches the ear."""
    cue = _mix(assets, "lead_in")
    if cue:
        from . import soundscape as sc
        return sc.fit(cue, out, seconds, fade_in=0.01, fade_out=0.3)
    bed_segment(assets, seconds, cfg["void"]["bed_level_db"], out, rng, fade=0.3,
                fade_in=seconds * 0.8)


def render_wait(out, seconds, cfg, assets, rng):
    cue = _mix(assets, "void_wait")
    if cue:
        from . import soundscape as sc
        return sc.fit(cue, out, seconds, fade_in=0.3, fade_out=0.8)
    bed_segment(assets, seconds, cfg["void"]["wait_level_db"], out, rng, fade=0.8)


def render_park(out, seconds, cfg, assets, rng):
    cue = _mix(assets, "parked")
    if cue:
        from . import soundscape as sc
        return sc.fit(cue, out, seconds, fade_in=2.0, fade_out=2.0)
    bed_segment(assets, seconds, cfg["void"]["bed_level_db"] - 6, out, rng, fade=2.0)


# ---------- generated assets ----------

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
# Kesh's recorded voice prompts (20261201): prompts/<name>.m4a -> assets/<name>.wav
PROMPTS = ("intro", "outro", "hold_hint", "nudge_silence", "nudge_no_tap", "nudge_short", "nudge_unheard", "nudge_empty", "nudge_press", "nudge_parked", "after_reply", "silence_note", "press_to_begin")


def prepare_prompt(src, out, cfg, tmp_dir):
    """A recorded voice prompt -> booth asset: same edge-trim + phrase leveler as visitor
    messages (so everything plays at one loudness), but no room-tone noise reduction
    (prompts are recorded elsewhere, on a clean mic) and a wider band (100 Hz-6 kHz)."""
    import copy
    tmp_dir = Path(tmp_dir)
    c = copy.deepcopy(cfg)
    c["message"].update(noise_reduction=0, highpass_hz=100, lowpass_hz=6000,
                        pad_before_s=0.3, pad_after_s=0.8)
    wav = tmp_dir / f"_{Path(out).stem}_src.wav"
    if Path(src).suffix.lower() == ".wav":
        sox(src, "-c", "1", "-b", "16", "-r", "48000", wav)
    else:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise SoxError(f"ffmpeg is needed to read {Path(src).name}")
        r = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(src), "-ac", "1",
                            "-ar", "48000", "-sample_fmt", "s16", str(wav)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise SoxError(r.stderr.strip())
    p = prepare_take(wav, c, tmp_dir)
    Path(p["processed"]).replace(out)
    wav.unlink(missing_ok=True)
    return out


def build_prompts(assets, cfg, force=False, prompts_dir=PROMPTS_DIR):
    """Build assets/<name>.wav for each prompts/<name>.(m4a|wav) that exists."""
    assets = Path(assets)
    built = []
    for name in PROMPTS:
        srcs = [Path(prompts_dir) / f"{name}{ext}" for ext in (".wav", ".m4a")]
        src = next((x for x in srcs if x.exists()), None)
        out = assets / f"{name}.wav"
        if src is None or (out.exists() and not force
                           and out.stat().st_mtime >= src.stat().st_mtime):
            continue
        try:
            prepare_prompt(src, out, cfg, assets)
            built.append(name)
            log.info("prompt %s: built from %s (%.1f s)", name, src.name, wav_duration(out))
        except SoxError as e:
            log.error("prompt %s: %s", name, e)
    return built


def build_assets(assets, rate=24000, force=False, greeting_source=None):
    """Create tone_ready, tone_sent, bed and greeting WAVs if missing."""
    assets = Path(assets)
    assets.mkdir(parents=True, exist_ok=True)
    r = str(rate)

    def need(name):
        return force or not (assets / name).exists()

    # "speak now": one soft, non-telephone tone (not 425 Hz, which reads as busy/dial)
    if need("tone_ready.wav"):
        sox("-n", "-r", r, "-c", "1", "-b", "16", assets / "tone_ready.wav",
            "synth", "0.22", "sine", "880", "sine", "mix", "1320",
            "fade", "t", "0.01", "0.22", "0.08", "gain", "-n", "-14")
    # "sent": two short higher pips, clearly different from "speak now"
    if need("tone_sent.wav"):
        pip = assets / "_pip.wav"
        sox("-n", "-r", r, "-c", "1", "-b", "16", pip, "synth", "0.06", "sine", "1568",
            "fade", "t", "0.005", "0.06", "0.02", "pad", "0", "0.07", "gain", "-n", "-14")
        sox(pip, pip, assets / "tone_sent.wav")
        pip.unlink(missing_ok=True)
    # void bed: brown-noise swell (slow "waves") + faint line hiss, 180 s
    if need("bed.wav"):
        w = assets / "_waves.wav"
        h = assets / "_hiss.wav"
        sox("-n", "-r", r, "-c", "1", "-b", "16", w, "synth", "180", "brownnoise",
            "band", "350", "500", "tremolo", "0.09", "40", "gain", "-n", "-6")
        sox("-n", "-r", r, "-c", "1", "-b", "16", h, "synth", "180", "whitenoise",
            "highpass", "2500", "lowpass", "6000", "gain", "-n", "-30")
        sox("-m", "-v", "1", w, "-v", "1", h, assets / "bed.wav", "gain", "-n", "-3")
        w.unlink(missing_ok=True)
        h.unlink(missing_ok=True)
    if need("greeting.wav"):
        build_greeting(assets, rate, greeting_source)


def build_greeting(assets, rate=24000, source=None):
    assets = Path(assets)
    src = Path(source) if source else assets / "greeting_source.wav"
    tmp_src = assets / "_greet_src.wav"
    if not src.exists():
        espeak = shutil.which("espeak-ng") or shutil.which("espeak")
        if not espeak:
            log.warning("no greeting_source.wav and no espeak-ng: greeting skipped")
            return False
        subprocess.run([espeak, "-m", "-v", "en-gb", "-s", "150", "-p", "35", "-g", "4",
                        "-w", str(tmp_src), greeting_ssml()], check=True, capture_output=True)
        src = tmp_src
        log.info("greeting: synthesised placeholder (replace with assets/greeting_source.wav)")
    g = assets / "_greet.wav"
    # intelligible first: phone band + a small, damp room. (The 20261129 chain of pitch
    # shift, big reverb, echoes and tremolo made the words impossible to make out.)
    sox(src, "-r", str(rate), "-c", "1", "-b", "16", g, "pad", "0.15", "1.2",
        "sinc", "300-3400", "reverb", "18", "60", "40", "gain", "-n", "-4")
    hiss = assets / "_ghiss.wav"
    sox("-n", "-r", str(rate), "-c", "1", "-b", "16", hiss, "synth",
        f"{wav_duration(g):.3f}", "whitenoise", "highpass", "2500", "gain", "-n", "-40")
    sox("-m", "-v", "1", g, "-v", "1", hiss, assets / "greeting.wav", "gain", "-n", "-3")
    for p in (g, hiss, tmp_src):
        p.unlink(missing_ok=True)
    return True
