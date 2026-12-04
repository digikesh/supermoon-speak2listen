# Speak to Listen v3: software and wiring design

**Status:** v3, 4 December 2026. **Source of truth:** the v3 brief,
`Documents\Projects61123 Supermoon Phone Booth_Docs61204_v3_brief.md`. This page
is the short "how the code does it" companion. v0.2's design (notes and strangers' replies)
stays readable at the git tag `v0.2`.

---

## 1. What the booth does

A visitor lifts the handset, hears that the call is recorded, then the intro. They press and
release the yellow pedal and talk. A muffled listener answers ("mm-hmm", "go on"), more and
more quietly, while the light behind the phone fades with it. After the eighth reply the
light goes out; their own voice comes back faint and late, and behind it the blurred murmur
of earlier callers. Nothing says it is over. They hang up and the light comes back.

## 2. States (s2l/engine.py)

| State | Earpiece | Light | Leaves when |
|---|---|---|---|
| IDLE | soundscape resting | max | handset lifted |
| CONSENT | "This call is recorded..." (plain voice, not skippable; `[flow] consent`) | max | the line ends |
| INTRO | soundscape lead-in (`pickup_lead_s`), then the intro in the session's voice | max | intro ends; a press after `intro_skip_after_s` cuts it |
| WAIT_PRESS | soundscape; the repeat prompt once after `repeat_after_s` | max | press and release (a long hold counts on release); 2 min: PARKED |
| TALKING | the listener's replies at the stage gains | glides per stage | stage 9 + `final_glide_s`: ECHO_MURMUR; 2 min of no speech: PARKED |
| ECHO_MURMUR | own echo (fades in over 30 s), murmur 10 s later if any beds exist | off | hang-up; 2 min of no speech: PARKED |
| PARKED | soundscape only | back to max over 6 s | press: a fresh session; hang-up: IDLE |
| RESET | everything but the soundscape fades (0.3 s), soundscape rests | back to max over 6 s | at once to IDLE |

- After the start, the pedal only thocks (and is logged as a `pedal` event).
- A crash restart mid-call (`RESUME`) goes to PARKED. Handset up when the service starts is a pickup.
- The session (analytics, recording) ends at the hang-up, or on entering PARKED.
- The engine is one `step(now)` called every 20 ms: hook events, new mic audio, timers.
  Nothing in it sleeps, so the tests drive it with a fake clock.

## 3. Hang-up: a hand on the pedal is not a hang-up (s2l/hook.py)

The hook classifier keeps its v0.2 rules (debounce, pick-up after 80 ms, spam guard, thocks)
and adds the brief's section 2.1:

- HOLD at `hangup_ms` (1.2 s) only marks "the pedal is held".
- HANGUP after `reset_ms` (10 s) down **with no close speech**. The engine calls
  `hook.keep_alive(t)` for every 32 ms chunk of close speech once `close_min_s` (0.3 s) of it
  has run; that restarts the 10 s from `t`.
- Close speech = Silero says speech **and** the 300-3400 Hz level is at least `close_db`
  (`speech.band_db`). Without the speech model, the level test alone.
- `reset_max_ms` (2 min), counted from the real press, hangs up whatever is heard. 0 = off.
- `reset_needs_silence = false`: time only.
- The mic is live from pickup (one `arecord` per session, read with `speech.Tail`).

## 4. Modules

| File | Job |
|---|---|
| `engine.py` | The state machine above. All calls into the mixer, soundscape paths and the murmur job sit in its ADAPTER section. |
| `hook.py` | Switch classifier (pickup / press / hold / hang-up), `keep_alive`, thocks, GPIO and keyboard mock. |
| `listener.py`, `prosody.py` | When to reply and with what (brief section 4). Fed one chunk per 32 ms. |
| `speech.py` | Silero: live `Stream` (one `Chunk(t, prob, x)` per 32 ms), `probabilities()` over a file (murmur), `band_db`, `Tail`. |
| `mixer.py`, `audio.py`, `echo.py` | One always-open output stream: ambience, voices, thocks, echo layer, murmur loop. |
| `soundscape.py`, `scape.py`, `synth.py` | Builds the voices, prompts, thocks and the live soundscape at start-up. |
| `murmur.py` | After each session, in the background at nice 19: cut fragments, rebuild a bed. |
| `leds.py` | The separate LED service and the small client the engine uses. Never raises. |
| `analytics.py`, `status.py` | Daily JSONL events, session summary, the read-only status page. |
| `store.py` | Folders, free-space rule, filing a recording (trim, Opus), size cap. |

## 5. Recording and data

`~/speak2listen-data/`: `sessions/YYYYMMDD/YYYYMMDD_HHMMSS_<sid>.opus`, `analytics/`,
`murmur/`, `assets/`, `tmp/`, `state/`.

At the end of a session, on a background thread: arecord stops; the WAV is cut from the
press to the last close speech + 2 s; if it holds at least `min_session_speech_s` of speech,
`python -m s2l.murmur --config <cfg> ingest <wav> <sid>` runs (nice 19) and adds fragments and
one new bed; then the WAV is compressed to Opus. Under `recording.min_speech_s` of speech,
no press, recording off, or the disk below `min_free_mb`: the audio is deleted, the analytics
kept. Recordings are never played back clearly.

