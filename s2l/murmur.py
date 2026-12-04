"""The murmur of past callers (brief sections 6.3 to 6.5).

After a session ends, a background job cuts up to 4 short runs of words from its
recording into a pool (dry, phone band, levelled). Beds are rendered from the pool:
~90 s seamless loops of 3-5 far-away voices, dark, wet and overlapping, so you can tell
people are talking but not what they say. The mixer only plays a bed at a gain.

    python -m s2l.murmur ingest <wav|opus> <sid>   cut a session, then rebuild one bed
    python -m s2l.murmur build                     re-render every bed
    python -m s2l.murmur status
    (any of them after --config <config.toml>)

Files: <data_dir>/murmur/pool/<sid>_<n>.wav + pool.json, <data_dir>/murmur/beds/bed_*.wav.
Beds are rendered at [murmur] level_db as heard, so the mixer plays them at 0 dB.
"""
import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

log = logging.getLogger("s2l.murmur")

RATE = 24000
CHUNK_S = 0.032            # one speech-detection step (Silero's 512 samples at 16 kHz)
PHONE_BAND = ["sinc", "250-3800"]
FRAG_DB = -20.0            # every fragment levelled to this (active loudness)
DEFAULTS = {"enabled": True, "level_db": -40.0, "start_after_echo_s": 10.0,
            "fade_in_s": 30.0, "voices": 4, "lowpass_hz": 850, "reverb": 85,
            "fragment_min_s": 2.0, "fragment_max_s": 6.0, "fragments_per_session": 4,
            "min_session_speech_s": 20, "min_sessions": 3, "pool_max": 400,
            "recent_share": 0.5, "fresh_exclude_s": 900, "recent_exclude": 3,
            "bed_s": 90, "beds": 4, "check": "whisper", "check_model": "base",
            "check_tries": 4}
# seats, nearest first: (level dB, low-pass offset from lowpass_hz, reverb wet 0..1)
SEATS = [(0.0, 50, 0.60), (-4.0, -100, 0.75), (-8.0, -250, 0.90), (-4.0, -100, 0.75),
         (-8.0, -250, 0.90)]


def _cfg(cfg):
    m = dict(DEFAULTS)
    m.update((cfg or {}).get("murmur", {}))
    return m


# ---------- small audio helpers ----------

class SoxError(RuntimeError):
    pass


def sox(*args):
    cmd = ["sox", "-V1", *[str(a) for a in args]]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SoxError(f"{' '.join(cmd)}\n{r.stderr.strip()}")


def read(path):
    """16-bit mono WAV -> float64 -1..1."""
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2") / 32768.0


def write(path, x, rate=RATE):
    x = np.clip(np.asarray(x, dtype=np.float64), -1, 32767 / 32768)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((x * 32768).astype("<i2").tobytes())
    return path


def fx(x, *effects, tmp):
    """Run a numpy signal through sox effects (same rate in and out)."""
    a, b = Path(tmp) / "_fx_in.wav", Path(tmp) / "_fx_out.wav"
    write(a, x)
    sox(a, "-b", "16", b, *effects)
    return read(b)


