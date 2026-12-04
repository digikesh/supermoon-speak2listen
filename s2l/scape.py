"""The live scape: a generative engine for the open line, after the AHG booth's engine.

Nothing here is a fixed loop. Like AHG's engine it is built from:

- core layers that never stop:
    bed     the keeper's hiss/hum beds, three loops of different lengths at random offsets,
            with a slow breathing level (two LFOs, ~13 s and ~47 s)
    drone   one root's four partials, EACH looping on its own length (17/23/29/37 s, after
            Eno's Music for Airports), so they meet in ever-changing combinations. Every few
            minutes the root moves (D -> G -> A ...), crossfading over ~12 s
    crackle rare, soft crackle bursts on the line
- sections: one guest at a time comes in, holds 45-100 s, fades, then a gap of quiet line,
  then another guest (never the same twice running):
    notes     far Dorian notes swelling up
    wild      snapping twigs, muffled crows
    creature  low growls from somewhere far off (with a twig now and then)
    line      an exchange relay clicking (v3: the synthetic crosstalk murmur is gone;
              the real murmur of past callers is its own mixer layer, s2l/murmur.py)
- a scheduler: each event family fires at random intervals, sample-accurate inside the
  block, choosing a variant it has not just played.

The sounds themselves are pre-rendered (s2l/synth.py BANK, reverb baked in) into
<assets>/mix/scape/ with manifest.json by s2l/soundscape.py; this engine only arranges them.
"""
import json
import math
from pathlib import Path

import numpy as np

RATE = 24000

# family -> [(kind, min gap s, max gap s, burst (how many, spread s))]
FAMILIES = {
    "notes": [("note", 7, 15, (1, 0))],
    "wild": [("twig", 4, 12, (3, 1.5)), ("crow", 12, 28, (1, 0))],
    "creature": [("growl", 12, 28, (1, 0)), ("twig", 15, 35, (2, 1.0))],
    "line": [("relay", 25, 50, (1, 0))],
}
CORE = [("crackle", 8, 22, (1, 0))]


class _Loop:
    def __init__(self, data, rng):
        self.data = data
        self.pos = int(rng.integers(0, len(data)))

    def render(self, n):
        idx = (self.pos + np.arange(n)) % len(self.data)
        self.pos = (self.pos + n) % len(self.data)
        return self.data[idx]


