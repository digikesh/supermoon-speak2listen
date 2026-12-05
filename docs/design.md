# Speak to Listen v3: software and wiring design

**Status:** v3, updated 5 December 2026 (sections 8-11 are new). **This booth's live settings:**
[`deploy/pi_config.toml`](../deploy/pi_config.toml). **Source of truth for the concept:** the v3 brief,
`Documents\Projects\20261123 Supermoon Phone Booth\01_Docs\20261204_v3_brief.md`. This page
is the short "how the code does it" companion. v0.2's design (notes and strangers' replies)
stays readable at the git tag `v0.2`.

---

## 1. What the booth does

A visitor lifts the handset. After 1.5 s of quiet they hear that the call is recorded (no
soundscape under it), then the soundscape opens and Kesh's own plain voice gives the intro.
They press and release the yellow pedal and talk. A choir of voices in unison answers in
their pauses ("mm-hmm", "go on"), never mid-sentence, more and more quietly, while the light
behind the phone fades with it. From the third reply their own voice starts to come back,
faint, late and falling away into a dark space; from the fourth, the blurred murmur of
earlier callers joins it. When the light goes out after the fourth reply, the echo and the
murmur rise to full: they are talking to themselves. Nothing says it is over. They hang up
(pedal held 10 s with no close speech) and the light comes back.

The booth runs **4 replies** (`deploy/pi_config.toml`). The code defaults in `s2l/config.py`
still describe the original 8-reply version, and the tests use those defaults.

## 2. States (s2l/engine.py)

| State | Earpiece | Light | Leaves when |
|---|---|---|---|
| IDLE | soundscape resting | max | handset lifted |
| CONSENT | `consent_delay_s` (1.5 s) of quiet, then "This call is recorded..." (plain voice, no soundscape, not skippable; `[flow] consent`) | max | the line ends |
| INTRO | soundscape lead-in (`pickup_lead_s`), then the intro in the session's voice | max | intro ends; a press after `intro_skip_after_s` cuts it |
| WAIT_PRESS | soundscape; the repeat prompt once after `repeat_after_s` | max | press and release (a long hold counts on release); 2 min: PARKED |
| TALKING | the listener's replies at the stage gains; from `[echo] from_stage` the echo creeps in, from `[murmur] from_stage` the murmur (section 8.3) | glides per stage | the stage after the last reply + `final_glide_s`: ECHO_MURMUR; 2 min of no speech: PARKED |
| ECHO_MURMUR | echo rises to full over `[echo] fade_in_s`; murmur rises to full `start_after_echo_s` later | off | hang-up; 2 min of no speech: PARKED |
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
| `analytics.py`, `status.py` | Daily JSONL events, session summary, the status page (read-only, plus optional test buttons, section 10). |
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
listener); `tests/test_hook.py` covers `keep_alive` and `reset_max_ms`. The full suite is
about 230 tests and takes under a minute in WSL; for a quick check run only the module you
touched (`python3 -m unittest tests.test_listener`).

---

## 8. Sound design (as of 5 December 2026)

### 8.1 The listener's replies: a choir (`s2l/soundscape.py`)

Built once at start-up from Kesh's recorded lines in `prompts/listener/` (rebuilt only when
a line, the config or the sound code changes; about 35 s on the Pi). Every reply is a crowd
speaking in unison, after the Avatar State: nobody in particular, no single age or gender.

1. **Voice preset** (one per session, `PRESETS`, cents): low -150, mid +50, high +200,
   small +300, blend (-150 and +200 mixed).
2. **The choir** (`CHOIR`): the voice, plus three near-unison copies detuned by +9, -11 and
   +5 cents and 23, 47 and 71 ms late (they read as other people). Under them, a fourth
   below (0.28) and an octave below (0.22); a faint fifth above (0.12). **No octave up.**
3. **Chain:** high-pass 160 Hz, low-pass 3200 Hz (two passes, soft slope), -4 dB at 2.7 kHz
   (where the earpiece is harsh), +3 dB bass, glue compression, a slow light chorus, reverb 62
   with a 1.6 s tail, then fades in their own sox pass.
4. **Level:** `[mix] listener_db` -28 (soft takes -4 dB), then the stage gain on top.