def active_db(x):
    """Loudness of the active part: 50 ms frames within 20 dB of the loud end."""
    n = int(RATE * 0.05)
    if len(x) < n:
        return -120.0
    pw = np.mean(x[:len(x) // n * n].reshape(-1, n) ** 2, axis=1)
    if pw.max() <= 0:
        return -120.0
    top = np.percentile(pw, 98) if len(pw) >= 50 else pw.max()
    return float(10 * np.log10(pw[pw >= top / 100].mean() + 1e-20))


def decode(src, dst):
    """Any session recording (wav, opus, ...) -> 24 kHz mono 16-bit WAV."""
    src = Path(src)
    if src.suffix.lower() in (".wav", ".flac"):
        sox(src, "-c", "1", "-b", "16", "-r", RATE, dst)
        return dst
    ff = shutil.which("ffmpeg")
    if not ff:
        raise SoxError(f"ffmpeg is needed to read {src.name}")
    r = subprocess.run([ff, "-v", "error", "-y", "-i", str(src), "-ac", "1", "-ar",
                        str(RATE), "-sample_fmt", "s16", str(dst)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SoxError(r.stderr.strip())
    return dst


# ---------- finding phrases (moved from v0.2 process._excerpt) ----------

def speech_flags(wav, threshold=0.5):
    """Speaking or not, per 32 ms step. Silero if it is available; otherwise level:
    above a threshold set from the file's own quiet and loud ends."""
    try:
        from . import speech
        probs = speech.probabilities(wav)
    except Exception as e:
        log.warning("speech model failed, level check only: %s", e)
        probs = None
    if probs is not None:
        return [p >= threshold for p in probs]
    x = fx(read(wav), *PHONE_BAND, tmp=Path(wav).parent)
    n = int(RATE * CHUNK_S)
    pw = np.mean(x[:len(x) // n * n].reshape(-1, n) ** 2, axis=1)
    lv = 10 * np.log10(pw + 1e-12)
    if not len(lv):
        return []
    thr = max(-50.0, min(np.percentile(lv, 10) + 12, np.percentile(lv, 98) - 20))
    return list(lv > thr)


def runs(flags, quiet=8, min_run=3):
    """(start_s, end_s) of each phrase: speech runs split by >= ~0.25 s of quiet."""
    out, a, q, run = [], None, 0, 0
    for i, v in enumerate(list(flags) + [False] * (quiet + 1)):
        if v:
            a, q, run = (i if a is None else a), 0, run + 1
        elif a is not None:
            q += 1
            if q >= quiet:
                if run >= min_run:
                    out.append((a * CHUNK_S, (i - q + 1) * CHUNK_S))
                a, q, run = None, 0, 0
    return out


def phrases(rs, lo, hi, min_s, max_s, rng):
    """One phrase of min_s..max_s inside [lo, hi): neighbouring runs joined, or a piece
    of one long unbroken run (the fades hide the cut). None if nothing fits."""
    rs = [(a, b) for a, b in rs if a >= lo and b <= hi]
    cands = []
    for i in range(len(rs)):
        a0 = rs[i][0]
        for j in range(i, len(rs)):
            b0 = rs[j][1]
            if b0 - a0 > max_s:
                break
            if b0 - a0 >= min_s:
                cands.append((a0, b0))
                break
    if not cands:
        longs = [(a, b) for a, b in rs if b - a > max_s]
        if not longs:
            return None
        a, b = rng.choice(longs)
        a0 = rng.uniform(a, b - max_s)
        return a0, a0 + rng.uniform(max(min_s, max_s * 0.6), max_s)
    return rng.choice(cands)


# ---------- the pool ----------

def _dirs(data_dir):
    root = Path(data_dir) / "murmur"
    return root / "pool", root / "beds"


def _load(data_dir):
    p = _dirs(data_dir)[0] / "pool.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {"fragments": [], "sessions": {}}


def _save(data_dir, pool):
    d = _dirs(data_dir)[0]
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "pool.json.tmp"
    tmp.write_text(json.dumps(pool, indent=1))
    os.replace(tmp, d / "pool.json")


def _words(text):
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def _transcriber(m):
    """faster-whisper, imported lazily: it may not be installed on the Pi."""
    if m["check"] != "whisper":
        return None
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        log.info("faster-whisper not installed: intelligibility check skipped")
        return None
    model = WhisperModel(m["check_model"], device="cpu", compute_type="int8")

    def transcribe(path):
        segs, _ = model.transcribe(str(path), beam_size=1)
        return " ".join(s.text for s in segs)
    return transcribe


def ingest(session_wav, sid, cfg, data_dir, transcriber=None, now=None):
    """Cut fragments from a finished session into the pool. Returns how many."""
    m = _cfg(cfg)
    now = time.time() if now is None else now
    pool_dir = _dirs(data_dir)[0]
    pool_dir.mkdir(parents=True, exist_ok=True)
    pool = _load(data_dir)
    pool["last_ingest"] = {"sid": sid, "t": now, "added": 0}
    if not Path(session_wav).exists():
        pool["last_ingest"]["skipped"] = "no_recording"
        _save(data_dir, pool)
        return 0
    rng = random.Random(sid)   # the same session always cuts the same way
    added = []
    with tempfile.TemporaryDirectory(dir=pool_dir) as td:
        wav = decode(session_wav, Path(td) / "s.wav")
        flags = speech_flags(wav)
        speech_s = sum(flags) * CHUNK_S
        if speech_s < m["min_session_speech_s"]:
            log.info("murmur: session %s has %.0f s of speech, not cut", sid, speech_s)
            pool["last_ingest"]["skipped"] = "short"
            _save(data_dir, pool)
            return 0
        x = read(wav)
        d = len(x) / RATE
        rs = runs(flags)
        k = int(m["fragments_per_session"])
        # one fragment from each of k equal parts of the recording: never overlapping
        for i in range(k):
            cut = phrases(rs, d * i / k, d * (i + 1) / k, m["fragment_min_s"],
                          m["fragment_max_s"], rng)
            if not cut:
                continue
            a = max(d * i / k, cut[0] - 0.05)
            b = min(d * (i + 1) / k, cut[1] + 0.1)
            y = x[int(a * RATE):int(b * RATE)]
            y = fx(y, *PHONE_BAND, tmp=td)
            y = y * 10 ** ((FRAG_DB - active_db(y)) / 20)
            y = y / max(1.0, np.abs(y).max() / 10 ** (-1 / 20))   # peaks at -1 dBFS
            f1, f2 = int(0.03 * RATE), int(min(0.12, (b - a) / 3) * RATE)
            y[:f1] *= np.linspace(0, 1, f1)
            y[len(y) - f2:] *= np.linspace(1, 0, f2)
            name = f"{sid}_{i}.wav"
            write(pool_dir / name, y)
            added.append({"file": name, "sid": sid, "t": now, "start": round(a, 2),
                          "len": round(len(y) / RATE, 2), "text": None})
    tr = transcriber or _transcriber(m)
    for f in added:
        if tr:
            try:
                f["text"] = tr(pool_dir / f["file"])
            except Exception as e:
                log.warning("murmur: transcribe %s failed: %s", f["file"], e)
    pool["fragments"] = [f for f in pool["fragments"] if f["sid"] != sid] + added
    pool["sessions"][sid] = now
    # the cap: oldest fragments go first
    pool["fragments"].sort(key=lambda f: f["t"])
    over = len(pool["fragments"]) - int(m["pool_max"])
    for f in pool["fragments"][:max(0, over)]:
        (pool_dir / f["file"]).unlink(missing_ok=True)
    pool["fragments"] = pool["fragments"][max(0, over):]
    live = {f["sid"] for f in pool["fragments"]}
    pool["sessions"] = {s: t for s, t in pool["sessions"].items() if s in live}
    pool["last_ingest"]["added"] = len(added)
    _save(data_dir, pool)
    log.info("murmur: session %s -> %d fragments (pool %d)", sid, len(added),
             len(pool["fragments"]))
    return len(added)


def eligible(pool, m, now=None):
    """Fragments a bed may use: not from the newest recent_exclude sessions, and not
    younger than fresh_exclude_s (the v0.2 hold-back)."""
    now = time.time() if now is None else now
    newest = sorted(pool["sessions"], key=lambda s: pool["sessions"][s], reverse=True)
    held = set(newest[:int(m["recent_exclude"])])
    return [f for f in pool["fragments"]
            if f["sid"] not in held and now - f["t"] >= m["fresh_exclude_s"]]


# ---------- beds ----------

def pick(frags, m, rng, n=24):
    """~24 fragments: recent_share from the newest 40, the rest at random; at most 2
    from any one session."""
    by_new = sorted(frags, key=lambda f: f["t"], reverse=True)
    per, out = {}, []

    def take(src, k):
        src = list(src)
        rng.shuffle(src)
        for f in src:
            if len(out) >= k:
                return
            if f not in out and per.get(f["sid"], 0) < 2:
                out.append(f)
                per[f["sid"]] = per.get(f["sid"], 0) + 1

    take(by_new[:40], int(n * m["recent_share"]))
    take(frags, n)
    return out


def plan(frags, seats, bed_s, rng):
    """Seat layout: each seat plays its fragments one after another (looping its list),
    1-5 s apart, from a staggered start. -> [[(fragment, at_s), ...] per seat]."""
    lists = [frags[i::seats] or [frags[i % len(frags)]] for i in range(seats)]
    out = []
    for s, lst in enumerate(lists):
        at, i, row = rng.uniform(0, 4) + s * rng.uniform(0.3, 1.5), 0, []
        while at < bed_s:
            f = lst[i % len(lst)]
            row.append((f, at))
            at += f["len"] + rng.uniform(1, 5)
            i += 1
        out.append(row)
    return out


def render(frags, pool_dir, out, cfg, rng, tmp, dark=0):
    """One bed -> out. dark = how many darkening steps (6.5): 1 low-passes -100 Hz,
    2 reverb +10 points wetter, 3 one more seat, 4 a third of fragments backwards."""
    m = _cfg(cfg)
    lp = max(500, m["lowpass_hz"] - (100 if dark >= 1 else 0))
    wet_add = 0.10 if dark >= 2 else 0.0
    seats = min(5, max(3, int(m["voices"])) + (1 if dark >= 3 else 0))
    pad = 6.0     # seamless() trims 2 s from each end and crossfades 2 s
    n = int((m["bed_s"] + pad) * RATE)
    shifted = {}
    for f in frags:   # one pitch shift (+-80 cents) per fragment, per bed
        y = fx(read(Path(pool_dir) / f["file"]), "pitch", f"{rng.uniform(-80, 80):.0f}",
               tmp=tmp)
        if dark >= 4 and rng.random() < 1 / 3:
            y = y[::-1]
        shifted[f["file"]] = y
    layout = plan(frags, seats, m["bed_s"] + pad, rng)
    # seats nearest first; the far seats are softer, darker and wetter
    order = [SEATS[0]] + sorted(SEATS[1:seats], key=lambda s: -s[0])
    mix = np.zeros(n)
    for row, (lvl, lp_off, wet) in zip(layout, order):
        track = np.zeros(n)
        for f, at in row:
            y, a = shifted[f["file"]], int(at * RATE)
            y = y[:max(0, n - a)]
            track[a:a + len(y)] += y
        track = fx(track, "lowpass", "-2", max(400, lp + lp_off), tmp=tmp)
        w = min(1.0, wet + wet_add)
        wet_sig = fx(track, "reverb", "-w", "75", "60", "80", tmp=tmp)
        mix += 10 ** (lvl / 20) * ((1 - w) * track + w * wet_sig[:n])
    # the whole bed: gentle compression, steep low-pass, high-pass, a large dark room
    mix = fx(mix * 0.5, "compand", "0.05,0.5", "6:-60,-60,-30,-24,0,-14", "0", "-90",
             "0.05", tmp=tmp)
    room = fx(mix, "reverb", "-w", m["reverb"], "70", "100", tmp=tmp)[:n]
    w = min(1.0, 0.8 + wet_add)
    mix = (1 - w) * mix + w * room
    mix = fx(mix, "sinc", "-a", "120", "200-%d" % lp, "-t", "150", tmp=tmp)
    from .synth import seamless
    mix = seamless(mix)
    _level(mix, out, cfg, m["level_db"], tmp)
    return {"voices": seats, "fragments": len(frags), "lowpass_hz": lp,
            "sessions": len({f["sid"] for f in frags}), "layout": layout}


def _level(x, out, cfg, target_db, tmp):
    """Loudness as heard through the earpiece EQ (soundscape.match); if that is not
    available, plain active loudness."""
    a = Path(tmp) / "_lvl.wav"
    write(a, x / max(1.0, np.abs(x).max()))
    try:
        from .soundscape import match
        match(a, out, target_db, cfg, tmp)
    except Exception as e:
        log.info("murmur: earpiece match unavailable (%s), plain levelling", e)
        y = read(a)
        y = y * 10 ** ((target_db - active_db(y)) / 20)
        write(out, np.clip(y, -0.89, 0.89))


def _check(bed, frags, tr, pool_dir):
    """Fail if the bed's transcript shares 2+ consecutive words with a fragment's."""
    heard = _words(tr(bed))
    pairs = set(zip(heard, heard[1:]))
    for f in frags:
        if f.get("text") is None:
            f["text"] = tr(Path(pool_dir) / f["file"])
        w = _words(f["text"])
        if pairs & set(zip(w, w[1:])):
            return False
    return True


def build_beds(cfg, data_dir, transcriber=None, count=None, now=None, seed=None):
    """Render `count` new beds (default: [murmur] beds, a full rebuild), each replacing
    the oldest, keeping [murmur] beds. Returns the beds written."""
    m = _cfg(cfg)
    pool_dir, bed_dir = _dirs(data_dir)
    bed_dir.mkdir(parents=True, exist_ok=True)
    pool = _load(data_dir)
    frags = eligible(pool, m, now)
    nsess = len({f["sid"] for f in frags})
    if nsess < m["min_sessions"]:
        log.info("murmur: %d sessions past the hold-back (< %d): no bed", nsess,
                 m["min_sessions"])
        pool["last_build"] = {"t": time.time(), "bed": None, "skipped": "empty_pool"}
        _save(data_dir, pool)
        return []
    rng = random.Random(seed)
    tr = (transcriber or _transcriber(m)) if m["check"] == "whisper" else None
    made = []
    for _ in range(int(count or m["beds"])):
        chosen = pick(frags, m, rng)
        name = f"bed_{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns() % 10**9:09d}.wav"
        result = {"t": time.time(), "bed": None, "check": "not_run", "tries": 0,
                  "sids": sorted({f["sid"] for f in chosen})}
        with tempfile.TemporaryDirectory(dir=bed_dir) as td:
            out = Path(td) / "bed.wav"
            for dark in range(int(m["check_tries"]) + 1 if tr else 1):
                info = render(chosen, pool_dir, out, cfg, rng, td, dark)
                result.update(tries=dark + 1, voices=info["voices"],
                              fragments=info["fragments"], sessions=info["sessions"],
                              lowpass_hz=info["lowpass_hz"])
                if not tr:
                    break
                ok = _check(out, chosen, tr, pool_dir)
                result["check"] = "pass" if ok else "fail"
                if ok:
                    break
                log.info("murmur: bed words readable, darkening (step %d)", dark + 1)
            if result["check"] != "fail":
                os.replace(out, bed_dir / name)      # same filesystem: atomic
                result["bed"] = name
                made.append(bed_dir / name)
            else:
                log.warning("murmur: bed still readable after %d tries, thrown away",
                            result["tries"])
        pool["last_build"] = result
        log.info("murmur: bed %s", result)
        # keep the newest `beds`, drop the oldest
        for old in beds(data_dir)[:-int(m["beds"])]:
            old.unlink(missing_ok=True)
    _save(data_dir, pool)
    return made


def beds(data_dir):
    """Ready beds, oldest first (empty if none)."""
    d = _dirs(data_dir)[1]
    return sorted(d.glob("bed_*.wav")) if d.exists() else []


def status(cfg_or_dir, data_dir=None, now=None):
    """Pool fragments, sessions, beds, last ingest / build. status(data_dir) or
    status(cfg, data_dir)."""
    cfg = cfg_or_dir if data_dir is not None else {}
    data_dir = data_dir if data_dir is not None else cfg_or_dir
    pool = _load(data_dir)
    m = _cfg(cfg)
    ok = eligible(pool, m, now)
    return {"fragments": len(pool["fragments"]), "sessions": len(pool["sessions"]),
            "usable_sessions": len({f["sid"] for f in ok}), "beds": len(beds(data_dir)),
            "last_ingest": pool.get("last_ingest"), "last_build": pool.get("last_build")}


def main(argv=None):
    from . import config
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        os.nice(19)       # never in the way of the mixer
    except (AttributeError, OSError):
        pass
    conf = Path(__file__).resolve().parent.parent / "config.toml"
    if argv[:1] == ["--config"]:
        conf, argv = Path(argv[1]), argv[2:]
    cfg = config.load(conf)
    data_dir = Path(cfg["paths"]["data_dir"])
    if argv[:1] == ["ingest"] and len(argv) == 3:
        n = ingest(Path(argv[1]), argv[2], cfg, data_dir)
        if n:
            build_beds(cfg, data_dir, count=1)
    elif argv[:1] == ["build"]:
        build_beds(cfg, data_dir)
    elif argv[:1] == ["status"]:
        print(json.dumps(status(cfg, data_dir), indent=1))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