## 6. Wiring

### 6.1 Hook switch to Pi

| Switch leg | Pi 4B physical pin | Signal |
|---|---|---|
| Leg 1 | **Pin 11** | **GPIO17**: input, internal pull-up |
| Leg 2 | **Pin 9** | **GND** |

- **Pull-up:** use the internal one (about 50 kΩ) via `gpiozero.Button(17, pull_up=True)`. No resistor is needed for a run under 30 cm.
  - Pressed (on-hook) reads LOW, released reads HIGH. Verified on the Pi on 20261130: GPIO17 reads through gpiozero/lgpio as `ctxt`.
  - If the run gets long or false triggers show up, add 10 kΩ from GPIO17 to 3V3 (pin 1) and 100 nF from GPIO17 to GND, at the header.
- **Connector:** pins 9 and 11 sit next to each other in the **odd-numbered column**. That's the inner column, away from the board edge. One **2-pin 90° dupont housing** covers both.
  - A 1×2 housing can still slide one pitch along the column (onto 7/9 or 11/13). Put a marker dot on the pin 11 end and check it.
  - A slip onto 7/9 would read GPIO4; onto 11/13 it would short nothing. Neither is harmful, but the phone won't work.
- **Polarity:** the MX switch isn't polarised.
- **Routing (v3.3 rule):** go straight back from the switch pocket, or around the rear end of a peg. **Never above a peg.** Twist the pair loosely. The back is open, so use one deliberate colour pair (for example white and black).
- **Fit:** the MX switch and the tongue nub are confirmed to fit (Kesh, 20261130). No CAD check was done.

### 6.2 LED strip

See the brief, section 7 (WS2812B-type strip on GPIO18, separate `s2l-leds.service`).
The v0.2 white light on GPIO12 is gone.

### 6.3 Audio (unchanged from v0.2)

The Pi 4's 3.5 mm jack is **output only**, so a USB adapter is needed.

**First, identify the handset mic.** This decides everything else.
- **Electret** (most modern handsets and headsets): works with any USB headset adapter, which supplies the bias.
- **Carbon** (old payphones and desk phones): needs about 20 mA of DC bias that no USB adapter supplies. Swap in an electret capsule (about $2).
- **Dynamic:** works, but is quiet. Expect to run the capture level high.

Check: carbon capsules are usually a large disc that rattles slightly when shaken. Electrets are small (6–10 mm) and have 2 wires with a polarity mark.

**Plug type:** count the insulating rings on the plug.

| Rings | Type | Means |
|---|---|---|
| 1 | TS | Speaker only |
| 2 | TRS | Speaker only, or mic only; usually two separate plugs |
| 3 | **TRRS** | Headset: L, R, ground, mic |

For TRRS, the pinout is **CTIA** (sleeve = MIC; Apple and most phones since about 2012) or **OMTP** (ring 2 = MIC; older Nokia).
- Measure with a meter: the speaker reads about 8–150 Ω between its two zones. The mic reads kΩ or open.
- If the mic is on the sleeve, it's CTIA. If it's on ring 2, it's OMTP, and you need a CTIA⇄OMTP swap adapter.
- **A 3-pole TRS plug in a CTIA headset jack shorts the mic to ground.** It records silence.

**What to buy:**
- **TRRS (CTIA) handset:** a USB-A adapter with **one 4-pole headset jack** (C-Media CM108/CM119 class, driverless). Buy by the listing photo: **one jack with a headset icon.** UGREEN sells one-jack and two-jack versions under similar names, so don't buy by part number.
- **Mic and speaker on separate TRS plugs:** **Sabrent AU-MMSA** (CM108, separate mic and headphone jacks).

**Software:**
- The device is set in `[audio]`: `capture_device` and `playback_device`.
- `"auto"` takes the first card whose driver is `USB-Audio` in `/proc/asound/cards`, **by name** (`plughw:CARD=<id>,DEV=0`), never by index, because indexes reorder between boots.
- If the id is a generic one like `Device`, it's still stable with only one USB card attached.
- The service waits, polling every 5 s, until the card appears.

**Levels:**
- `s2l-levels` opens `alsamixer` on the USB card and saves the result with `alsactl store`. `alsa-restore.service` reloads it at boot, before the service starts.
- Start points: mic about 70 %, **Auto Gain Control OFF**, speaker 60–75 %.
- `s2l-levels test` records 5 s and reports the speech level, peak, noise floor and threshold with a verdict (clipping / quiet / noisy / fine), then plays back the processed take.

## 7. Testing

```bash
python3 -m unittest                 # everything, no hardware (WSL is fine)
python3 -m s2l --mock               # whole flow on a laptop: u lift, t press, s talk on/off,
                                    # h pedal down (10 s = hang-up), q quit
```

`tests/test_engine.py` walks the whole flow with a fake clock (and once with the real
listener); `tests/test_hook.py` covers `keep_alive` and `reset_max_ms`.
