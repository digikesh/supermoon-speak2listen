"""The booth's whole sound: one loudness for everything, an ethereal voice layer, and the
sound-design cues (sounddesign/wav) wired into the call.

Loudness is measured the way it reaches the ear: through the earpiece EQ (audio.earpiece_fx),
as the power average of the "active" 50 ms frames (those within 20 dB of the loudest).
Every sound is gain-matched to the level for its role ([mix] in config.toml):

    voice_db   prompts, a stranger's message, your echo
    cue_db     event cues: the tone, sent, received, lost, a stranger, hang-up...
    bed_db     the void on its own: lead-in, waiting
    under_db   beds under a voice: under the intro, under a message
    park_db    handset left off

Voices also get the ethereal layer ([voice]): a soft band, gentle glue compression, a
faint chorus double and a pre-delayed, damped reverb. Stored messages stay dry; the layer
is added when they are played, so it can be retuned at any time.

Everything is pre-built at start-up into <assets>/mix/ (rebuilt only when a source or a
setting changes). The engine plays mix/<name> when it exists, else the old asset.
"""
import hashlib
import json
import logging
import math
import shutil
from pathlib import Path

import numpy as np

from . import synth, vad
from .audio import earpiece_fx, wav_duration

log = logging.getLogger("s2l.soundscape")

SOUNDDESIGN = Path(__file__).resolve().parent.parent / "sounddesign" / "wav"
RATE = 24000
VERSION = 4   # bump to force a rebuild after changing this file

# mix/<name>.wav <- sound-design cue (take A in wav/, B "keeper" in wav/alt/<id>_B.wav), role
CUES = {
    "lead_in": ("lead_in", "bed"),
    "intro_bed": ("intro_bed", "under"),
    "tone_ready": ("speak_now", "cue"),
    "tone_sent": ("sent", "cue"),
    "void_wait": ("void_wait", "bed"),
    "success": ("success", "cue"),
    "error": ("error", "cue"),
    "reply_arrives": ("reply_arrives", "cue"),
    "echo_cue": ("echo", "cue"),
    "reply_bed": ("reply_bed", "under"),
    "hold_cue": ("hold_hint", "cue"),
    "hang_up": ("hang_up", "cue"),
    "parked": ("parked", "park"),
}
# fallbacks when there is no sound design: the old generated assets
FALLBACK = {"tone_ready": "tone_ready.wav", "tone_sent": "tone_sent.wav"}


def _sox(*args):
    from .process import sox
    sox(*args)


# ---------- loudness ----------

