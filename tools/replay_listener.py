"""Replay recorded sessions through the listener (brief section 4.6).

    python3 tools/replay_listener.py session.wav [more.wav ...] [--marks-dir DIR]
                                    [--config config.toml] [--seed 1] [--quiet]

Each recording runs through three variants: slow lane only, fast plus slow, and random
replies with the same count and spacing. Every reply is printed with its timing and cues,
and so is every pause where the filler veto fired, so they can be checked by ear.

Scoring: put the moments where a reply would have felt right in `<name>.txt` next to the
recording (or in --marks-dir): one time in seconds per line, or an Audacity label export
(the first column is used). A reply counts as a hit when it lands from 0.2 s before to
1.5 s after an unclaimed mark; otherwise it is a false alarm. Ship the fast lane only if
"fast" beats "slow" over 10 to 20 sessions.

Speech detection is Silero (models/silero_vad.onnx); without it a plain level threshold
stands in, which is fine for checking the tool but not for judging the lanes.
"""
import argparse
import random
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from s2l import speech  # noqa: E402
from s2l.listener import Listener  # noqa: E402

RATE, CHUNK = 16000, 512
CHUNK_S = CHUNK / RATE
PLAY_S = 0.7                          # roughly how long a line plays
HIT = (-0.2, 1.5)
LINES = {n: ["1"] for n in ("mmhmm", "uhhuh", "mm", "yeah", "right", "i_see", "oh", "go_on",
                            "keep_going", "and_then", "mm_go_on", "yeah_go_on")}


def load(path):
    """Mono float32 at 16 kHz."""
    try:
        with wave.open(str(path), "rb") as w:
            assert w.getsampwidth() == 2
            rate, ch = w.getframerate(), w.getnchannels()
            x = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32)
        x = x.reshape(-1, ch).mean(axis=1) / 32768.0
        if rate != RATE:
            n = int(len(x) * RATE / rate)
            x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
        return x.astype(np.float32)
    except (wave.Error, AssertionError, EOFError):
        raw = subprocess.run(["sox", "-V1", str(path), "-t", "raw", "-e", "float", "-b", "32",
                              "-c", "1", "-r", str(RATE), "-"], check=True,
                             capture_output=True).stdout
        return np.frombuffer(raw, "<f4").copy()


def probabilities(x):
    sess = speech._session()
    chunks = [x[i:i + CHUNK] for i in range(0, len(x) - CHUNK + 1, CHUNK)]
    if sess is None:
        print("(Silero unavailable: using a -40 dBFS level threshold)")
        return [0.9 if 10 * np.log10(np.mean(c * c) + 1e-12) > -40 else 0.0 for c in chunks]
    state = np.zeros((2, 1, 128), np.float32)
    ctx = np.zeros(speech.CONTEXT, np.float32)
    sr = np.array(RATE, np.int64)
    out = []
    for c in chunks:
        p, state = sess.run(None, {"input": np.concatenate([ctx, c])[None, :],
                                   "state": state, "sr": sr})
        out.append(float(p[0][0]))
        ctx = c[-speech.CONTEXT:]
    return out


def run(x, probs, cfg, fast, seed):
    c = {**cfg, "listener": {**cfg.get("listener", {}), "fast_lane": fast}}
    lis = Listener(c, LINES, rng=random.Random(seed))
    replies, fillers, gap_seen = [], [], None
    for i, p in enumerate(probs):
        t = (i + 1) * CHUNK_S
        lis.chunk(t, p, x[i * CHUNK:(i + 1) * CHUNK])
        if lis.gap is not None and lis.gap is not gap_seen:
            gap_seen = lis.gap
            if gap_seen["filler"]:
                fillers.append(gap_seen["t_end"])
        r = lis.tick(t)
        if r is not None:
            replies.append((t, r))
            lis.played(r, t, t + PLAY_S)
    return replies, fillers


def random_like(probs, n, spacing, seed):
    """n reply times at random quiet chunks, at least `spacing` apart."""
    rng = random.Random(seed)
    quiet = [(i + 1) * CHUNK_S for i, p in enumerate(probs) if p < 0.5]
    out = []
    for _ in range(2000):
        if len(out) >= n or not quiet:
            break
        t = rng.choice(quiet)
        if all(abs(t - u) >= spacing + PLAY_S for u in out):
            out.append(t)
    return sorted(out)


def score(times, marks):
    left, hits = list(marks), 0
    for t in times:
        m = next((m for m in left if HIT[0] <= t - m <= HIT[1]), None)
        if m is not None:
            left.remove(m)
            hits += 1
    return hits, len(times) - hits


def read_marks(path):
    if not path.exists():
        return None
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(float(line.split()[0]))
        except (ValueError, IndexError):
            pass
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("wavs", nargs="+")
    ap.add_argument("--marks-dir")
    ap.add_argument("--config")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--quiet", action="store_true", help="totals only")
    a = ap.parse_args()
    cfg = {}
    if a.config:
        from s2l import config
        cfg = config.load(a.config)
    spacing = float(cfg.get("listener", {}).get("min_spacing_s", 4.0))
    totals = {"slow": [0, 0, 0], "fast": [0, 0, 0], "random": [0, 0, 0]}   # hits, false, marks
    for wav in map(Path, a.wavs):
        x = load(wav)
        probs = probabilities(x)
        marks = read_marks((Path(a.marks_dir) if a.marks_dir else wav.parent) / f"{wav.stem}.txt")
        print(f"\n== {wav.name}: {len(x) / RATE:.1f} s, marks: "
              f"{'none' if marks is None else len(marks)}")
        slow, _ = run(x, probs, cfg, False, a.seed)
        fast, fillers = run(x, probs, cfg, True, a.seed)
        rnd = random_like(probs, len(slow), spacing, a.seed)
        for name, rs in (("slow", slow), ("fast", fast)):
            if not a.quiet:
                print(f"-- {name}")
                for t, r in rs:
                    print(f"  {t:7.2f}  #{r.stage} {r.lane:7s} {r.kind:13s} {r.line:11s} "
                          f"gap {r.gap_s:.2f} wait {r.wait_s:.2f} p {r.median_pause_s:.2f} "
                          f"move {r.cues.get('pitch_move_st', 0):+.1f} "
                          f"low {r.cues.get('low_pitch_ms', 0):.0f} "
                          f"loud {r.cues.get('loud_z', 0):+.1f}")
        if not a.quiet and fillers:
            print("-- filler veto at: " + ", ".join(f"{t:.2f}" for t in fillers))
        if marks is not None:
            for name, times in (("slow", [t for t, _ in slow]), ("fast", [t for t, _ in fast]),
                                ("random", rnd)):
                h, f = score(times, marks)
                totals[name][0] += h
                totals[name][1] += f
                totals[name][2] += len(marks)
                print(f"  {name:6s} hits {h:3d}  false alarms {f:3d}  of {len(marks)} marks")
    if any(v[2] for v in totals.values()):
        print("\n== total")
        for name, (h, f, m) in totals.items():
            prec = h / (h + f) if h + f else 0.0
            print(f"  {name:6s} hits {h:4d}  false alarms {f:4d}  marks {m:4d}  "
                  f"precision {prec:.2f}")


if __name__ == "__main__":
    main()
