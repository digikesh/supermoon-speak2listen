"""sox-based processing: take preparation, reply/echo/wait renders, generated assets.

One processing pass per take (docs/design.md section 6):
  edge-trim (padded, never inside) -> highpass 80 -> gentle compand -> 24 kHz
  -> RMS-of-voiced-frames loudness, gain capped (+18 dB, -1 dBFS peak) -> edge fades.
No denoiser: that is where the AHG build lost real voices.
"""
import logging
import shutil
import subprocess
from pathlib import Path

from . import vad
from .audio import wav_duration

log = logging.getLogger("s2l.process")

COMPAND = ["compand", "0.02,0.3", "6:-70,-70,-40,-40,-20,-28,0,-18", "0", "-90", "0.05"]
MAX_GAIN_DB = 18.0
PHONE_BAND = ["sinc", "250-3800"]
GREETING_TEXT = "The void is ready to receive your message."


class SoxError(RuntimeError):
    pass


def sox(*args):
    cmd = ["sox", "-V1", *[str(a) for a in args]]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SoxError(f"{' '.join(cmd)}\n{r.stderr.strip()}")


def prepare_take(raw, cfg, tmp_dir, ignore_head_s=0.0, end_limit_s=None):
    """Analyse and process a raw take. Returns dict with valid/processed/analysis."""
    m, a = cfg["message"], cfg["audio"]
    tmp_dir = Path(tmp_dir)
    an = vad.analyze(raw, start_s=ignore_head_s, end_s=end_limit_s)
    dur = an["duration"]
    end_cap = dur if end_limit_s is None else min(dur, end_limit_s)
    if an["first"] is None:
        start, end = ignore_head_s, end_cap
    else:
        start = max(ignore_head_s, an["first"] - m["pad_before_s"])
        end = min(end_cap, an["last"] + m["pad_after_s"])
    if end - start < 0.2:  # nothing usable: keep the whole window rather than nothing
        start, end = ignore_head_s, max(end_cap, ignore_head_s + 0.2)
    valid = an["voiced_s"] >= m["min_voiced_s"]

    stem = Path(raw).stem
    mid = tmp_dir / f"{stem}.mid.wav"
    out = tmp_dir / f"{stem}.proc.wav"
    sox(raw, "-b", "16", mid, "trim", f"{start:.3f}", f"={end:.3f}",
        "highpass", "-2", "80", *COMPAND, "rate", a["store_rate"])
    an2 = vad.analyze(mid)
    gain = 0.0
    if an2["voiced_rms_db"] > -100:
        gain = m["target_rms_db"] - an2["voiced_rms_db"]
    gain = min(gain, m["peak_ceiling_db"] - an2["peak_db"], MAX_GAIN_DB)
    d = wav_duration(mid)
    fade_out = min(0.15, d / 4)
    sox(mid, out, "gain", f"{gain:.2f}", "fade", "t", "0.03", f"{d:.3f}", f"{fade_out:.3f}")
    mid.unlink(missing_ok=True)
    log.info("take %s: voiced %.1fs, floor %.0f dB, thr %.0f dB, gain %+.1f dB, %s",
             stem, an["voiced_s"], an["floor_db"], an.get("threshold_db", 0), gain,
             "VALID" if valid else "invalid")
    return {"valid": valid, "processed": out, "analysis": an}


def bed_segment(assets, seconds, level_db, out, rng, fade=0.4):
    bed = Path(assets) / "bed.wav"
    bed_len = wav_duration(bed)
    seconds = max(0.2, seconds)
    if bed_len <= seconds + 0.1:
        sox(bed, out, "repeat", str(int(seconds // max(bed_len, 1)) + 1),
            "trim", "0", f"{seconds:.3f}", "gain", f"{level_db:.1f}",
            "fade", "t", f"{fade:.2f}", f"{seconds:.3f}", f"{fade:.2f}")
    else:
        off = rng.uniform(0, bed_len - seconds - 0.05)
        sox(bed, out, "trim", f"{off:.3f}", f"{seconds:.3f}", "gain", f"{level_db:.1f}",
            "fade", "t", f"{fade:.2f}", f"{seconds:.3f}", f"{fade:.2f}")


def _mix_with_bed(voice, out, cfg, assets, rng):
    bed = Path(out).with_suffix(".bed.wav")
    bed_segment(assets, wav_duration(voice), cfg["void"]["bed_level_db"], bed, rng)
    sox("-G", "-m", "-v", "1", voice, "-v", "1", bed, out)
    bed.unlink(missing_ok=True)


def render_reply(msg, out, cfg, assets, rng):
    v = Path(out).with_suffix(".v.wav")
    sox(msg, v, *PHONE_BAND, "pad", "0.5", "1.0")
    _mix_with_bed(v, out, cfg, assets, rng)
    v.unlink(missing_ok=True)


def render_echo(msg, out, cfg, assets, rng):
    v = Path(out).with_suffix(".v.wav")
    v2 = Path(out).with_suffix(".v2.wav")
    sox(msg, v, *PHONE_BAND, "pad", "0.3", "2.2",
        "echos", "0.8", "0.7", "350", "0.45", "700", "0.3", "1050", "0.18")
    d = wav_duration(v)
    sox(v, v2, "fade", "t", "0.02", f"{d:.3f}", f"{d * 0.4:.3f}")
    _mix_with_bed(v2, out, cfg, assets, rng)
    v.unlink(missing_ok=True)
    v2.unlink(missing_ok=True)


def render_wait(out, seconds, cfg, assets, rng):
    bed_segment(assets, seconds, cfg["void"]["wait_level_db"], out, rng, fade=0.8)


# ---------- generated assets ----------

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
        subprocess.run([espeak, "-v", "en-gb", "-s", "130", "-p", "25", "-w", str(tmp_src),
                        GREETING_TEXT], check=True, capture_output=True)
        src = tmp_src
        log.info("greeting: synthesised placeholder (replace with assets/greeting_source.wav)")
    g = assets / "_greet.wav"
    sox(src, "-r", str(rate), "-c", "1", "-b", "16", g, "pad", "0.15", "2.0",
        "sinc", "300-3400", "pitch", "-250", "reverb", "60", "50", "90",
        "echos", "0.8", "0.6", "180", "0.35", "360", "0.2", "tremolo", "6", "20",
        "gain", "-n", "-4")
    hiss = assets / "_ghiss.wav"
    sox("-n", "-r", str(rate), "-c", "1", "-b", "16", hiss, "synth",
        f"{wav_duration(g):.3f}", "whitenoise", "highpass", "2500", "gain", "-n", "-34")
    sox("-m", "-v", "1", g, "-v", "1", hiss, assets / "greeting.wav", "gain", "-n", "-3")
    for p in (g, hiss, tmp_src):
        p.unlink(missing_ok=True)
    return True