How it got here: the first choir had an octave-up and a fifth-up layer and copies 7-41 ms
apart. Kesh found it shrill. A spectrogram pass (scripts in the session scratchpad, results
in `05_Renders/Audio/20261204_v3_choir_spectrogram_before.png` and `_after.png`) showed the
treble was not the problem: the octave-up layer set the pitch ("go on" read at 269 Hz),
and copies under 40 ms apart comb-filtered into a metallic tone, with a hard 4.2 kHz cut
ringing on top. After the retune "go on" reads at 126 Hz and the 1-2 kHz share fell by half.
If it needs to move again, change `CHOIR` and `PRESETS` and listen on the handset, not on
laptop speakers: the earpiece drops everything under about 300 Hz.

### 8.2 The prompts

Consent, intro and repeat are Kesh's own plain voice, the same file in every voice folder.
Intro and repeat get a light reverb (12); consent gets none. There is no chime: the 1.5 s of
quiet after the pickup, then consent with no soundscape, is the "it has started" signal.

### 8.3 The echo and the murmur: a slow transformation

`s2l/echo.py`, run inside the mixer process on the live mic:

    mic -> band-pass 300-3000 -> speech gate (gate_db) -> suppressor -> 400 ms delay
        -> gain ramp -> the void (FFT convolution) -> ceiling (max_db) -> earpiece

- **The void** (`void_ir`): one fixed impulse response with five diffuse repeats at 0, 0.62,
  1.38, 2.3 and 3.4 s (-3, -8, -13, -19, -26 dB). Each repeat is wider (50 to 400 ms) and
  darker (2.6 kHz down to 700 Hz) than the last, over a long dark tail (RT60 3.6 s). Only a
  trace of the plain voice stays (`void_dry_db` -14). Uniformly partitioned FFT convolution,
  1024-sample blocks (their 43 ms latency comes off the delay line), about 10-20 % of one Pi
  core. Feed-forward: no feedback inside it. `[echo] void = false` gives the plain copy back.
- **Safety:** the echo runs only once `coupling_db` has been measured and the loop through
  the air stays at or under -`loop_margin_db`. A watchdog on the plain (pre-void) copy mutes
  it for 5 s if it stays loud with nobody speaking; three trips and it is off for the call.
- **The timeline** (engine, `_stage_levels`), with this booth's 4 replies:

| When | Light | Echo | Murmur |
|---|---|---|---|
| Replies 1-2 | 100 % -> 75 % -> 45 % | off | off |
| Reply 3 (`[echo] from_stage`) | 15 % | on, -20 dB, 6 s ramp | off |
| Reply 4 (`[murmur] from_stage`) | off | -11 dB | starts, -12 dB under its level |
| Light out (ECHO_MURMUR) | off | full over `fade_in_s` (8 s) | full `start_after_echo_s` (25 s) later, over 40 s |

  `stage_db` can be a list (one entry per stage from `from_stage`, the last holds) or one
  number. `from_stage = 0` restores the old "everything after the last reply" ending.
- **The murmur** (`s2l/murmur.py`): after each kept call, at nice 19, the recording is cut
  into 2-6 s fragments (checked with faster-whisper), and beds of 3-5 overlapping, low-passed,
  pitch-blurred voices are built. It plays only once 3 sessions are past the 15-minute
  hold-back. Short calls count (`min_session_speech_s` 8). The pool fills by itself; it was
  deliberately not seeded.

### 8.4 Bug fixed on 4 December: the echo was silent after every restart

The mixer made the echo layer only when the first mic audio arrived, but the engine sends
"fade the echo in" just before that. The gain was dropped and the echo stayed at zero, on
the first ending after each restart. `Mixer._ensure_echo()` now makes it on any echo call
(`tests/test_mixer_synth.py::test_echo_gain_before_the_mic_pipe_is_kept`).

## 9. This booth's tuning (`deploy/pi_config.toml`)

Measured on the booth on 4 December with the KT USB Audio adapter, mic capture 100 %.

