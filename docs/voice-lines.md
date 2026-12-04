# Speak to Listen: extra voice lines (nudges)

**Status:** draft for Kesh, 20261201 (rewritten in Kesh's "note" language the same day). Nothing here plays until it is recorded. Each line is wired into the engine already and stays silent until its file exists in `prompts/`. With no files, the booth behaves exactly as it does today.

**How to add one:** record it, save it as `prompts/<file name>.m4a` (or `.wav`), deploy. The service builds `assets/<file name>.wav` at start-up, the same way it does for `intro`, `outro` and `hold_hint`. To drop a line again, delete the file from `prompts/` and the built `assets/<file name>.wav` on the Pi.

**Voice:** Kesh's own register, from the two lines he wrote on 20261201 ("Silence… I see. I wonder if another note will help."). The keeper of the line, thinking out loud: short, a little wry, curious rather than instructive. A message is a **note**. Where the visitor has to do something, say it once, plainly, at the end.

**The button:** the recorded intro says "the yellow button". The drafts say "press" and leave the button unnamed where they can. Where they name it, it is "the yellow button", to match the intro.

**Since 20261202 the booth never echoes the visitor's own voice.** After a note: a stranger's note, or just the open line. `nudge_no_tap` and `nudge_empty` no longer have a moment to play in (a take now ends itself when the visitor goes quiet, and there is no echo to announce); keep them unrecorded.

**Since 20261201 the booth never records by itself after the first note.** After a reply or an echo the line stays open and waits for a press. The first note of a call still starts on its own, at the tone after the intro ("After the tone, say what you would tell them"). Lines 8 and 9 are the two Kesh wrote for that wait.

## The lines

| # | File name | When it plays | Draft line | Then |
|---|---|---|---|---|
| 1 | `nudge_silence` | Nobody has spoken for 15 s after the tone. Once per call. | "Nothing yet… that's alright. Whenever you're ready, say it. Then press, once, to send the note." | The silent take is dropped, the tone plays again and a new take starts. |
| 2 | `nudge_no_tap` | They spoke, never pressed, and the take ran to the 60 s limit. After the "lost" tone. | "That note drifted off, unsent. The void only keeps what you send… a single press, when you're done." | Their echo, then the line waits for a press. |
| 3 | `nudge_short` | They pressed to send, but the take was under 10 s. After the "lost" tone. | "Too small a note for the void to hold on to. Give it a little more… ten seconds, at least." | Their echo, then the line waits for a press. |
| 4 | `nudge_unheard` | The take had no voice in it (pressed without speaking, or 60 s of silence). After the "lost" tone. | "Hm. The void heard nothing at all. Hold the handset close… and speak." | The echo (hiss), then the line waits for a press. |
| 5 | `nudge_empty` | Their note was kept, the void chose to pass on a stranger's note, and it had none it could give. After the outro. | "No one else has left a note for you… not yet. Only your own echo, then." | Their echo, then the line waits for a press. |
| 6 | `nudge_press` | They held the yellow button down for over 1.2 s while recording, so the line read it as a hang-up, and they let go within 2 s. | "Held a little too long… the line let go, and the note went with it. A short press is enough. Again, after the tone." | No intro again: straight to the tone. |
| 7 | `nudge_parked` | The line has parked (handset left off, or no press for 3 min). On parking, then every 45 s. | "The line has gone quiet. Hang up… and lift the handset again, to begin." | The quiet parked bed, until hang-up. |
| 8 | `after_reply` | Right after a stranger's note or their own echo has played. | **Kesh:** "You heard back, a message from the void. Will you send another note?" | The line waits for a press. A press during the line starts the note at once. |
| 9 | `silence_note` | The line has waited 15 s for a press and none came. Once per wait. | **Kesh:** "Silence… I see. I wonder if another note will help." | The line keeps waiting. After 3 min with no press, it parks. |
| 10 | `press_to_begin` | After the intro, no press for 15 s (the first note waits for the paddle, 20261203). Once. | "Take your time… when you're ready, press the yellow paddle once, and speak after the tone." | The line keeps waiting. After 3 min with no press, it parks. |

Aim for 4–8 s each. Leave about half a second of silence before and after; the build trims the edges.

## Notes on each

1. **`nudge_silence`.** The booth reads the take while it is still recording. It only speaks if the voice band (300–3400 Hz) stayed under −55 dBFS for all but 0.3 s. A noisy room or any doubt means no nudge. If someone starts speaking at exactly 15 s, the line talks over them and their first words are lost. Settings: `silence_nudge_s`, `silence_nudge_db`, `silence_voiced_s` in `[void]`; `silence_nudge_s = 0` turns it off.
2. **`nudge_no_tap`.** After it, the line waits for a press, so an abandoned handset no longer records the room again. Two in a row still park the line.
3. **`nudge_short`.** The line says "ten seconds". If `min_length_s` changes, re-record it or drop the number.
4. **`nudge_unheard`.** Also covers a take that was too quiet to count (under 1 s of voice).
5. **`nudge_empty`.** With an empty pool and `reply_probability = 0.5`, about half of the first visitors hear it; the other half get the echo with no comment. It also plays when the pool only holds messages that are held back (too fresh, or already heard in this call), which is why the draft says "yet" and not "no one has ever". Once seeds are in, it almost never plays.
6. **`nudge_press`.** Without this recording, a long press ends the call and letting go starts a new one with the full intro (today's behaviour). With it, the visitor is told why and goes straight back to the tone. Their take is gone either way. Risk: someone who really hangs up and lifts again within 2 s also skips the intro. Setting: `long_press_s`.
7. **`nudge_parked`.** The wait for a press parks after `idle_park_s` (180 s). Without it, a parked line is only the quiet bed, and the next visitor who lifts a dangling handset hears nothing happen. `park_nudge_every_s = 0` plays it once only.

## Where they sit in the sound

- The engine plays `assets/mix/<name>.wav` if the soundscape built one, otherwise the plain `assets/<name>.wav`.
- Every line in `process.PROMPTS` gets the same ethereal voice layer and loudness as the intro.
- All nudges duck the ambience like every other voice.

## Not wired, on purpose

- **A warning before the 60 s limit.** It would be recorded into the visitor's own take.
- **A goodbye on hang-up.** The handset is already down.
- **A "storage full" line.** It can't happen in practice (110 GB free), and the visitor can do nothing about it.

## Notes on 8 and 9

8. **`after_reply`.** It plays after every reply and every echo, so a visitor who sends three notes hears it three times. Keep it short. If that gets tiresome, it can play only after the first.
9. **`silence_note`.** Setting: `note_wait_s` in `[void]` (25 s; 0 turns it off). The wait counts from the end of the reply or echo, before `after_reply` plays.
