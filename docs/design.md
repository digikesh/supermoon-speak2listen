# Speak to Listen: software and wiring design

**Status:** v0.1, 20261130. Built and installed ahead of Kesh's approval, at his request (he said "build what has to be done"). Every decision that is Kesh's is a config value with a proposed default (§11). Nothing here is final until he confirms it. The review findings and how they were resolved are in §12.

**Source of truth for concept and flow:** `Documents\Projects\20261123 Supermoon Phone Booth\01_Docs\Speak_to_Listen_Handoff_20261129.md` (§3 flow, §6 open decisions). Lessons from the earlier AHG-SWF-2026 booth, which was used as a reference only and never edited, are in §6.

---

## 1. Scope

| In | Out |
|---|---|
| Handset (mic and speaker) through a USB audio adapter | Dial, knob, any other control |
| One hook switch (Cherry MX) on GPIO | RGB crossbar strip (left alone) |
| One white interior light on GPIO through a MOSFET (optional) | Network or cloud anything; storage stays on the Pi |
| Record, process, store, select, play back | AI moderation, transcription |
| Autostart, crash recovery, safe storage, SSH admin | Projector, PiPod, counters, tallies |

## 2. Platform

- **Pi:** Raspberry Pi 4B (8 GB), hostname `Cortext-00`, user `ctxt`. It keeps the **current Raspberry Pi OS install** (Debian 13 trixie, 64-bit, desktop image), decided 20261130, and **boots to console** (`multi-user.target`).
  - To restore the Cortext kiosk: `sudo systemctl set-default graphical.target`, then `systemctl --global unmask pipewire.socket pipewire-pulse.socket wireplumber.service`, then follow `~/CORTEXT-KIOSK-README.md`.
- **Runtime:** Python 3.13 (stdlib only), `gpiozero` + `lgpio`, `sox`, `alsa-utils` (`arecord`/`aplay`) and `espeak-ng` (placeholder greeting only). No pip and no virtualenv.
- **Layout on the Pi:**

| Path | What |
|---|---|
| `~/speak2listen/` | Code, replaced on every deploy |
| `~/speak2listen-data/config.toml` | **The live config.** Created once by `install.sh`; deploys never overwrite it. |
| `~/speak2listen-data/{messages,raw,seeds,tmp,state,removed,assets}/` | Data |

- **Process:** one systemd service, `speak2listen.service`, running as `ctxt` with `SupplementaryGroups=gpio audio`, `Restart=always` and `Nice=-5`.
- **PipeWire** is masked globally. The service talks to ALSA `plughw` directly, so nothing else may hold the USB card.

## 3. Interaction state machine

```
                  pick up (released ≥ 80 ms)
 [IDLE] ──► [LEAD_IN] void fades in, 3 s ──► [GREETING] intro, once per call
   ▲                                             ▼
   │ hang-up from ANY state:            capture opens, then [tone_ready] = "speak now"
   │ audio stops, unsent take deleted            ▼
   │                                      [RECORDING] ◄───────────────────────────────┐
   │                  tap (confirmed) ──────┤ max 60 s, no tap → auto-send (never stored)│
   │                                             ▼                                     │
   │                                      [tone_sent]  two short pips                  │
   │                                             ▼                                     │
   │                                      [VOID_WAIT] ambience 4–8 s; processing       │
   │                                       runs detached meanwhile                     │
   │                                  ┌──────────┴──────────┐                          │
   │                    valid + tapped + p_reply        otherwise                      │
   │                                  ▼                     ▼                          │
   │                       [REPLY] stranger's message  [ECHO] own take,                │
   │                        over the void bed          echoing and fading              │
   │                                  └──────────┬──────────┘                          │
   │                                             └─────────────────────────────────────┘
   │                    [WAIT_NOTE] line open, nothing recorded: after_reply line,
   │                    silence_note once after 25 s; a PRESS -> tone_ready + RECORDING
   └─ off-hook with no valid message for 180 s, no press for 180 s, or 2 untapped
      auto-sends in a row
      → [PARKED]: quiet bed only, until hang-up
```

**Rules:**
- **Hang-up works in every state.** Audio stops within about 50 ms, and an unsent take is deleted ("the pride that hangs up"). A take that was already **sent** is still stored, because processing runs detached.
- **Taps only count in RECORDING**, and only taps whose press started after `tone_ready` finished. Taps anywhere else are ignored, so a nervous double tap can't skip the stranger's message.
- **"Speak now" uses one tone everywhere.** `tone_ready` (880 Hz with a 1320 Hz partial, 0.22 s) plays at the start of every recording. `tone_sent` is two short 1568 Hz pips. There's no 425 Hz anywhere, because 425 Hz is Singapore's dial and busy tone and reads as "line dead".
- **Capture opens before the tone plays,** so arecord's 100–300 ms start-up never costs the first syllable. The tone itself is excluded from analysis.
- **Max length 60 s with no tap:** the take auto-sends but is **never stored**, and gets the echo. A handset left off the hook therefore can't record the room into the pool (PDPA). Two untapped auto-sends in a row park the phone.
- **Paddle held like push-to-talk (20261201):** a press held 1.2 s normally reads as a hang-up. If that press started between 3 s before and 5 s after the intro's end, the booth first listens to the mic for 1 s with the paddle still held. It counts as talking only if, in the voice band (300–3400 Hz), at least 0.25 s is above −55 dBFS and the level swings at least 8 dB.
  - Measured on the booth handset: resting on the cradle reads about −65 dBFS and steady; talking or whispering puts 0.3–1.0 s per second above −55 and swings 12–36 dB.
  - Talking → play the hold hint, then record as soon as the paddle is released. No release within 12 s means a real hang-up.
  - Quiet → a real hang-up, only about 1 s later than usual.
  - It happens at most once per call. Settings are `hold_*` in `[void]`.