def loudness_db(path, cfg, tmp_dir, fx=True):
    """Active loudness of a file as heard through the earpiece EQ (dBFS)."""
    path = Path(path)
    chain = earpiece_fx(cfg) if fx else []
    if chain[-3:] == ["gain", "-l", "0"]:
        chain = chain[:-3]   # measure the EQ only, not its safety limiter
    if chain:
        heard = Path(tmp_dir) / f"_heard_{path.stem}.wav"
        _sox(path, heard, *chain)
        x = _read(heard)
        heard.unlink(missing_ok=True)
    else:
        x = _read(path)
    n = int(RATE * 0.05)
    if len(x) < n:
        x = np.pad(x, (0, n - len(x)))
    pw = np.mean(x[:len(x) // n * n].reshape(-1, n) ** 2, axis=1)
    if not len(pw) or pw.max() <= 0:
        return -120.0
    # reference: the loud end (98th percentile 50 ms frame), so a lone click can't set it
    top = np.percentile(pw, 98) if len(pw) >= 50 else pw.max()
    act = pw[pw >= top / 100.0]                       # within 20 dB of the loud end
    return float(10 * np.log10(act.mean() + 1e-20))


def cap_loudness(path, max_db, cfg, tmp_dir, window_s=0.4, release_s=0.4):
    """Never louder than max_db: the short-term loudness (window_s RMS, as heard through
    the earpiece EQ) is held at or under max_db by a smooth gain that drops at once (it
    looks ahead half a window) and recovers over release_s. Quieter passages are left
    alone. In place. Returns the most gain taken away (dB, <= 0)."""
    path = Path(path)
    x = _read(path)
    chain = earpiece_fx(cfg)
    if chain[-3:] == ["gain", "-l", "0"]:
        chain = chain[:-3]
    h = x
    if chain:
        heard = Path(tmp_dir) / f"_cap_{path.stem}.wav"
        _sox(path, heard, *chain)
        h = _read(heard)
        heard.unlink(missing_ok=True)
        if len(h) != len(x):
            h = np.resize(h, len(x))
    hop = int(RATE * 0.01)
    win = max(hop, int(RATE * window_s))
    c = np.concatenate([[0.0], np.cumsum(h ** 2)])
    centres = np.arange(0, len(x), hop)
    lo = np.clip(centres - win // 2, 0, len(x))
    hi = np.clip(centres + win // 2, 0, len(x))
    pw = (c[hi] - c[lo]) / np.maximum(1, hi - lo)
    level = 10 * np.log10(np.maximum(pw, 1e-12))
    g = np.minimum(0.0, max_db - level)              # dB per 10 ms hop
    # instant attack (the window is centred: it already looks ahead), smooth release
    up = hop / (RATE * release_s) * 20.0             # dB per hop the gain may rise
    for i in range(1, len(g)):
        g[i] = min(g[i], g[i - 1] + up)
    gain = 10 ** (np.interp(np.arange(len(x)), np.arange(len(g)) * hop, g) / 20)
    synth.write(path, x * gain)
    return float(g.min()) if len(g) else 0.0


def _read(path):
    from .mixer import load
    return load(path, RATE).astype(np.float64)


def peak_db(path):
    m = float(np.max(np.abs(_read(path)))) if Path(path).exists() else 0.0
    return 20 * math.log10(m) if m > 0 else -120.0


def match(src, dst, target_db, cfg, tmp_dir):
    """Gain src so it is heard at target_db; peaks limited to [mix] peak_db. -> dst."""
    mx = cfg["mix"]
    tmp_dir = Path(tmp_dir)
    a = tmp_dir / f"_m_{Path(dst).stem}.wav"
    _sox(src, "-b", "16", a, "channels", "1", "rate", str(RATE))
    for _ in range(3):   # the limiter takes a little loudness back: correct again
        g = target_db - loudness_db(a, cfg, tmp_dir)
        if abs(g) < 0.3:
            break
        b = tmp_dir / f"_m2_{Path(dst).stem}.wav"
        _sox(a, b, *limit_fx(g, mx["peak_db"]))
        b.replace(a)
    a.replace(dst)
    return dst


def limit_fx(gain_db, ceiling_db):
    """Gain by gain_db with peaks held at ceiling_db. sox's compand alone lets single-sample
    peaks through unless it can look ahead: drop by a headroom first (nothing clips on the
    way), a look-ahead (5 ms) limiter at the shifted ceiling, then back up. (Not sox's
    gain -l: that is a soft limiter that starts well below full scale and costs ~2 dB.)"""
    h = max(12.0, gain_db + 3.0)
    c = ceiling_db - h
    return ["gain", f"{gain_db - h:.2f}",
            "compand", "0,0.05", f"{c - 3:.1f},{c - 3:.1f},0,{c:.1f}", "0", "-90", "0.005",
            "gain", f"{h:.2f}"]


# ---------- the ethereal voice ----------

def voice_fx(cfg, wet=False, glue=True):
    """sox effects for every voice. wet=True: the echo (further away). glue=False for
    visitor messages: they were already levelled when saved; compressing them again made
    them dense and loud."""
    v = cfg["voice"]
    fx = ["highpass", str(v["highpass_hz"]), "lowpass", str(v["lowpass_hz"])]
    if glue and v.get("glue", True):   # soft 2:1 above -24 dBFS, 6 dB knee: evens the phrases out
        fx += ["compand", "0.01,0.25", "6:-70,-70,-24,-24,0,-12", "0", "-90", "0.02"]
    if v.get("shimmer", 0) > 0:   # a faint double, slightly detuned, as if from far away
        fx += ["chorus", "0.8", "0.9", "48", f"{v['shimmer']:.2f}", "0.17", "2.2", "-s"]
    rv = v["echo_reverb"] if wet else v["reverb"]
    if rv > 0:
        wet_db = v["reverb_wet_db"] + (3 if wet else 0)
        fx += ["pad", "0", f"{v['tail_s']:.2f}",
               "reverb", str(rv), str(v["reverb_damping"]), str(v["room"]), "0",
               str(v["reverb_predelay_ms"]), f"{wet_db:.1f}", "channels", "1"]
    return fx


def voice(src, dst, cfg, tmp_dir, wet=False, pre=(), target_db=None, glue=True):
    """A voice file -> ethereal layer -> matched to voice_db (or target_db)."""
    tmp = Path(tmp_dir) / f"_v_{Path(dst).stem}.wav"
    _sox(src, tmp, *pre, *voice_fx(cfg, wet, glue))
    match(tmp, dst, cfg["mix"]["voice_db"] if target_db is None else target_db, cfg, tmp_dir)
    tmp.unlink(missing_ok=True)
    return dst


def decay(path, end_db, hold=0.12):
    """Fade a file off steeply: full level for the first `hold` of it, then straight down
    in dB to end_db at the very end (an echo dying away, not a gentle tail fade)."""
    x = _read(path)
    n = len(x)
    h = int(n * hold)
    curve = np.zeros(n)
    curve[h:] = np.linspace(0, end_db, n - h)
    synth.write(path, x * 10 ** (curve / 20))
    return path


# ---------- the live scape's sound bank ----------

def build_scape_bank(mix, cfg, tmp):
    """Render synth.BANK + the drone loops + seamless bed loops into mix/scape/, each kind
    matched to its [scape] level (as heard), and write manifest.json for the engine."""
    sd = mix / "scape"
    sd.mkdir(exist_ok=True)
    lv = cfg["scape"]
    man = {}
    rng = np.random.default_rng(11)

    def put(kind, i, x, level, reverb=0):
        raw = synth.write(tmp / f"_{kind}{i}.wav", synth._norm(x) * 0.5)
        src = raw
        if reverb:
            src = tmp / f"_{kind}{i}_r.wav"
            _sox(raw, src, "pad", "0", "1.5", "reverb", str(reverb), "50", "90", "0", "20", "0")
        fn = f"{kind}_{i}.wav"
        match(src, sd / fn, level, cfg, tmp)
        man.setdefault(kind, []).append(fn)

    beds = [mix / f"{n}.wav" for n in ("parked", "intro_bed", "reply_bed")]
    for i, b in enumerate(p for p in beds if p.exists()):
        put("bed", i, synth.seamless(_read(b)), lv["bed_db"] - 4.8)   # 3 beds sum ~ +4.8 dB
    for root, freqs in synth.DRONE_ROOTS.items():
        for i, (f, secs) in enumerate(zip(freqs, synth.LOOP_SECONDS)):
            put(f"drone_{root}", i, synth.drone_loop(f, secs, seed=int(f) + i), lv["drone_db"] - 6)
    for kind, (maker, count, rv) in synth.BANK.items():
        for i in range(count):
            if kind == "note":
                x = synth.far_note(synth.DORIAN[i % len(synth.DORIAN)], seed=100 + i)
            elif kind == "murmur":
                x = synth.murmur(rng.uniform(2.5, 5.0), rng)
            else:
                x = maker(seed=97 * (list(synth.BANK).index(kind) + 1) + i)
            put(kind, i, x, lv[f"{kind}_db"], rv)
    (sd / "manifest.json").write_text(json.dumps(man, indent=1))
    return sd / "manifest.json"


# ---------- beds and cues ----------

def fit(src, dst, seconds, fade_in=0.05, fade_out=0.5):
    """Loop (or trim) a bed to exactly `seconds`, with fades."""
    d = wav_duration(src)
    seconds = max(0.2, seconds)
    reps = [] if d >= seconds else ["repeat", str(int(seconds // max(d, 0.5)) + 1)]
    _sox(src, dst, *reps, "trim", "0", f"{seconds:.3f}",
         "fade", "t", f"{min(fade_in, seconds / 2):.2f}", f"{seconds:.3f}",
         f"{min(fade_out, seconds / 2):.2f}")
    return dst


def under(voice_wav, bed, out, cfg, tmp_dir, lead_s=0.0):
    """Mix a (pre-levelled) bed under a voice; the bed starts lead_s before the voice."""
    tmp_dir = Path(tmp_dir)
    total = wav_duration(voice_wav) + lead_s
    b = tmp_dir / f"_b_{Path(out).stem}.wav"
    fit(bed, b, total, fade_in=min(1.0, lead_s or 0.3), fade_out=1.2)
    v = voice_wav
    if lead_s:
        v = tmp_dir / f"_lv_{Path(out).stem}.wav"
        _sox(voice_wav, v, "pad", f"{lead_s:.2f}", "0")
    m = tmp_dir / f"_mx_{Path(out).stem}.wav"
    _sox("-m", "-v", "1", v, "-v", "1", b, m)
    _sox(m, out, *limit_fx(0.0, cfg["mix"]["peak_db"]))   # the bed adds to the peaks
    for f in (b, m):
        f.unlink(missing_ok=True)
    if v != voice_wav:
        Path(v).unlink(missing_ok=True)
    return out


def concat(parts, out, gap_s=0.0):
    parts = [p for p in parts if p and Path(p).exists()]
    if len(parts) == 1:
        shutil.copyfile(parts[0], out)
        return out
    if gap_s and parts:
        g = Path(out).with_suffix(".gap.wav")
        _sox("-n", "-r", str(RATE), "-c", "1", "-b", "16", g, "trim", "0", f"{gap_s:.2f}")
        seq = []
        for p in parts:
            seq += [p, g]
        parts = seq[:-1]
    _sox(*parts, out)
    if gap_s:
        Path(out).with_suffix(".gap.wav").unlink(missing_ok=True)
    return out


def _cue_src(cue_id, cfg):
    variant = cfg["sound"].get("overrides", {}).get(cue_id, cfg["sound"]["variant"])
    if variant in ("keeper", "B"):
        b = SOUNDDESIGN / "alt" / f"{cue_id}_B.wav"
        if b.exists():
            return b
    a = SOUNDDESIGN / f"{cue_id}.wav"
    return a if a.exists() else None


# ---------- build ----------

def _key(cfg, sources):
    k = {"v": VERSION, "mix": cfg["mix"], "voice": cfg["voice"], "sound": cfg["sound"],
         "scape": cfg["scape"],
         "fx": earpiece_fx(cfg),
         "src": sorted((str(p), Path(p).stat().st_mtime) for p in sources if Path(p).exists())}
    return hashlib.sha1(json.dumps(k, sort_keys=True, default=str).encode()).hexdigest()


def build(assets, cfg, force=False):
    """Build <assets>/mix/: every prompt and cue, levelled and dressed. Returns mix dir."""
    assets = Path(assets)
    mix = assets / "mix"
    if not cfg["sound"]["enabled"]:
        if mix.exists():
            shutil.rmtree(mix, ignore_errors=True)
        return None
    mx = cfg["mix"]
    srcs = {}
    if cfg["sound"]["cues"]:
        for name, (cid, role) in CUES.items():
            s = _cue_src(cid, cfg)
            if s:
                srcs[name] = (s, role)
    for name, fn in FALLBACK.items():
        if name not in srcs and (assets / fn).exists():
            srcs[name] = (assets / fn, "cue")
    # the dry prompts (process.build_prompts: levelled, no effects)
    from .process import PROMPTS   # intro, outro, hold_hint and the nudges
    dry = {n: assets / f"{n}.wav" for n in PROMPTS}
    code = [Path(__file__), Path(synth.__file__), Path(__file__).with_name("process.py")]   # rebuild when the sound code changes
    key = _key(cfg, [s for s, _ in srcs.values()] + list(dry.values()) + code)
    keyf = mix / ".key"
    if not force and keyf.exists() and keyf.read_text() == key:
        return mix
    tmp = mix / "_build"
    shutil.rmtree(mix, ignore_errors=True)
    tmp.mkdir(parents=True)
    level = {"cue": mx["cue_db"], "bed": mx["bed_db"], "under": mx["under_db"],
             "park": mx["park_db"]}
    snd = cfg["sound"]
    if snd.get("tones") == "drone":   # deep, droney tones instead of the design's beeps
        for name, fn in synth.TONES.items():
            raw = synth.write(tmp / f"_{name}_dry.wav", fn())
            wet = tmp / f"_{name}.wav"
            _sox(raw, wet, "pad", "0", "0.8", "reverb", "45", "60", "80", "0", "15", "-3")
            srcs[name] = (wet, "cue")
    for name, (s, role) in srcs.items():
        match(s, mix / f"{name}.wav", level[role], cfg, tmp)
    if snd.get("paddles", True):      # low, woody thocks: 4 takes each, rotated
        for i in range(1, 5):
            for d in ("down", "up"):
                raw = synth.write(tmp / f"_p{d}{i}.wav", synth.thock(d == "down", seed=i * 7))
                match(raw, mix / f"paddle_{d}_{i}.wav",
                      mx["paddle_db"] - (0 if d == "down" else 3), cfg, tmp)
    if snd.get("ambience", True):     # the open line: a live generative scape (s2l/scape.py)
        build_scape_bank(mix, cfg, tmp)
    # prompts: ethereal voice, then dressed with their cues / beds
    for n, d in dry.items():
        if not d.exists():
            continue
        v = voice(d, tmp / f"{n}_v.wav", cfg, tmp)
        if n == "intro" and (mix / "intro_bed.wav").exists():
            under(v, mix / "intro_bed.wav", mix / "intro.wav", cfg, tmp, lead_s=0.0)
        elif n == "outro":   # received, then the outro
            concat([mix / "success.wav", v], mix / "outro.wav", gap_s=0.15)
        elif n == "hold_hint":
            concat([mix / "hold_cue.wav", v], mix / "hold_hint.wav", gap_s=0.1)
        else:
            shutil.copyfile(v, mix / f"{n}.wav")
    shutil.rmtree(tmp, ignore_errors=True)
    keyf.write_text(key)
    log.info("soundscape built: %s", ", ".join(sorted(p.stem for p in mix.glob("*.wav"))))
    return mix
