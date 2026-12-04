"""The booth's whole sound, pre-built at start-up into <assets>/mix/.

Loudness is measured the way it reaches the ear: through the earpiece EQ (audio.earpiece_fx),
as the power average of the "active" 50 ms frames (those within 20 dB of the loudest).
Every sound is gain-matched to the level for its role ([mix] in config.toml).

What is built (only again when a source, a setting or this code changes; see .key):

    listener/<voice>/<line>_<take>.wav   the listener's lines in each amorphous voice
                                         (brief section 5), matched to [mix] listener_db
                                         (soft takes 4 dB under, fuller takes 3 dB over)
    listener/index.json                  {line: [take, ...]}
    prompts/<voice>/{consent,intro,repeat}.wav
                                         intro and repeat: Kesh's own voice, unshifted;
                                         consent in a plain, clear chain (same file in
                                         every voice folder), all matched to voice_db
    paddle_{down,up}_{1..4}.wav          the pedal thocks
    scape/                               the live scape's sound bank (s2l/scape.py)

Sources: prompts/<name>.(wav|m4a) and prompts/listener/<line>_<take>.(wav|m4a).
"""
import hashlib
import json
import logging
import math
import re
import shutil
import subprocess
from pathlib import Path

import numpy as np

from . import synth
from .audio import earpiece_fx

log = logging.getLogger("s2l.soundscape")

ROOT = Path(__file__).resolve().parent.parent
PROMPTS_DIR = ROOT / "prompts"
SOUNDDESIGN = ROOT / "sounddesign" / "wav"   # only the three hiss beds are still used
RATE = 24000
VERSION = 5   # bump to force a rebuild after changing this file

# voice preset -> pitch shift(s) in cents; two shifts are mixed equally (brief 5.2)
# kept lower than first built (Kesh: "just a high pitch thing"): mostly around his own pitch
# 20261204: a narrower, neutral range (Kesh: first "too manly", then the choir "too shrill")
PRESETS = {"low": (-150,), "mid": (50,), "high": (200,), "small": (300,), "blend": (-150, 200)}

# the choir (Kesh: "many human, with harmonies", like the Avatar State): every reply is a
# crowd speaking in unison. (cents from the preset voice, volume, ms late). Retuned after
# a spectrogram pass: no octave-up layer (it made it shrill), and the copies sit 23-71 ms
# apart so they read as other people, not as a flanger (7-40 ms combs sound metallic).
CHOIR = [(0, 1.0, 0), (9, 0.6, 23), (-11, 0.55, 47), (5, 0.45, 71),   # the crowd, in unison
         (-500, 0.28, 37), (-1200, 0.22, 15),                         # a fourth, an octave down
         (700, 0.12, 53)]                                              # a hint of a fifth up
PROMPTS = ("consent", "intro", "repeat")
TAKE_GAIN = {"soft": -4.0, "full": 3.0, "normal": 0.0}   # brief section 8
# the "glue": soft 2:1 above -24 dBFS, plus a gentle downward step below -50 dBFS so the
# recording's hiss between words sinks a little instead of being lifted by the levelling
GLUE = ["compand", "0.01,0.25", "6:-80,-95,-50,-50,-24,-24,0,-12", "0", "-90", "0.02"]
# the three hiss beds under the scape (from the sound design), if they are there
BEDS = ("parked", "intro_bed", "reply_bed")


class SoxError(RuntimeError):
    pass


def sox(*args):
    cmd = ["sox", "-V1", *[str(a) for a in args]]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SoxError(f"{' '.join(cmd)}\n{r.stderr.strip()}")



# ---------- loudness ----------

def loudness_db(path, cfg, tmp_dir, fx=True):
    """Active loudness of a file as heard through the earpiece EQ (dBFS)."""
    path = Path(path)
    chain = earpiece_fx(cfg) if fx else []
    if chain[-3:] == ["gain", "-l", "0"]:
        chain = chain[:-3]   # measure the EQ only, not its safety limiter
    if chain:
        heard = Path(tmp_dir) / f"_heard_{path.stem}.wav"
        sox(path, heard, *chain)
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
        sox(path, heard, *chain)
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
    peak = cfg["mix"].get("peak_db", -1.0)
    tmp_dir = Path(tmp_dir)
    a = tmp_dir / f"_m_{Path(dst).stem}.wav"
    sox(src, "-b", "16", a, "channels", "1", "rate", str(RATE))
    for _ in range(3):   # the limiter takes a little loudness back: correct again
        g = target_db - loudness_db(a, cfg, tmp_dir)
        if abs(g) < 0.3:
            break
        b = tmp_dir / f"_m2_{Path(dst).stem}.wav"
        sox(a, b, *limit_fx(g, peak))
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


