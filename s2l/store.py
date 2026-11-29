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
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("s2l.store")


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
        if sum(1 for _ in self.messages.glob("*.wav")) >= s["max_messages"]:
            log.warning("max_messages (%d) reached: not storing new messages", s["max_messages"])
            return False
        return True

    def add(self, processed, raw=None):
        """Move a processed take (and its raw) into the pool. Returns the message id."""
        mid = Path(raw or processed).stem
        atomic_move(processed, self.messages / f"{mid}.wav")
        if raw and Path(raw).exists():
            atomic_move(raw, self.raw / f"{mid}.wav")
            self._trim_raw()
        log.info("stored message %s", mid)
        return mid

    def _trim_raw(self):
        limit = self.cfg["storage"]["raw_max_mb"] * 1e6
        files = sorted(self.raw.glob("*.wav"), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        while files and total > limit:
            p = files.pop(0)
            total -= p.stat().st_size
            p.unlink(missing_ok=True)

    # ---- pool & selection ----
    def pool(self):
        items = []
        for d, kind in ((self.messages, "message"), (self.seeds, "seed")):
            for p in d.glob("*.wav"):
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
            p = d / f"{mid}.wav"
            if p.exists():
                dst = self.removed / (f"{mid}.raw.wav" if d == self.raw else f"{mid}.wav")
                os.replace(p, dst)
                moved = True
        _fsync_dir(self.removed)
        return moved
