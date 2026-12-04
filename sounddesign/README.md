# Speak to Listen: sound design

Every non-voice sound for the booth, synthesised from code, so that it sits between Kesh's
recorded prompts like part of one dark, quiet room.

The world is **an old telephone line left open**: hiss (comfort noise), crackle, crosstalk
from other lines, a beating D4 carrier hum, a slow sweep drone, and the mechanism (a bakelite
hook, a metal lever and an exchange relay). The few notes are a soft, detuned "far tone" in
**D Dorian**, leaning Aeolian (B flat only for loss). Harmony is open fifths and sus2 only,
with no thirds. Nothing rises to celebrate.

Most cues have two takes:
- **A, the line**: plain telephone-line texture.
- **B, the keeper**: the void as an old, patient keeper of messages. Darker static that
  breathes, more crackle, a low breath swell, wow and flutter on every tone.

Each cue keeps its identity between 300 and 3400 Hz. There are no telephone signalling
tones (425 Hz, 350+440, 480+620, ringback).

| File | What it is |
|---|---|
| `soundbook.html` | The playable page, also published as a private Artifact: the hook, a whole call with Kesh's voice, every cue with sliders and A/B takes, the open line with layers and presets, JSON export. |
| `prompts/` | Copies of Kesh's processed prompts (intro, outro, hold_hint; 24 kHz mono). The page uses them in the whole call. |
| `cues.json` | Page defaults: every cue as resolved synth voices, plus the other A/B take. The renderer's default input. |
| `render_sounds.py` | Python 3 renderer, standard library only: JSON to mono 16-bit WAV (24 kHz by default). |
| `export_cues.js` | Regenerates `cues.json` from the engine inside `soundbook.html` (`node export_cues.js`). |
| `wav/` | Rendered cues. `paddle_*_1..4.wav` are varied takes to rotate through. `wav/alt/` holds the other A/B take of each cue. |

## Render

```sh
python3 render_sounds.py                        # cues.json -> wav/ and wav/alt/
python3 render_sounds.py --json my_tweaks.json  # after "copy JSON" on the page
python3 render_sounds.py --only paddle_down paddle_up --no-alt --out /tmp/x
python3 render_sounds.py --phone --out /tmp/phone    # preview through the handset band
```

## Cues (default take A; B in wav/alt/)

| id | length | in the call |
|---|---|---|
| `lead_in` | 3 s | handset lifted: a relay connects, the line fades in |
| `intro_bed` | 36 s | optional, under the intro, about 20 dB below the voice |
| `speak_now` | 0.55 s | "after the tone": a soft D + A fifth (also the beep at the end of a round) |
| `recording` | 10 s | optional comfort noise while the visitor speaks |
| `paddle_down` | 0.10 s | every press: bakelite thud on G4, metal tick, relay at +9 to 16 ms |
| `paddle_up` | 0.06 s | every release: click, small lifting body, faint spring, relay letting go |
| `hold_hint` | 1.35 s | two soft knocks and a far E before "release the paddle…" |
| `sent` | 1.3 s | two even D pips, then the hiss carries the message away |
| `void_wait` | 6 s | waiting: hum, sweep, crosstalk, a far note (Length sets 4 to 8 s) |
| `success` | 2.2 s | received: a relay, E settles to D over a low fifth (B: a slow nod, G to D) |
| `error` | 2.2 s | lost: the line drops out, F falls to C and stays unresolved |
| `reply_arrives` | 2.5 s | a stranger: a far line connects, crosstalk, a bare fifth |
| `echo` | 1.5 s | only your echo: your own tone returns, darker each time, alone |
| `reply_bed` | 20 s | hiss and hum under a message, so the words stay clear |
| `hang_up` | 0.5 s | the hook's full weight, a relay, the line folding shut (B: 1.9 s, the keeper breathes out) |
| `parked` | 20 s | the line left open for nobody; fades at both ends for looping |

## Levels and wiring

- Kesh's prompts are around -23 dBFS RMS with peaks near -1.5 dBFS. The cues sit under them:
  event cues peak at -14 to -22 dBFS, beds RMS at -45 to -48 dBFS. The hook is the only
  loud sound on purpose (paddle down peaks about -5 dBFS, hang-up about -4 dBFS).
- Current asset names in `s2l/engine.py`: `tone_ready.wav` = `speak_now`, `tone_sent.wav` = `sent`.
  The engine slices `bed.wav` for the lead-in, wait and park; `lead_in`, `void_wait` and
  `parked` can replace or sit on top of that.
- Paddle sounds fire from a GPIO edge: preload them and play through a small ALSA buffer.
  Each peaks within 1 ms and carries most of its energy in the first 30 ms.