class Scape:
    def __init__(self, bank, seed=None, hold=(45, 100), gap=(8, 25), first_gap=6.0,
                 move=(150, 300), xfade=12.0):
        """bank: {"bed": [arrays], "drone_<root>": [arrays], "<kind>": [arrays], ...}"""
        self.rng = np.random.default_rng(seed)
        self.t = 0                                  # samples rendered so far
        self.beds = [_Loop(b, self.rng) for b in bank.get("bed", [])]
        self.roots = {k[6:]: [_Loop(x, self.rng) for x in v]
                      for k, v in bank.items() if k.startswith("drone_") and v}
        self.root = "D" if "D" in self.roots else (next(iter(self.roots), None))
        self.old_root, self.mix = None, 1.0         # crossfade old -> new root
        self.xfade = xfade
        self.move = move
        self.next_move = self._s(self.rng.uniform(*move))
        self.kinds = {k: v for k, v in bank.items()
                      if not k.startswith("drone_") and k != "bed" and v}
        self.events = []                            # [data, pos (<0 = starts later), gain]
        self.last = {}                              # kind -> last variant index
        self.hold, self.gap = hold, gap
        self.guest, self.last_guest = None, None
        self.until = self._s(first_gap)
        self.next = {}                              # kind -> next fire sample
        self.log = []                               # (t s, what) for tests / the monitor
        self._sched(CORE)
        self.breath = [(13.0, 0.18, self.rng.uniform(0, 6)), (47.0, 0.22, self.rng.uniform(0, 6))]

    @staticmethod
    def _s(seconds):
        return int(seconds * RATE)

    # ---------- scheduling ----------
    def _sched(self, specs, soon=False):
        for kind, lo, hi, _ in specs:
            if kind in self.kinds:
                wait = self.rng.uniform(1.0, 4.0) if soon else self.rng.uniform(lo, hi)
                self.next[kind] = self.t + self._s(wait)

    def _pick(self, kind):
        vs = self.kinds[kind]
        i = int(self.rng.integers(0, len(vs)))
        if len(vs) > 1 and i == self.last.get(kind):
            i = (i + 1 + int(self.rng.integers(0, len(vs) - 1))) % len(vs)
        self.last[kind] = i
        return vs[i]

    def _fire(self, kind, at, burst):
        count, spread = burst
        k = 1 if count <= 1 else int(self.rng.integers(1, count + 1))
        delay = at - self.t
        for j in range(k):
            if j:
                delay += self._s(self.rng.uniform(0.15, spread))
            gain = self.rng.uniform(0.55, 1.0)
            self.events.append([self._pick(kind), -delay, gain])
        self.log.append((round(at / RATE, 2), kind))

    def _tick_sections(self, end):
        if end < self.until:
            return
        if self.guest:                       # guest leaves: a gap of just the line
            for kind, *_ in FAMILIES[self.guest]:
                self.next.pop(kind, None)
            self.log.append((round(self.t / RATE, 2), f"-{self.guest}"))
            self.last_guest, self.guest = self.guest, None
            self.until = self.t + self._s(self.rng.uniform(*self.gap))
            return
        pool = [g for g in FAMILIES if any(k in self.kinds for k, *_ in FAMILIES[g])]
        if len(pool) > 1 and self.last_guest in pool:
            pool.remove(self.last_guest)
        if not pool:
            self.until = self.t + self._s(10)
            return
        self.guest = pool[int(self.rng.integers(0, len(pool)))]
        self.log.append((round(self.t / RATE, 2), f"+{self.guest}"))
        self.until = self.t + self._s(self.rng.uniform(*self.hold))
        self._sched(FAMILIES[self.guest], soon=True)

    # ---------- rendering ----------
    def render(self, n):
        end = self.t + n
        self._tick_sections(end)
        specs = CORE + (FAMILIES[self.guest] if self.guest else [])
        for kind, lo, hi, burst in specs:
            nxt = self.next.get(kind)
            if nxt is not None and nxt < end:
                self._fire(kind, max(nxt, self.t), burst)
                self.next[kind] = nxt + self._s(self.rng.uniform(lo, hi))
        if self.roots and end >= self.next_move and len(self.roots) > 1:
            others = [r for r in self.roots if r != self.root]
            self.old_root, self.root = self.root, others[int(self.rng.integers(0, len(others)))]
            self.mix = 0.0
            self.next_move = end + self._s(self.rng.uniform(*self.move))
            self.log.append((round(self.t / RATE, 2), f"root {self.root}"))

        out = np.zeros(n, dtype=np.float32)
        tt = (self.t + np.arange(n)) / RATE
        breath = np.ones(n, dtype=np.float32)
        for per, depth, ph in self.breath:
            breath *= 1 + depth * np.sin(2 * np.pi * tt / per + ph)
        for b in self.beds:
            out += b.render(n) * breath
        if self.root:
            m0 = self.mix
            if self.old_root is not None:
                self.mix = min(1.0, self.mix + n / (self.xfade * RATE))
            ramp = np.linspace(m0, self.mix, n, dtype=np.float32)
            # equal-power crossfade between the old and the new root
            for lp in self.roots[self.root]:
                out += lp.render(n) * np.sin(ramp * math.pi / 2)
            if self.old_root is not None:
                for lp in self.roots[self.old_root]:
                    out += lp.render(n) * np.cos(ramp * math.pi / 2)
                if self.mix >= 1.0:
                    self.old_root = None
        keep = []
        for ev in self.events:
            data, pos, gain = ev
            if pos < 0:                        # starts inside this block (or later)
                start = -pos
                if start >= n:
                    ev[1] = pos + n
                    keep.append(ev)
                    continue
                seg = data[:n - start]
                out[start:start + len(seg)] += seg * gain
                ev[1] = len(seg)
            else:
                seg = data[pos:pos + n]
                out[:len(seg)] += seg * gain
                ev[1] = pos + len(seg)
            if ev[1] < len(data):
                keep.append(ev)
        self.events = keep
        self.t = end
        return out


def load_bank(manifest, load):
    """manifest.json ({kind: [file, ...]}) -> {kind: [float32 arrays]} via load(path)."""
    manifest = Path(manifest)
    spec = json.loads(manifest.read_text())
    return {k: [load(manifest.parent / f) for f in files] for k, files in spec.items()}
