"""Message storage and selection.

Power-cut safety: everything is written to tmp/, fsynced, then os.replace()d into place,
then the directory is fsynced. A message exists whole or not at all. tmp/ is cleared at
start-up (an interrupted take was never sent, so deleting it is the rule anyway).
"""
import json
import logging
import os
import secrets
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("s2l.store")

# stored audio may be any of these (messages: Ogg Vorbis, raw takes: Opus, seeds: WAV)
AUDIO_EXT = (".wav", ".ogg", ".opus", ".flac")


def audio_files(d):
    return [p for p in Path(d).iterdir() if p.suffix in AUDIO_EXT] if Path(d).exists() else []


def encode(src, dst_dir, stem, fmt):
    """Compress src into dst_dir/<stem>.<fmt> (written to a temp name, fsynced, renamed).
    fmt: "ogg" (Vorbis via sox), "opus" (via ffmpeg), "flac" (sox) or "wav" (no
    compression). Any encoder failure keeps the WAV, so a message is never lost.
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
    SUBDIRS = ("messages", "raw", "seeds", "tmp", "state", "removed", "assets")

    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg["paths"]["data_dir"])
        for s in self.SUBDIRS:
            (self.root / s).mkdir(parents=True, exist_ok=True)
        self.plays_path = self.root / "state" / "plays.json"
        self.plays = self._load_plays()

    def __getattr__(self, name):
        if name in self.SUBDIRS:
            return self.root / name
        raise AttributeError(name)

    # ---- housekeeping ----
    def clean_tmp(self):
        n = 0
        for p in self.tmp.iterdir():
            if p.is_file():
                p.unlink(missing_ok=True)
                n += 1
        for p in self.state.glob("*.tmp"):
            p.unlink(missing_ok=True)
        if n:
            log.info("cleared %d leftover tmp files (unsent takes are discarded)", n)

    def free_mb(self):
        return shutil.disk_usage(self.root).free / 1e6

    def _load_plays(self):
        try:
            return json.loads(self.plays_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_plays(self):
        atomic_write_text(self.plays_path, json.dumps(self.plays, indent=0, sort_keys=True))

    def new_take_path(self):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return self.tmp / f"{stamp}-{secrets.token_hex(3)}.wav"

    # ---- adding ----
    def can_store(self):
        s = self.cfg["storage"]
        if self.free_mb() < s["min_free_mb"]:
            log.warning("disk below %d MB free: not storing new messages", s["min_free_mb"])
            return False
        if len(audio_files(self.messages)) >= s["max_messages"]:
            log.warning("max_messages (%d) reached: not storing new messages", s["max_messages"])
            return False
        return True

    def add(self, processed, raw=None):
        """Move a processed take (and its raw) into the pool. Returns the message id."""
        st = self.cfg["storage"]
        mid = Path(raw or processed).stem
        encode(processed, self.messages, mid, st.get("message_format", "ogg"))
        if raw and Path(raw).exists():
            if st.get("keep_raw", True):
                encode(raw, self.raw, mid, st.get("raw_format", "opus"))
                self._trim_raw()
            else:
                Path(raw).unlink(missing_ok=True)
        log.info("stored message %s", mid)
        return mid

    def _trim_raw(self):
        limit = self.cfg["storage"]["raw_max_mb"] * 1e6
        files = sorted(audio_files(self.raw), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        while files and total > limit:
            p = files.pop(0)
            total -= p.stat().st_size
            p.unlink(missing_ok=True)

    # ---- pool & selection ----
    def pool(self):
        items = []
        for d, kind in ((self.messages, "message"), (self.seeds, "seed")):
            for p in audio_files(d):
                items.append({"id": p.stem, "path": p, "kind": kind,
                              "mtime": p.stat().st_mtime})
        return items

    def choose(self, rng, exclude_ids=(), fresh_exclude_s=900, recent_exclude=3, now=None):
        """Weighted random pick: weight = 1/(1+plays). Excludes this call's own and
        already-heard messages, messages younger than fresh_exclude_s and the
        recent_exclude newest visitor messages (so the next person in line doesn't
        hear the person beside them). Seeds are never excluded for freshness."""
        now = time.time() if now is None else now
        items = [i for i in self.pool() if i["id"] not in set(exclude_ids)]
        msgs = sorted((i for i in items if i["kind"] == "message"),
                      key=lambda i: i["mtime"], reverse=True)
        newest = {i["id"] for i in msgs[:recent_exclude]}
        eligible = [i for i in items if i["kind"] == "seed"
                    or (i["id"] not in newest and now - i["mtime"] >= fresh_exclude_s)]
        if not eligible:
            return None
        weights = [1.0 / (1 + self.plays.get(i["id"], 0)) for i in eligible]
        return rng.choices(eligible, weights=weights, k=1)[0]

    def mark_played(self, mid):
        self.plays[mid] = self.plays.get(mid, 0) + 1
        try:
            self._save_plays()
        except OSError as e:
            log.warning("could not save play counts: %s", e)

    # ---- admin ----
    def remove(self, mid):
        moved = False
        for d in (self.messages, self.seeds, self.raw):
            for p in audio_files(d):
                if p.stem != mid:
                    continue
                dst = self.removed / (f"{mid}.raw{p.suffix}" if d == self.raw else p.name)
                os.replace(p, dst)
                moved = True
        _fsync_dir(self.removed)
        return moved