- **Pickup buffer (20261130):** after the handset is lifted, the void bed fades in from silence for `pickup_lead_s = 3.0` s before the greeting, so the handset has time to reach the ear. Hanging up during it ends the call as usual; 0 turns it off.
- **Crash restart mid-call:** if the service restarts (not a reboot) while the handset is off, the call resumes at `tone_ready` with no greeting. A `/run/speak2listen/started` marker tells a restart apart from a boot.
- **Boot with the handset off:** the phone ignores it until there's a full hang-up, so a dangling handset doesn't start talking to an empty room.

### 3.1 Edge cases (review of 20261201)

| Moment | What happens |
|---|---|
| Tap, then the handset goes straight down | The take counts as sent from the confirmed tap: processing starts before the sent pips, so a hang-up during the pips no longer deletes it. |
| Hang-up during the wait or the outro | The message is still stored. The render nobody will hear is deleted (it used to stay in `tmp/` until the next restart). |
| Pick-up right after a hang-up | The hang-up sound stops and the call starts at once. A pick-up queued just after a hang-up is never dropped. |
| Paddle held 1.2 s in silence around the intro's end, then let go | A hang-up, then a new pick-up. Before, the release was swallowed and the line stayed deaf with the handset up. |
| Rapid repeated taps | Two or three: one tap. Four or more: nothing. Never a hang-up. See §3.3. |
| Capture fails (card unplugged, arecord dies or can't start) | No "sent" pips for a take that doesn't exist. 1.5 s pause, one more try, then the line parks. |
| Output fails while waiting or parked | The time passes in plain waiting. No loop runs hot. |
| A sound never reports its end | It is stopped 5 s past its length and the call carries on. |
| Processing slower than `worker_max_wait_s` (90 s) | The call moves on with the "lost" tone. The message is still stored when processing finishes. |
| Storing fails (disk error) | "Lost" tone and echo. The outro is never played for a message that wasn't kept. |
| Any other error in a call | The call resumes once at the tone. If it fails again, the line is held open (state `FAULT`) until hang-up, and the next pick-up is answered normally. |
| Mixer process dead, or the hook switch unreadable for 5 s | The service exits and systemd restarts it. |

### 3.2 Spoken nudges

Seven optional voice lines, listed with their triggers and draft wording in `docs/voice-lines.md`. Each plays only if its recording exists (`prompts/<name>.m4a`); with none recorded, the flow above is unchanged.

| Line | Trigger | Setting in `[void]` |
|---|---|---|
| `nudge_silence` | No voice for 15 s after the tone; the take is dropped and the tone plays again. Once per call. | `silence_nudge_s`, `silence_nudge_db`, `silence_voiced_s` |
| `nudge_no_tap` | Spoke, never pressed, ran to the 60 s limit | |
| `nudge_short` | Sent, but under `min_length_s` | |
| `nudge_unheard` | The take had no voice | |
| `nudge_empty` | Kept, a reply was drawn, and the void had none to give | |
| `nudge_press` | A long press during a recording, released within 2 s: the call resumes at the tone with no intro | `long_press_s` |
| `nudge_parked` | On parking, then every 45 s | `park_nudge_every_s` |

### 3.3 Paddle spam (20261201)

Pumping the paddle up and down must do nothing but thock. The rules, in `[hook]`:

| Rule | Setting | Effect |
|---|---|---|
| A burst is one press | `tap_confirm_ms = 350` | Presses less than 350 ms apart merge. While the pumping goes on, no event reaches the call at all. |
| A burst is spam | `spam_presses = 4` | A merged burst of 4 or more presses sends no tap. Two or three (a nervous double tap) still count as one. 0 = off. |
| The paddle has to rest | `tap_quiet_ms = 800` | A press only counts as a tap if the previous press was released at least 0.8 s before. Of a slow run (a press every half second) only the first counts. 0 = off. |
| Pumping never hangs up | (fixed) | A handset rocking on the cradle (at most 2 presses merged) still hangs up 0.4 s after it settles. From the third merged press on, a hang-up needs one unbroken 1.2 s hold. Before, 450 ms presses 100 ms apart added up to a hang-up, the next release was a pick-up, and the intro played again. |
| No send straight after the tone | `min_take_ms = 1000` | A tap only sends if its press starts at least 1 s after "speak now" (engine). So a second press after the one that starts a note cannot send an empty take. |
| No stale press on the open line | (fixed) | A press that started before WAIT_NOTE began (during the reply, the outro or the wait) never starts a note (engine). |
| Thocks stay sparse | `thock_min_gap_ms = 60`, `thock_max_overlap = 3` | Thocks are never closer than 60 ms and never more than 3 sound at once. A single press still gets both of its thocks. |
| The switch is always read | (fixed) | Thocks are sent to the mixer from their own thread through a 4-deep queue; a full queue or a thock 0.25 s late is dropped. A stuck mixer pipe cannot stop the hook thread. |

What spam does in each state:

| State | Result |
|---|---|
| Lead-in, intro, `tone_ready` | Nothing. Taps are not accepted there, and a burst that runs on into the recording carries its first press time, which is before the tone ended. |
| First second of a recording | Nothing (`min_take_ms`). |
| Recording | A burst: nothing. One press after 0.8 s of rest: sent, once. |
| Post-roll, sent pips, wait, outro, reply | Nothing. The take is already with the worker; a second tap cannot send again. |
| WAIT_NOTE and its two lines | A burst: nothing. One press: the note starts, and presses in the next second cannot end it. |
| Parked, hang-up sound, on the cradle | Nothing. Only a real hold (1.2 s unbroken) hangs up, and only a release after a hang-up picks up. |

A deliberate 1.2 s hold followed by a release is still a hang-up and a new call: on one switch that is what putting the handset down and lifting it again looks like.


## 3.4 After a take (20261202): no echo, nothing waits on processing

Kesh, 20261202: no echo of the visitor's own voice, ever; a take without a voice is discarded; processing must never hold up the visitor.

- **How a take ends** (`engine._record`, live speech check `speech.Stream` reading the take while arecord writes it):
  - **tap**: sent.
  - **end**: they spoke, then were quiet for `end_silence_s = 8` s without pressing. The chime plays and it is sent.
  - **cap**: still talking at `max_s = 300` s (5 min). The chime plays and it is sent.
  - **no voice**: no speech at all `no_voice_s = 30` s after the tone. Discarded: the "lost" tone and `nudge_unheard` play (if recorded), then the open line.
  - Without the speech model (onnxruntime missing): tap, or `max_s` with no tap (never stored, as before).
- **Then:**
  1. `tone_sent` (the chime).
  2. The take goes to the worker thread, which processes it and stores it if it holds a voice, was sent, and is ≥ `min_length_s` (an "end" take counts to the last word, not the quiet hold). The visitor never waits on this.
  3. Whether it will be kept is known at once from the live check, so `outro` ("received") or the "lost" tone plays straight away.
  4. A stranger's note (`reply_probability`), rendered in a thread under the void bed, then REPLY and `after_reply`. With no note to give, there is only the open line, the soundscape. After `note_wait_s = 15` s with no press, `silence_note` plays ("Silence… I see…").
  5. Every new note needs a paddle press (WAIT_NOTE).
- **Trim:** to the first and last words by the speech model (runs of ≥ ~100 ms), plus `pad_before_s` / `pad_after_s`. Wind, silence or noise before the first word or after the last is cut; pauses between phrases stay.
- **Storage:** messages are stored as Ogg Vorbis (`[storage] message_format = "ogg"`, about 6x smaller than WAV), raw mic takes as Opus 32 kbps (`raw_format = "opus"`, about 20x smaller). Any encoder failure keeps the WAV. Seeds stay WAV.
- **Reply loudness ceiling:** `[mix] message_db = -25` (whole note), and `message_max_db = -23`: no 0.4 s stretch of a note is ever louder than that, heard through the earpiece EQ (`soundscape.cap_loudness`, instant attack, 0.4 s release). Measured before this change: a reply −24.8 heard / −19 loudest 0.4 s, against the intro −22.4 / −18. The processing leveller makes notes dense, so they sound louder than their numbers. Tuned on the Pi against the intro (heard −22.4, median 0.4 s −23.4, 95th pct −19.7, max −18.0) over all 13 notes in the pool, rendered through the whole reply chain: the loudest note comes out at −25.5 / −25.7 / −22.8 / −21.7, that is 2.3–3.6 dB under the intro on every measure, and every other note is softer.
- Without the live check (mock audio, no model), the engine waits for the worker's verdict under the void bed, bounded by `worker_max_wait_s`.

## 4. Hook switch: one switch, three meanings

The switch is **pressed while the handset rests on the cradle**. All values are in `config.toml [hook]`.

| Event | Rule |
|---|---|
| Debounce | 20 ms on every edge. Polled every 5 ms. |
| **Pick-up** | Released and stays released ≥ `pickup_ms = 80`. A knock on the cradle isn't a pick-up. |
| **Send tap** | Off-hook: a press of ≥ `min_tap_ms = 40` and < `hangup_ms = 1200`, after which the switch **stays released for `tap_confirm_ms = 350`**. A re-press inside that window counts as the *same* press continuing. So a handset rocking on the cradle as it's set down, or someone changing their mind mid-hang-up, never sends the take. |
| **Hang-up** | Off-hook: pressed for ≥ 1.2 s, counted from the first press, and down without a break for the last `hangup_settle_ms = 400`. It fires while the switch is still held. |

**Why one 1.2 s threshold rather than "under 1 s / over 1.5 s":** a gap between the two would be a dead zone, which feels like a broken phone. A deliberate tap is 100–300 ms, and a resting handset holds the switch indefinitely.

**Why the settle time (20261201):** presses that merge are counted from the first one, so four or five quick taps in a row used to add up to 1.2 s and hang up. Now a handset rocking on the cradle hangs up 0.4 s after it settles at the latest. The short settle only applies to at most 2 merged presses; more than that is pumping and needs an unbroken 1.2 s hold (§3.3). A single plain press is unchanged.

**Cost of the confirm window:** the send pips start about 0.35 s after the tap is released. That's deliberate.

The service logs a warning if the switch has read off-hook for over an hour. A broken wire reads exactly like a lifted handset.

## 5. Wiring

### 5.1 Hook switch to Pi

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

### 5.2 White interior light (optional)

**Recommended part:** about 10 cm of **5 V neutral-white COB LED strip** (dot-free, about 8 mm wide). Put it on the **inside top face of the shell, behind the Pi**, facing down and back.
- It lights the Pi and wiring for anyone looking through the open back and the acrylic.
- The shell's top wall hides it from a visitor's eye line in front, so there's no glare.

**Switching:** low-side N-MOSFET on **GPIO12, pin 32**.

| Strip / MOSFET | Connects to |
|---|---|
| Strip + | Pin 2 or 4 (5 V) |
| Strip − | MOSFET drain |
| MOSFET source | GND, pin 34 (next to pin 32) |
| MOSFET gate | GPIO12 through 100 Ω, plus 100 kΩ gate to source. GPIO12 also defaults to pull-down at boot, so the light stays off until the service starts. |

- **MOSFET:** **AO3400** on a SOT-23 breakout (fully on at 2.5 V gate). The IRLZ44N also works at about 100 mA, but its on-resistance is only specified at a 4–5 V gate. **Not** the IRF520.
- **Current:** a 5 V COB strip draws 5–10 W/m, so 10 cm is **100–200 mA**. **Measure yours.**
  - Pi 4B (0.6–1.0 A) + USB audio (about 0.1 A) + light (about 0.2 A) is well under the official 5.1 V 3 A supply.
  - Keep the strip under about 20 cm.
- **PWM:** gpiozero on lgpio is *software* PWM. It runs at 400 Hz to avoid visible flicker at low levels.
- **Behaviour** (`[light]`, `enabled = false` until it's wired):

| State | Brightness |
|---|---|
| Idle | 25 % |
| Off-hook | 60 % |
| Recording | 100 % |
| Void wait | slow breathing |
| Reply or echo | 80 % |

- **Simplest alternative:** wire the strip straight to 5 V and GND and leave it always on.

### 5.3 Audio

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
- `s2l-levels calibrate` records 6 s of room silence and saves the noise profile for the light noise reduction (§6). Run it on site, with the room as it will be during the show; it refuses to save if it hears a voice or a bang.

## 6. Audio pipeline

**What the AHG booth did that cut voices off** (from a read-only review of AHG-SWF-2026):
- Two denoisers were stacked: GTCRN at 100 % wet, then spectral subtraction using a noise profile taken from the take itself, which removed quiet speech.
- The trim threshold was relative to the peak (7 %, about −23 dB) with only 30 ms of padding.
- Every pause was rewritten to 220 ms.
- Takes were trimmed twice.
- Compression was −41 dB at 5.5:1.
- Capture stopped instantly when the key was released.

**What this build does instead:**

1. **Recording:** `arecord`, raw mono S16 at 48 kHz, no processing, no AGC. Capture opens before `tone_ready`. On a tap, capture continues for 250 ms.
2. **Analysis window** (Python, stdlib): starts after the tone and **ends at the moment the tap press started**, so the thump of the switch press isn't in the analysis. The audio is kept to press + 250 ms.
3. **Voice detection:**
   - 20 ms frames.
   - Noise floor = the lower of the 10th-percentile frame and the median of the first 240 ms.
   - **Threshold = clamp(floor + 12 dB, −55, −48) dBFS.** This is never relative to the peak. The −48 ceiling means a take that is all speech can't push the threshold above quiet speech.
   - A region needs ≥ 60 ms of voiced frames, with 300 ms hangover.
4. **Validity:** valid if voiced time ≥ `min_voiced_s = 1.0` (D2).
   - **Speech check (20261201).** The level check alone accepts anything loud enough: a fan, music, handset knocks. A valid take must ALSO contain at least `min_speech_s = 0.5` s that the Silero VAD speech model (`s2l/speech.py`, `models/silero_vad.onnx`, MIT) scores at or above `speech_threshold = 0.5`, in 32 ms chunks over the raw take between the tone and the tap.
     - Measured on the Pi against the 6 archived test takes: the 2 with words passed (5–26 s of speech). The 4 the transcriber heard as empty or noise scored 0, though the level check had counted 4–24 s of "voice" in them. Pink, brown and hum noise and every soundscape bed scored 0.
     - It runs at ~25x real time on the Pi 4 (a 60 s take: ~2.5 s, inside the void wait).
     - It needs onnxruntime from PyPI (`pip3 install --user --break-system-packages onnxruntime`, done by `install.sh`). Debian's `python3-onnxruntime` dies with "Illegal instruction" on the Pi 4.
     - If the model is unavailable, the booth logs it at start-up and falls back to the level check. `speech_check = false` turns it off.
     - Not yet tested: whispers. Silero is weaker on them than on voiced speech.
5. **Trim, once, edges only:** from first voiced − 0.4 s to last voiced + 0.7 s, clamped to the window. The edges are the **union** of what the raw take and the cleaned take hear (filtering lowers a soft voice a little; the trim must never eat a quiet tail). Nothing inside the message is ever removed, and pauses stay natural. If nothing is voiced, the whole window is kept.
6. **Processing:**
   - **Clean first (20261130):** light `noisered 0.15` (capped at 0.3) using a **room-tone profile** from `s2l-levels calibrate` (6 s of silence at setup, saved as `assets/room.prof`), then `highpass -2 200` and `lowpass -2 4000` (the phone band). Voice detection and validity run on this cleaned take, so rumble and breath "wind" below the voice no longer count as speech.
     - Why: the handset's noise is mostly below 300 Hz (−51 dBFS there vs −58 at 300–3000 Hz on the 20261130 test take). The band cut alone removes most of it; light noisered takes the floor from about −52 to −83 dBFS with speech unchanged.
     - Not the AHG mistake: the profile is never taken from the take, there is one light pass, and with no profile (or `noise_reduction = 0`) only the band filter runs. If noisered fails, the take falls back to band only.
   - `compand 0.02,0.3 6:-70,-70,-40,-40,-20,-28,0,-18 0 -90 0.05`: unity below −40 dB, about 2:1 above, so the noise between words isn't pumped up;
   - `rate 24000`;
   - then a second analysis of the result;
   - then gain = −20 dBFS minus the voiced RMS, **capped at +18 dB** and at a −1 dBFS peak;
   - then 30 ms / 150 ms edge fades.
7. **Stored:** `messages/<yyyymmdd-HHMMSS>-<hex>.wav` (processed, 24 kHz) plus `raw/<same>.wav` (the original 48 kHz, kept for re-processing). Raw copies of invalid or unsent takes are deleted at once.

**Playback:**
- **Reply:** `sinc 250-3800` (phone band), 0.5 s lead-in and 1.0 s tail, with the void bed at −18 dB underneath.
- **Echo:** phone band, `echos 0.8 0.7 350 0.45 700 0.3 1050 0.18`, a 2.2 s tail, the last 40 % faded out, and the bed underneath. An invalid take still echoes whatever was captured; near-silence comes back as the void's hiss.
- **Void bed:** generated at install as 180 s of brown noise through a band-pass with a slow tremolo ("waves"), plus faint line hiss. Each wait, reply and echo uses a random slice of it with fades.
- **Voice prompts (Kesh's recordings, 20261201):** `prompts/intro.m4a`, `outro.m4a` and `hold_hint.m4a` in the repo. At startup the service builds `assets/<name>.wav` from each one, and rebuilds whenever a source file is newer.
  - The chain is the visitor-message chain (edge trim, gentle compand, phrase leveler, limiter), minus the room-tone noise reduction, with a 100 Hz–6 kHz band. All prompts play at the same loudness as messages (speech about −22 dBFS).
  - **Intro** (33 s): after the 3 s lead-in, once per call.
  - **Outro** (18 s): after the void wait, **only if the message was saved** (valid and tapped), before the reply or echo.
  - **Hold hint** (4 s, "release the paddle to start speaking"): see the hold rule in §3.
  - To replace one, drop a new `.m4a` or `.wav` into `prompts/` and deploy. `ffmpeg` decodes m4a.
  - The robot `greeting.wav` (espeak, greeting A text) is now only a fallback if `intro.wav` is missing.
- **Soundscape (20261201, `s2l/soundscape.py`; settings `[mix]`, `[voice]`, `[sound]`).** Everything a caller hears is built into `assets/mix/` at startup, and rebuilt only when a source or a setting changes. The engine plays `mix/<name>` when it exists, otherwise the plain asset above. `[sound] enabled = false` turns the soundscape off.
  - **One loudness.** Each sound is measured as heard, through the earpiece EQ: the power average of the 50 ms frames within 20 dB of the loudest. It is then gain-matched to its role:
    - voices −21 dBFS;
    - event cues −28;
    - the void alone −37;
    - beds under a voice −41;
    - parked −43.
    A look-ahead (5 ms, instant-attack) limiter holds peaks at −1. Measured on the Pi before the change, the levels heard varied by 13 dB: prompts −26, replies −31, echoes −34 to −39, tones −33. After the change, every voice measures −21 to −22, each cue −28, and each bed is on its target. Old messages stored at other levels come out at the same loudness, because messages are matched when they are played.
  - **Ethereal voice layer**, on every voice: prompts, strangers and echoes. It is `highpass 140`, `lowpass 5500`, soft 2:1 glue above −24, a faint chorus double (`shimmer`), and a damped reverb with a 28 ms pre-delay at −7 dB wet. Echoes are wetter. Stored messages stay dry.
  - **Cues** come from `sounddesign/wav`: the "keeper" takes (B), or `variant = "line"` for A, with per-cue overrides. Where each one plays:
    - pickup: `lead_in`;
    - beneath the intro: `intro_bed`;
    - the tone: `speak_now`;
    - after the tap: `sent`;
    - the wait: `void_wait`;
    - saved: `success`, then the outro;
    - not saved: `error`;
    - before a stranger's message: `reply_arrives`;
    - before an echo: `echo`;
    - under every message: `reply_bed`;
    - before the hold hint: `hold_hint` cue;
    - after a hang-up: `hang_up`;
    - parked: `parked`.
  - **Tones (20261201, second pass), `[sound] tones = "drone"`.** Kesh found the cue beeps too happy, so these are synthesised in `s2l/synth.py`: deep, droney, open fifths and seconds, never a third. The low fundamentals (D3 = 147 Hz, A2 = 110 Hz) sit below what the earpiece reproduces, so their harmonics (300–900 Hz) carry the pitch, and each tone gets a light reverb. The tones:
    - **speak now:** a D3+A3 swell;
    - **sent:** two pulses that sink;
    - **received:** E3+B3 settling into D3+A3 over D2;
    - **lost:** a beating A2 against B♭2 that sinks;
    - **a stranger:** a far E3+B3 with a crackle;
    - **your echo:** a D3 returning three times, darker each time.
    Tests hold each tone's spectral centroid under 750 Hz. The old beeps were 880–1568 Hz sines.
  - **Paddle thocks:** a low, woody thock on every debounced press and release. Each one is a fast pitch-dropping body (310 → 150 Hz on the press), a knock resonance and a soft contact click. There are 4 takes per direction, rotated. The release is 3 dB softer. Energy lands within 1 ms. They fire from the hook's edge callback, not the classifier, so they don't wait for tap or hang-up timing.
  - **Levels after Kesh's first live test (20261201).** Visitor recordings played back "SO loud". They had gone in soft (−39 to −59 dBFS at the mic), the leveler lifted them up to +30 dB, and playback then matched them to the prompts and compressed them a second time. The fixes:
    - Messages now have their own level, `message_db` (−27, 5 dB under the prompts).
    - Messages get no second compression.
    - The leveler lifts at most +24 dB.
    - Echoes start at `echo_db` (−32) and fall in a straight line in dB to `echo_fade_db` (−30 dB further down) by their last moment (`soundscape.decay`). The repeats themselves fall away faster.
  - **Second pass, same day: "incredibly soft".** `message_db` −27 → −23 (just under the prompts at −21.9). Echoes now start at −24, hold full level for the first 30 %, then fall to −14 dB further down by their end (was −32, a 12 % hold, −30 dB). Measured on the Pi: a reply −24.8 heard, against the intro at −22.4.
  - **Rest while on-hook (20261201).** With the handset down nobody hears the line, so after a call the ambience fades out over 3 s and the mixer stops rendering it: the scape's clock pauses and the stream is fed cached silence. The output stream stays open, so thocks still play and the next pickup is heard at once. On pickup the line fades back in over 2 s, under the lead-in. A FAULT hold (handset still up) keeps the line awake. Measured on the Pi, idle CPU for the whole booth went from 24 % to 6 % of one core.
  - **The live scape (`s2l/scape.py`, the current ambience).** It is a generative engine after the AHG booth's (`Test-DEMOS/SWF-Soundscape/booth/engine.js`, read only), not a fixed loop. Its parts:
    - **Core layers:** the keeper's beds as seamless loops of different lengths, with two slow breathing LFOs. A drone whose four partials each loop on their own length (17, 23, 29 and 37 s, after Eno), with the root moving D → G → A every 2.5–5 min over a 12 s equal-power crossfade. Rare crackle.
    - **Sections:** one guest at a time for 45–100 s, then 8–25 s of plain line, never the same guest twice running. The guests:
      - `notes`: far Dorian notes;
      - `wild`: snapping twigs and muffled crows;
      - `creature`: low growls, the odd twig;
      - `line`: crosstalk murmurs and relay clicks.
    - **Events:** fired sample-accurately with random gaps, gains and non-repeating variants, from a pre-rendered bank. The bank is built at start-up into `mix/scape/` (61 sounds, reverb baked in) and each kind is matched to its `[scape]` level.
    - On the Pi the mixer process uses about 15 % of one core and still keeps real time.
  - **The living line, first version (`ambience.wav`, a seamless 180 s loop):** now only the fallback. It runs under everything and never stops. Its layers:
    - the keeper's beds, tiled at different lengths;
    - a D3/A3/D4/E4 drone, each pitch breathing on its own 23–53 s cycle;
    - a far Dorian note every 12–25 s, with reverb;
    - soft crackle with occasional bursts;
    - a distant crosstalk murmur every 35–70 s.
    Its levels: −40 heard, dipping 8 dB under every voice and dropping to −50 while the visitor speaks (it reaches the mic). In a simulated call, the quietest 50 ms anywhere after start-up is −58 dBFS; before, the line was dead between sounds.
- **Output (20261201): one always-open stream, `s2l/mixer.py`, `[audio] mixer = true`.** A single sox process holds the playback device and applies the earpiece EQ. A mixer in its own process (so busy Python threads can't starve it of the GIL) feeds it 10 ms blocks with three layers: the ambience loop (crossfaded, ducked, levelled), the voices the engine plays (handles with `poll`/`kill`, as before), and one-shot triggers. The mixer keeps about 20 ms queued, and the ALSA buffer is about 43 ms (`--buffer 256`), so a thock is heard about 60–70 ms after the paddle moves.
  - Measured on the Pi's own jack, with 3 busy Python threads plus a sox render running: a 6.30 s file played in 6.30–6.34 s, so the stream keeps real time. In-process, it had fed only 46 % of real time.
  - The output stream reopens by itself every 2 s if the adapter is unplugged.
  - Nothing else can use the playback device while the service runs; stop the service for `aplay` tests.
  - `mixer = false` returns to one `aplay`/sox per sound. **Known risk, to check on the real adapter:** some CM108 adapters click when the device opens. If so, the fix is one persistent playback stream fed from Python (v0.2).

## 7. Selection

- When a take is valid, tapped, and wins the `reply_probability` draw (D1, default 0.5), the void plays a stranger's message.
- Otherwise it plays the echo.
- **Eligible messages:**
  - `messages/` + `seeds/`;
  - minus everything sent or already heard in this call;
  - minus visitor messages younger than **15 min** (`fresh_exclude_s`);
  - minus the **3 newest** visitor messages (`recent_exclude`). This stops the next person in the queue hearing the person standing next to them (D12).
  - Seeds are always eligible.
- **Pick:** weighted random, with weight = 1 / (1 + plays). Fresher, less-heard messages come up more.
- **Empty pool:** echo.
- Play counts are kept in `state/plays.json`, written atomically. If that file is lost, all counts go back to 0, which is harmless.

## 8. Storage and safety

- **Power cut:** takes are written to `tmp/`. Processed output then goes through fsync, `os.replace()` into `messages/`, and an fsync of the directory. A message exists whole or not at all. `plays.json` is written the same way.
- **`tmp/` is cleared at start-up.** An interrupted take was never sent.
- **The filesystem is ext4,** and `fsck.repair=yes` is already set.
- **SD card:** use a high-endurance A1/A2 card and keep a cloned spare image. journald is capped at 200 MB.
- **Disk limits:**
  - `min_free_mb = 2048`: below that, nothing new is stored (the call still works).
  - `max_messages = 5000`.
  - `raw/` is capped at 4 GB, with the oldest raw files deleted first.
  - 110 GB is free now.
- **Admin over SSH:** `s2l-admin stats | list [--seeds] | play <id> | remove <id> | seed add <file> | export`.
  - `remove` moves the message **and its raw copy** to `removed/`. Nothing is hard-deleted.
  - `seed add` runs a recording through the same chain.

## 9. Robustness

- **systemd:**
  - `Restart=always`, `RestartSec=2`, `StartLimitIntervalSec=0` (in `[Unit]`);
  - `After=sound.target alsa-restore.service`;
  - `WorkingDirectory` and `LG_WD` set to the data dir (lgpio writes notify files there);
  - logs: `journalctl -u speak2listen -f`.
- **No USB card:** the service logs it and polls every 5 s. Verified at boot on 20261130.
- **No silent mock fallback:** if GPIO fails on the real install, the service exits and systemd retries. `--mock` is only ever explicit.
- **sox failure on a take:** the raw take is echoed and nothing is stored. A playback failure is logged and the call continues.
- **Watchdog for hangs:** none for now (D8).

## 10. Testing

- **Paddle spam tests (20261201):** `tests/test_paddle_spam.py`, 32 tests for the rules in §3.3: the classifier under fast, slow and random pumping, the thock limits and a stuck mixer, and a mock hook pumped through a whole call. Two of them cover the engine rules and are skipped until `s2l/engine.py` carries them.
- **Edge-case and nudge tests (20261201):** `tests/test_edges.py`, 42 tests: hang-ups in each state, dead capture and output, failed renders, slow processing, a failing call, the hook timing changes and every nudge with and without its recording.
- **Tests:** `python3 -m unittest` (26 tests at v0.1: hook timings, VAD, storage, end-to-end call flow with real sox).
  - **Passing on 20261130,** both on the PC (WSL Ubuntu) and on the Pi (run by `install.sh` before the service is enabled).
  - They include an AHG regression: a soft phrase 30 dB under a loud one must survive, and a continuous quiet talker must be valid and not trimmed short.
- **`--mock` mode** runs on any Linux.
  - Keys: `u` = pick up, `t` = tap, `h` = hang up, `q` = quit.
  - `--mic-file take.wav` supplies the "recording"; `--play` plays through aplay.
- **Not yet tested:** real handset audio, the real switch, and the light. These need the hardware.

## 11. Decisions for Kesh (defaults applied, all in `config.toml`)

| # | Decision | Default | Why |
|---|---|---|---|
| D1 | Reply probability | 0.5, fixed | Anticipation peaks near 50 %. It keeps the "might". |
| D2 | Invalid message (under 1.0 s voiced) | Not stored; echo of whatever was captured | Answers with nothing, without lecturing. There's no extra spoken prompt. |
| D3 | Max length | 60 s. **Auto-sent takes aren't stored** (changed after review). | Stops an abandoned handset recording the room. Someone speaking 60 s without tapping loses that take. |
| D4 | Consent (PDPA) | Panel zone ②, last line: *"Messages sent are kept and may be played to other visitors. Hang up before sending and yours is gone."* | It's read before anyone speaks, and adds no audio to the flow. |
| D5 | Seeds | Empty pool until Kesh records 6–10 (`s2l-admin seed add`) | The first visitors otherwise always get the echo. Seeds must be real voices. |
| D6 | Greeting | `espeak-ng` placeholder; Kesh's own recording preferred | A human source survives heavy processing better and fits "real voices". |
| D7 | Disk full | Stop storing, keep the pool | Never silently deletes anyone. Unlikely with 110 GB free. |
| D8 | Hang watchdog | Off | Lean. Add `WatchdogSec` if a hang is ever seen. |
| D9 | Wait | Random 4–8 s | Long enough to feel the void, short enough not to lose people. |
| D10 | Moderation | None automatic; remove over SSH | Automatic filters are where AHG lost real voices. |
| D11 | After the show | Kept on the Pi; `s2l-admin export` to archive | Whether they carry over to April 2027 is Kesh's call. |
| D12 | Freshness hold-back | 15 min and the 3 newest | Privacy between people standing in the same queue. |

## 12. Review log (20261130)

Two fresh reviewers looked at the draft: one on audio and UX, one on hardware and robustness. Every finding that changes behaviour or hardware was applied.

| Finding | Resolution |
|---|---|
| A rocking handset or a hesitant hang-up counted as a send | `tap_confirm_ms = 350` and press merging (§4) |
| A handset left off recorded and stored the room | Untapped auto-sends aren't stored; 2 in a row park the phone (§3, D3) |
| VAD threshold could rise above quiet speech | Threshold clamped to −55…−48 dBFS, plus a lead-in floor (§6) |
| arecord start-up lost the first syllable | Capture opens before the tone (§3) |
| A crash restart left the visitor in silence | A `/run` marker resumes the call (§3) |
| The compand curve expanded the noise and was 5:1 at the top | New curve, gain capped at +18 dB (§6) |
| 425 Hz reads as a busy tone | 880/1320 Hz "speak now" and 1568 Hz pips (§3) |
| The next visitor would likely hear the previous one | Freshness hold-back (§7, D12) |
| Hang-up could lose a sent message; remove left the raw copy | Detached processing; remove moves raw too (§8) |
| The tap thump was in the analysed take | The analysis window ends at the press (§6) |
| PipeWire could grab the card | Masked globally (§2) |
| Silent fallback to mock on a GPIO failure | Removed (§9) |
| lgpio working dir, audio group | `WorkingDirectory`, `LG_WD`, `SupplementaryGroups` (§9) |
| ALSA card index reordering | Auto-select by `USB-Audio` name (§5.3) |
| Carbon or dynamic handset mics | Identify the mic first (§5.3) |
| Unverified product part number; TRS-in-TRRS silence | Buy by photo; warning added (§5.3) |
| Light PWM is software; MOSFET; current | 400 Hz, AO3400 preferred, measure the strip (§5.2) |
| Header column and keying wording | Corrected (§5.1) |
| SD wear, journald, `StartLimitIntervalSec` placement | Capped, moved to `[Unit]` (§8, §9) |

**Not applied, deferred to v0.2 if the hardware shows a need:** a persistent capture ring buffer and a persistent playback stream (clicks or gaps between segments), and a hang watchdog.


## 3.5 What counts as a note (20261203)

The 10 s minimum is gone (`min_length_s = 0`). A take is a note when Silero hears at least `min_speech_s` (0.5 s) of words, so a short comment like "I love you" is kept and can be a reply. Each kept take is labelled by how much was said: **comment** (up to `comment_max_s`, 6 s of speech), **note**, or **conversation** (`long_min_s`, 60 s or more). The label shows in the log and in `last_take` on the monitor; all three are kept the same way. Checked on the three real takes on the Pi: the first 0.8 to 1.5 s of words passes as a comment; a single clipped half-word (0.2 s of speech) does not.

## 3.6 Party line replies (20261203)

The stranger's note plays as a party line, after the AHG soundscape engine (`Test-DEMOS/SWF-Soundscape/booth/engine.js`, the "party line" in `loop`). The lead note plays whole. Phrases of 2 to 8 s are cut from up to two other notes (a short comment joins whole) and come in one of three ways: **together** (staggered 0.3 to 1.6 s), **answer** (at 50 to 85 % of the previous voice), or **relay** (after it ends). The weights are AHG's: rounds of 1, 2 or 3 voices at 2:5:3, shapes at 3:4:2, and a 20 % chance that someone outside the round butts in. The others play 1.4 dB softer. The earpiece is mono, so AHG's left/right spread becomes distance: the others are darker (low-pass 2.8 kHz) and wetter. The loudness cap applies to the whole mix. Settings are under `[party]`; `on = false` turns it off. A render takes about 2 s on the Pi.


## 3.7 The first note waits for the paddle (20261203)

Every note now starts with a paddle press, the first one included (`first_needs_press = true` in `[void]`), so the visitor has time to think about what to say. After the intro the line stays open with nothing recording. A press gives the tone, and recording starts. With no press for `note_wait_s` (15 s), `press_to_begin` plays once if it has been recorded; after `idle_park_s` (3 min) the line parks. The one exception: a visitor who held the paddle through the intro and heard "release the paddle to start speaking" is recorded as soon as they let go. The intro should tell people to press the paddle when they're ready.

## 3.8 The wait is never silent (20261203)

While the line waits for a paddle press (before a note, or between notes), it no longer just sits there. With no press for `voices_after_s` (7 s), strangers' voices drift in over the soundscape: a party-line render of a pool note, as in §3.6. After each one there is another `voices_after_s` gap, then more voices, until the visitor presses or hangs up, or the line parks after `idle_park_s`. A press while voices are rendering or playing cuts them off and starts the note at once. A take that is dropped (no voice) skips the quiet wait: the voices start about 1 s after the "lost" tone. Notes already heard in this call are skipped until all have been heard, then they come round again. `silence_note` only plays when `voices_after_s = 0`, which brings back the old quiet wait.

## 3.9 Paddle hold and reset (20261203)

A press has three meanings, decided by how long the paddle stays down. One timer, in the hook classifier, owns the paddle, so a hold and a reset can never both fire from the same press.

| Paddle down | While a note records | Anywhere else (intro, replies, voices, waiting) |
|---|---|---|
| Under 1.2 s (`hangup_ms`) | Tap: send | Tap: start a note |
| 1.2 s to 5 s, then let go | HOLD: "Release the pedal." plays; letting go **sends** the note, cut where the press began (so neither the hint nor the paddle is in it) | Nothing happens |
| 5 s (`reset_ms`) | Reset: hang-up, the unsent take is deleted | Reset: hang-up |

The reset always wins: at 5 s it cuts the hint. The hint was trimmed to "Release the pedal." (1.95 s; Kesh's full take is `prompts/hold_hint_full.m4a`), so it ends long before the reset. A handset on the cradle just stays down, so a real hang-up now takes 5 s. This replaces the intro-hold rule of 20261202 (`hold_through_intro`, `_held_talking`): those only apply with `reset_ms = 0`, the old 1.2 s hang-up.