# ---------- source preparation ----------

def decode(src, dst):
    """Any recording (wav, or m4a via ffmpeg) -> 24 kHz mono 16-bit WAV."""
    src = Path(src)
    if src.suffix.lower() == ".wav":
        sox(src, "-c", "1", "-b", "16", "-r", str(RATE), dst)
        return dst
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SoxError(f"ffmpeg is needed to read {src.name}")
    r = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(src), "-ac", "1",
                        "-ar", str(RATE), "-sample_fmt", "s16", str(dst)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SoxError(r.stderr.strip())
    return dst


def trim(path, before_s=0.06, after_s=0.15, above_floor_db=12.0):
    """Cut the silence off both ends, in place. The noise floor is the quiet end of the
    recording's 10 ms frames (digital silence from the encoder ignored); speech is anything
    `above_floor_db` over it, smoothed over 50 ms so a lone click does not count. Nothing
    inside the take is touched."""
    x = _read(path)
    n = int(RATE * 0.01)
    fr = x[:len(x) // n * n].reshape(-1, n)
    d = 10 * np.log10(np.mean(fr ** 2, axis=1) + 1e-12)
    real = d[d > -85]
    if not len(real):
        return path
    floor = np.percentile(real, 20)
    sm = np.convolve(np.pad(d, 2, mode="edge"), np.ones(5) / 5, mode="valid")
    on = np.flatnonzero(sm > max(floor + above_floor_db, real.max() - 45))
    if not len(on):
        return path
    a = max(0, on[0] * n - int(before_s * RATE))
    b = min(len(x), (on[-1] + 1) * n + int(after_s * RATE))
    synth.write(path, x[a:b])
    return path


def _source(folder, stem):
    for ext in (".wav", ".m4a"):
        p = Path(folder) / f"{stem}{ext}"
        if p.exists():
            return p
    return None


def parse_take(stem):
    """'mmhmm_soft_2' -> ('mmhmm', 'soft_2'); 'go_on_1' -> ('go_on', '1'); else None."""
    m = re.fullmatch(r"(.+?)_((?:(?:soft|full)_)?\d+)", stem)
    return (m.group(1), m.group(2)) if m else None


def take_class(take):
    """'soft_2' -> 'soft', 'full_1' -> 'full', '3' -> 'normal'."""
    return take.split("_")[0] if "_" in str(take) else "normal"


# ---------- the amorphous voice (brief section 5) ----------

def _voice_chain(band, reverb, ethereal=True):
    """Everything after the pitch shift: band, glue, a slow shimmer, a large soft room.
    The aim is ethereal, not "a man on the phone": nobody in particular, slightly far away."""
    if ethereal:   # soft slopes, no brick wall (a hard cut rings), a dip where the
        #            earpiece is harsh: a comfortable range, like Kesh's own intro
        fx = ["highpass", str(band[0]), "lowpass", str(band[1]), "lowpass", str(band[1]),
              "equalizer", "2700", "1.4q", "-4", "bass", "3", "220", *GLUE]
    else:
        fx = ["sinc", f"{band[0]}-{band[1]}", "bass", "3", "220", *GLUE]
    if not ethereal:   # Kesh's own prompts: clear, just a touch of room
        if reverb:
            fx += ["pad", "0", "0.4", "reverb", str(reverb), "50", "40", "0", "0", "-10",
                   "channels", "1"]
        return fx
    fx += ["chorus", "0.7", "0.8", "55", "0.25", "0.2", "2.0", "-s"]   # slow, light drift
    if reverb:
        fx += ["pad", "0", "1.6", "reverb", str(reverb), "60", "100", "0", "35", "-1",
               "channels", "1"]
    return fx


def render_voice(prepared, dst, shifts, band, reverb, target_db, cfg, tmp, ethereal=True):
    """A trimmed 24 kHz take -> pitch shift(s) -> chain -> matched to target_db."""
    tmp = Path(tmp)
    stem = Path(dst).stem
    parts = []
    for i, cents in enumerate(shifts):
        p = tmp / f"_p{i}_{stem}.wav"
        if cents:
            sox(prepared, p, "pitch", str(cents), "rate", str(RATE))
        else:
            shutil.copyfile(prepared, p)
        parts.append(p)
    shifted = parts[0]
    if len(parts) > 1:   # "blend": the shifted voices mixed equally
        shifted = tmp / f"_pm_{stem}.wav"
        sox("-m", *parts, shifted)
    if ethereal:   # the choir: no single person, age or gender
        mixin = []
        for i, (cents, vol, late_ms) in enumerate(CHOIR):
            lay = tmp / f"_c{i}_{stem}.wav"
            fx = (["pitch", str(cents)] if cents else []) + ["rate", str(RATE)]
            if late_ms:
                fx += ["pad", f"{late_ms / 1000:.3f}", "0"]
            sox(shifted, lay, *fx)
            mixin += ["-v", f"{vol}", lay]
            parts.append(lay)
        choir = tmp / f"_g_{stem}.wav"
        sox("-m", *mixin, choir)
        parts.append(shifted)
        shifted = choir
    wet = tmp / f"_w_{stem}.wav"
    raw_wet = tmp / f"_r_{stem}.wav"
    sox(shifted, raw_wet, *_voice_chain(band, reverb, ethereal))
    # fades in their own pass: some sox builds cannot fade after chorus ("length unknown")
    sox(raw_wet, wet, "fade", "t", "0.01", "-0", "0.01")
    parts.append(raw_wet)
    match(wet, dst, target_db, cfg, tmp)
    for f in (*parts, shifted, wet):
        Path(f).unlink(missing_ok=True)
    return dst


def voices(cfg):
    """The preset voices this config builds."""
    want = cfg.get("listener", {}).get("voices", list(PRESETS))
    return [v for v in want if v in PRESETS]


# ---------- paths the engine uses ----------

def mix_dir(assets):
    return Path(assets) / "mix"


def listener_lines(assets):
    """{line: [take, ...]} of every built listener line, e.g. {"mmhmm": ["1", "soft_1"]}."""
    f = mix_dir(assets) / "listener" / "index.json"
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return {}


def listener_path(assets, voice, line, take):
    return mix_dir(assets) / "listener" / voice / f"{line}_{take}.wav"


def prompt_path(assets, voice, name):
    """name: consent, intro or repeat."""
    return mix_dir(assets) / "prompts" / voice / f"{name}.wav"


def scape_manifest(assets):
    return mix_dir(assets) / "scape" / "manifest.json"


# ---------- the live scape's sound bank ----------

def _bed_src(name, cfg):
    snd = cfg.get("sound", {})
    variant = snd.get("overrides", {}).get(name, snd.get("variant", "keeper"))
    if variant in ("keeper", "B"):
        b = SOUNDDESIGN / "alt" / f"{name}_B.wav"
        if b.exists():
            return b
    a = SOUNDDESIGN / f"{name}.wav"
    return a if a.exists() else None


def build_scape_bank(mix, cfg, tmp):
    """Render synth.BANK + the drone loops + seamless bed loops into mix/scape/, each kind
    matched to its [scape] level (as heard), and write manifest.json for the mixer.
    The beds are the sound design's hiss beds when present, else synthetic line hiss."""
    sd = mix / "scape"
    sd.mkdir(exist_ok=True)
    lv = cfg["scape"]
    man = {}

    def put(kind, i, x, level, reverb=0):
        raw = synth.write(tmp / f"_{kind}{i}.wav", synth._norm(x) * 0.5)
        src = raw
        if reverb:
            src = tmp / f"_{kind}{i}_r.wav"
            sox(raw, src, "pad", "0", "1.5", "reverb", str(reverb), "50", "90", "0", "20", "0")
        fn = f"{kind}_{i}.wav"
        match(src, sd / fn, level, cfg, tmp)
        man.setdefault(kind, []).append(fn)

    beds = [p for p in (_bed_src(n, cfg) for n in BEDS) if p]
    rng = np.random.default_rng(5)
    for i, b in enumerate(beds):
        put("bed", i, synth.seamless(_read(b)), lv["bed_db"] - 4.8)   # 3 beds sum ~ +4.8 dB
    for i, secs in enumerate(() if beds else (19, 27, 41)):
        # a bandnoise made by FFT is periodic over its length: already a seamless loop
        put("bed", i, synth.bandnoise(int(secs * RATE), 250, 2600, rng, brown=True),
            lv["bed_db"] - 4.8)
    for root, freqs in synth.DRONE_ROOTS.items():
        for i, (f, secs) in enumerate(zip(freqs, synth.LOOP_SECONDS)):
            put(f"drone_{root}", i, synth.drone_loop(f, secs, seed=int(f) + i), lv["drone_db"] - 6)
    for kind, (maker, count, rv) in synth.BANK.items():
        if f"{kind}_db" not in lv:
            continue
        for i in range(count):
            if kind == "note":
                x = synth.far_note(synth.DORIAN[i % len(synth.DORIAN)], seed=100 + i)
            else:
                x = maker(seed=97 * (list(synth.BANK).index(kind) + 1) + i)
            put(kind, i, x, lv[f"{kind}_db"], rv)
    (sd / "manifest.json").write_text(json.dumps(man, indent=1))
    return sd / "manifest.json"


# ---------- build ----------

def _key(cfg, sources):
    k = {"v": VERSION, "mix": cfg["mix"], "listener": cfg.get("listener", {}),
         "scape": cfg["scape"], "sound": cfg.get("sound", {}), "presets": PRESETS,
         "fx": earpiece_fx(cfg),
         "src": sorted((str(p), Path(p).stat().st_mtime) for p in sources if Path(p).exists())}
    return hashlib.sha1(json.dumps(k, sort_keys=True, default=str).encode()).hexdigest()


def build(assets, cfg, force=False, prompts_dir=PROMPTS_DIR):
    """Build <assets>/mix/ (see the top of this file). Returns the mix dir."""
    assets, prompts_dir = Path(assets), Path(prompts_dir)
    mix = mix_dir(assets)
    snd = cfg.get("sound", {})
    mx, ls = cfg["mix"], cfg.get("listener", {})
    lines = sorted(p for p in (prompts_dir / "listener").glob("*")
                   if p.suffix.lower() in (".wav", ".m4a") and parse_take(p.stem))
    prompts = {n: _source(prompts_dir, n) for n in PROMPTS}
    code = [Path(__file__), Path(synth.__file__)]   # rebuild when the sound code changes
    key = _key(cfg, lines + [p for p in prompts.values() if p] + code)
    keyf = mix / ".key"
    if not force and keyf.exists() and keyf.read_text() == key:
        return mix
    tmp = mix / "_build"
    shutil.rmtree(mix, ignore_errors=True)
    tmp.mkdir(parents=True)

    if snd.get("paddles", True):      # low, woody thocks: 4 takes each, rotated
        for i in range(1, 5):
            for d in ("down", "up"):
                raw = synth.write(tmp / f"_p{d}{i}.wav", synth.thock(d == "down", seed=i * 7))
                match(raw, mix / f"paddle_{d}_{i}.wav",
                      mx["paddle_db"] - (0 if d == "down" else 3), cfg, tmp)
    if snd.get("ambience", True):     # the open line: a live generative scape (s2l/scape.py)
        build_scape_bank(mix, cfg, tmp)

    def prepare(src, name):
        p = decode(src, tmp / f"_src_{name}.wav")
        return trim(p)

    vs = voices(cfg)
    band = ls.get("band_hz", [200, 3000])
    reverb = ls.get("reverb", 45)
    index = {}
    for src in lines:   # the listener's lines, in every voice
        line, take = parse_take(src.stem)
        try:
            dry = prepare(src, src.stem)
        except SoxError as e:
            log.error("listener %s: %s", src.name, e)
            continue
        target = mx.get("listener_db", -24.0) + TAKE_GAIN[take_class(take)]
        for v in vs:
            out = listener_path(assets, v, line, take)
            out.parent.mkdir(parents=True, exist_ok=True)
            render_voice(dry, out, PRESETS[v], band, reverb, target, cfg, tmp)
        index.setdefault(line, []).append(take)
    (mix / "listener").mkdir(exist_ok=True)
    (mix / "listener" / "index.json").write_text(json.dumps(index, indent=1, sort_keys=True))

    for name, src in prompts.items():   # consent: plain and clear; intro, repeat: per voice
        if src is None:
            continue
        try:
            dry = prepare(src, name)
        except SoxError as e:
            log.error("prompt %s: %s", src.name, e)
            continue
        # every prompt is Kesh's own voice, unshifted: clear phone band, just a touch of room
        one = tmp / f"{name}.wav"
        render_voice(dry, one, (0,), (200, 3800), 0 if name == "consent" else 12,
                     mx["voice_db"], cfg, tmp, ethereal=False)
        for v in vs:
            out = prompt_path(assets, v, name)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(one, out)

    shutil.rmtree(tmp, ignore_errors=True)
    keyf.write_text(key)
    log.info("soundscape built: %d listener lines x %d voices, prompts %s",
             sum(len(t) for t in index.values()), len(vs),
             ", ".join(n for n, p in prompts.items() if p) or "none")
    return mix
