"""Where the booth keeps things, and the session recordings (brief section 10).

    <data_dir>/sessions/YYYYMMDD/YYYYMMDD_HHMMSS_<sid>.opus   the recordings
    <data_dir>/tmp/        the recording being made (cleared at start-up)
    <data_dir>/state/      small state files
    <data_dir>/assets/     built sounds

Power-cut safety: everything is written to tmp/, fsynced, then os.replace()d into place,
then the directory is fsynced. A recording exists whole or not at all.
"""
import logging
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

log = logging.getLogger("s2l.store")

# stored audio may be any of these
AUDIO_EXT = (".wav", ".ogg", ".opus", ".flac")


def audio_files(d):
    return [p for p in Path(d).iterdir() if p.suffix in AUDIO_EXT] if Path(d).exists() else []


def encode(src, dst_dir, stem, fmt):
    """Compress src into dst_dir/<stem>.<fmt> (written to a temp name, fsynced, renamed).
    fmt: "ogg" (Vorbis via sox), "opus" (via ffmpeg), "flac" (sox) or "wav" (no
    compression). Any encoder failure keeps the WAV, so a recording is never lost.
    Returns the final path; src is gone afterwards."""
    src = Path(src)
    if fmt in ("ogg", "opus", "flac"):
        dst = Path(dst_dir) / f"{stem}.{fmt}"
        part = src.with_name(f"{src.stem}.enc.{fmt}")
        cmd = (["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(src), "-ac", "1",
                "-c:a", "libopus", "-b:a", "32k", "-application", "voip", str(part)]
               if fmt == "opus" else
               ["sox", "-V1", str(src), "-C", "4" if fmt == "ogg" else "8", str(part)])
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=120)
            atomic_move(part, dst)
            src.unlink(missing_ok=True)
            return dst
        except (OSError, subprocess.SubprocessError) as e:
            part.unlink(missing_ok=True)
            log.warning("could not encode %s as %s, keeping WAV: %s", src.name, fmt, e)
    dst = Path(dst_dir) / f"{stem}.wav"
    atomic_move(src, dst)
    return dst


def _fsync_dir(d):
    try:
        fd = os.open(str(d), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_move(src, dst):
    """fsync src, replace into dst, fsync dst's directory. src must be on the same fs."""
    with open(src, "rb") as f:
        os.fsync(f.fileno())
    os.replace(src, dst)
    _fsync_dir(Path(dst).parent)


def atomic_write_text(path, text):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


class Store:
    SUBDIRS = ("sessions", "tmp", "state", "assets")

    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg["paths"]["data_dir"])
        for s in self.SUBDIRS:
            (self.root / s).mkdir(parents=True, exist_ok=True)

    def __getattr__(self, name):
        if name in self.SUBDIRS:
            return self.root / name
        raise AttributeError(name)

    def clean_tmp(self):
        """Delete what a crash left in tmp/ (a half-made recording is not kept)."""
        n = 0
        for p in self.tmp.iterdir():
            if p.is_file():
                p.unlink(missing_ok=True)
                n += 1
        for p in self.state.glob("*.tmp"):
            p.unlink(missing_ok=True)
        if n:
            log.info("cleared %d leftover tmp files", n)

    def free_mb(self):
        return shutil.disk_usage(self.root).free / 1e6

    def can_record(self):
        """Keep recordings? False when recording is off or the disk is nearly full."""
        r = self.cfg["recording"]
        if not r.get("enabled", True):
            return False
        if self.free_mb() < r["min_free_mb"]:
            log.warning("disk below %d MB free: recordings are not kept", r["min_free_mb"])
            return False
        return True

    def session_stem(self, sid, when=None):
        """YYYYMMDD_HHMMSS_<sid>: the recording's name, matching the analytics sid."""
        return f"{datetime.fromtimestamp(when) if when else datetime.now():%Y%m%d_%H%M%S}_{sid}"

    def file_session(self, wav, stem):
        """Compress a finished session WAV into sessions/YYYYMMDD/<stem>.<format> and trim
        the folder to sessions_max_mb. Returns the final path."""
        day = self.sessions / stem[:8]
        day.mkdir(parents=True, exist_ok=True)
        dst = encode(wav, day, stem, self.cfg["recording"].get("format", "opus"))
        self.trim()
        return dst

    def finish_recording(self, rec, wav, stem, start_s=None, end_s=None, keep=True,
                         before_filing=None):
        """Run in the background when a session ends: stop arecord, cut off the part before
        the press (start_s) and the handset lying on the cradle (after end_s), hand the cut
        WAV to before_filing (the murmur ingest), then compress it into sessions/.
        keep False: the audio is deleted. Returns the filed path or None."""
        wav = Path(wav)
        try:
            if rec is not None:
                rec.stop()
            if not keep or not wav.exists():
                return None
            cut = wav.with_name(f"{wav.stem}_cut.wav")
            trim = ["trim", f"{start_s or 0:.3f}"] + ([f"={end_s:.3f}"] if end_s else [])
            try:
                subprocess.run(["sox", "-V1", str(wav), str(cut), *trim], check=True,
                               capture_output=True, timeout=300)
                wav.unlink(missing_ok=True)
                wav = cut
            except (OSError, subprocess.SubprocessError) as e:
                log.warning("recording not trimmed: %s", e)
            if before_filing:
                before_filing(wav)
            dst = self.file_session(wav, stem)
            log.info("recording filed: %s", dst.name)
            return dst
        except Exception:
            log.exception("filing the recording failed")
            return None
        finally:
            for p in (wav, wav.with_name(f"{wav.stem}_cut.wav")):
                if p.parent == self.tmp:
                    p.unlink(missing_ok=True)

    def trim(self):
        """Over sessions_max_mb: delete the oldest recordings first."""
        limit = self.cfg["recording"]["sessions_max_mb"] * 1e6
        files = sorted((p for p in self.sessions.rglob("*") if p.suffix in AUDIO_EXT),
                       key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        while files and total > limit:
            p = files.pop(0)
            total -= p.stat().st_size
            p.unlink(missing_ok=True)