| Setting | Value | Why |
|---|---|---|
| `[hook] close_db` | -50 | Speech at the handset measured -50 to -35 dB (band-passed), floor about -58. The -38 default missed most speech, so the echo gate stayed shut. |
| `[echo] coupling_db` | -30 | `s2l-levels echo-test` read -36.3 dB with the handset on the shelf; +6 dB margin for worse positions. **Re-measure in the worst positions before the show.** |
| `[echo] speech_ref_db` | -42 | Ordinary speech on this mic, so the echo's gain is right for it. |
| `[echo] gate_db` | -50 | Opens on speech, stays shut on the line's noise. |
| `[echo] level_db`, `max_db` | -29, -22 | Soft: Kesh found -24 too loud once it worked. |
| `[echo] fade_in_s` | 8 | The final rise when the light goes out. |
| `[listener] stage_gains_db` | 0, 0, -9, -20 | 4 replies: two full, one fading, one very low, then none. |
| `[listener] fade_from_stage` | 3 | Replies 3-4 use only soft plain "mm" takes. |
| `[listener] stage_dwell_s`, `dwell_from_stage` | 30, 3 | From reply 3, 30 s of talk with no reply uses one up (non-stop talkers still reach the end). |
| `[leds] stage_levels` | 1.0, 0.75, 0.45, 0.15, 0.0 | The light after replies 1-4, then off. |
| `[mix] ambience_trim_db` | -2 | The soundscape about 20 % quieter. |
| `[murmur] level_db`, `start_after_echo_s`, `fade_in_s` | -44, 25, 40 | Very low, and only once they have been in the echo a while. |
| `[status] controls` | true | Test buttons on. **Set false for the show.** |

Change a value on the Pi with `nano ~/speak2listen-data/config.toml` and
`sudo systemctl restart speak2listen`, then copy the file back to `deploy/pi_config.toml`.

LEDs (`s2l-leds`): 28 WS2812B-compatible LEDs, GRB, colour (255, 90, 15), brightness cap
0.235. 5 V to pin 2 or 4, GND to pin 6, data to pin 12 (GPIO18).

## 10. Test tools

- **Status page test buttons** (`[status] controls = true`), at `http://<pi>:8080/`: Pick
  up, Skip to talking, Reply now, Stage 0-4, Ending, Murmur now, Hang up. Stage, Reply and
  Ending start a call and skip ahead if needed; Stage n means "n replies used" and sets the
  light, echo and murmur to match. Calls started this way are logged with `via = test`.
  The pedal still works: holding it 10 s hangs up.
- **Laptop mode:** `python3 -m s2l --keys --config scripts/laptop.toml` in WSL uses the real
  laptop mic and speakers (WSLg PulseAudio). Keys: u lift, t press, h pedal down, q quit, each
  followed by Enter. `scripts/laptop.toml` holds levels for a laptop mic.
- **`s2l-levels`** on the Pi: `test` (speech level and verdict), `close-test` (sets
  `close_db`), `echo-test` (plays a 4 s hiss in the earpiece and reports `coupling_db`). Each
  stops the booth service while it runs and starts it again after.

## 11. Before the show, and when something is wrong

**Checklist:**
1. `s2l-levels echo-test` with the handset face-down on the shelf, at an ear, and with the
   earpiece against the mouthpiece. Put the worst (highest) reading plus 3-6 dB in
   `[echo] coupling_db`.
2. Set `[status] controls = false`, restart, and copy the config back to the repo.
3. Lift the handset and walk one real call to the end: consent after a short quiet, intro,
   press, replies in the pauses only, the light down, the echo creeping in from reply 3,
   then the full echo in the dark. Check the status page shows no errors in the log.

**Troubleshooting:**

| Symptom | Look at | Usual cause |
|---|---|---|
| No echo at all | `journalctl -u speak2listen` for "echo stays off" | `coupling_db` not set, or the loop gain too high. |
| Echo very faint or choppy | `s2l-levels test`, `close_db` / `gate_db` | The mic is quieter than the gate: lower both to about 8 dB under the speech level. |
| Echo squeals | the log for `echo_guard` | Coupling higher than measured: re-run `echo-test`, raise `coupling_db`. |
| No murmur | the status page "Murmur pool" | Fewer than 3 sessions past the 15-minute hold-back, or calls under 8 s of speech. |
| Call hangs up by itself | the log for `hook: hold`, `hook: hangup` | The pedal is held: a hand on it for 10 s with no speech is a hang-up. |
| Replies sound wrong after a code change | the log for "soundscape built" | The voices rebuild at start-up; wait about 35 s after a restart. |
| `cortext-00.local` not found | the router or a screen on the Pi | The Pi is off or off the network (mDNS). Use its IP from the router. |
