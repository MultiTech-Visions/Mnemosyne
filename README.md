# Mnemosyne

A model listens to a live conversation, never speaks, and never writes prose. It
only emits tool calls, which a local page renders into panels: an emotion
header, a task list, a topic timeline, and a train-of-thought prompt for when you
lose your place.

Both sides of the conversation are captured on Windows via WASAPI loopback plus
the microphone, mixed, and streamed to the OpenAI Realtime API over a WebSocket.
The API key stays in a local `.env`, read by the Python process. It never reaches
the browser.

**Windows only. Single user. Not packaged for distribution.** See
[Scope](#scope) before filing that as a bug.

---

## Requirements

- Windows 10 or 11
- Python 3.11+
- An OpenAI API key with Realtime access
- **Headphones** — see [The headphone assumption](#the-headphone-assumption)

## Setup

```powershell
git clone <this repo>
cd Mnemosyne
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

copy mnemosyne\.env.example mnemosyne\.env
notepad mnemosyne\.env          # paste your OPENAI_API_KEY
```

## Check the audio first

Nothing downstream matters until the mix sounds right, so this is step one:

```powershell
python scripts\record_test.py --seconds 10 --out mix.wav
```

Get someone talking on the far end (a call, a video, anything playing out of your
speakers or headphones), talk over it yourself, then **listen to `mix.wav`**.

- Both sides clearly audible → good, carry on.
- Far end missing → `python scripts\list_devices.py` to see which loopback
  endpoint was picked. Mnemosyne captures the loopback of your *default output
  device*; if the call is playing to a different device, change the default in
  Windows sound settings.
- The remote voice appears twice, slightly offset → you are on speakers. Put
  headphones on.
- Add `--split` to write the two source streams separately when you need to tell
  which one a problem is in.

## Run

```powershell
python -m mnemosyne.main
```

The UI opens at <http://127.0.0.1:8420>. Useful flags:

| flag | effect |
| --- | --- |
| `--window` | native window shell via pywebview instead of a browser tab |
| `--no-audio` | serve the UI without capturing (works off-Windows) |
| `--no-browser` | do not open a browser on start |
| `--port N` | listen on a different port |
| `-v` | debug logging |

---

## What the model does

Five tools, and no other output:

| tool | payload | what happens |
| --- | --- | --- |
| `update_emotion_analysis` | `primary_emotion`, `emotion_intensity` (0–1), *`emoji`*, *`advice`* | Emotion header: emoji, name, intensity bar (colour shifts at 40% and 70%), advice line |
| `add_task` | `task_text`, *`priority`*, *`context`* | Appends to the task list |
| `add_topic` | `topic_text`, *`details`*, *`importance`* | Appends to the topic timeline; dot colour is importance |
| `what_was_i_talking_about` | `point`, *`context`* | Shows the train-of-thought panel with the 5 most recent points; auto-hides after 15s |
| `continue_waiting` | *`keep_waiting`* | Nothing. Lets the model explicitly decline to act |

*Italic fields are optional.* When the model omits one, `enrich.py` fills it in —
priority inferred from keywords, emoji and advice from lookup maps. When a
**required** field is missing the call is rejected and logged; it never lands as
a half-populated row.

`continue_waiting` is load bearing rather than decorative. The session runs with
`tool_choice: "required"`, so every response must be a tool call — and this is
the one that means "nothing here", which is the correct answer most of the time.

Tasks, topics, thoughts, the latest emotion, and settings persist in SQLite
(`mnemosyne/mnemosyne.db`) across restarts.

## Summaries

Each list has a **Summary** button, and there is a **Combined summary** in the
footer. All three write a self-contained HTML file to `exports/`.

The handoff left the delivery mechanism open; a written file is enough for a
single-user local tool, and the old build only used email because Apps Script
made it free. If you do want it mailed, fill in the `SMTP_*` and
`SUMMARY_EMAIL_TO` lines in `.env` and the same summaries get sent as well as
written. Every destructive or outbound action asks for confirmation first.

## Settings

Model, turn detection, and the API key, from the gear icon.

- **Model** — `gpt-realtime-2.1` by default. `gpt-realtime-2.1-mini` is roughly
  3x cheaper on audio input, which adds up over a long meeting. Changing the
  model restarts the listening session, because the Realtime API will not let a
  live session change models.
- **VAD threshold** — 0.0 to 1.0, default 0.5. Higher is **less** sensitive; raise
  it in a noisy room. (The old build labelled this "Microphone Sensitivity",
  which had the sense backwards.)
- **Silence before a turn ends** — was "Analysis Delay". Shorter reacts faster.
- **Semantic VAD** — an alternative to the two dials above, where a model decides
  when a speaker is done. Tuned by eagerness instead.
- **Session context** — anything the model cannot get from the audio: "this is a
  standup with the platform team", "the user is the interviewer".
- **API key** — written to `mnemosyne/.env`, not to the database, so there is one
  home for it. Takes effect on the next restart.

---

## The headphone assumption

Mnemosyne captures the far end from WASAPI loopback and your voice from the
microphone, then mixes them. **On speakers, your microphone also picks up the far
end**, so the remote voice lands in both streams a few milliseconds apart. The
result is comb filtering and a smeared duplicate, and the model hears a worse
version of the conversation than you do.

The fix is real acoustic echo cancellation, which is a project of its own and is
deliberately not attempted here. Wear headphones.

## Other things worth knowing

- **Loopback captures everything** your computer plays — music, video calls,
  notification sounds. Acceptable: `continue_waiting` exists partly so the model
  can ignore non-conversational audio.
- **No speaker attribution.** The model receives one mixed stream and cannot
  reliably tell the parties apart. The prompt says so explicitly. Emotion
  analysis targets you, the app's user; everything else is speaker-agnostic. No
  diarization in v1.
- **Unplugging a device stops the session.** Mnemosyne detects the dead stream,
  stops cleanly and says so in the UI. It will not silently reconnect to whatever
  device Windows promoted to default — that would change what is being recorded
  without telling you. Restart once the device is back.
- **Sessions roll over.** The Realtime session cap is 60 minutes; Mnemosyne reads
  `expires_at` and reconnects two minutes before it. Durable state lives in
  SQLite, so nothing is lost across the rollover.
- **Clock drift** between the two capture devices is handled by aligning the
  streams on wall-clock timestamps rather than assuming their sample counts stay
  in lockstep over a long meeting.

---

## Layout

```
mnemosyne/
  main.py        asyncio entrypoint: capture, realtime client, local server
  audio.py       device discovery, loopback + mic capture, resample, mix, PCM16
  realtime.py    Realtime WebSocket client: session config, audio append, events
  tools.py       tool schemas + dispatch map
  prompt.py      system instructions, in the prompting guide's sectioned format
  store.py       SQLite persistence, single surface
  server.py      aiohttp: static files + local WS bridge to the UI
  enrich.py      ported fallbacks (priority/importance/cleanup/dedupe/emoji/advice)
  summary.py     one renderer taking a list of sections
  public/        index.html, styles.css, app.js
  docs/          realtime-notes.md — API findings, dated
scripts/         record_test.py, list_devices.py
tests/
```

Tasks, topics and thoughts are three instances of one pattern — a typed list of
items with an id, a timestamp and an optional enum severity. There is one table,
one set of store operations, one `ListPanel` in `app.js` configured three times,
and one summary renderer taking a list of sections. Adding a fourth list means
configuring the existing code once more, not copying it.

## Tests

```powershell
pip install -r requirements-dev.txt
python -m pytest
```

121 tests, none of which need Windows, an audio device, or an OpenAI key:

- **`test_audio.py`** — the resampler (in-band tone preserved, 18 kHz rejected so
  it cannot alias, no drift across odd chunk sizes, continuous across chunk
  boundaries), timestamp alignment under jitter, and the mix clip-guard.
- **`test_realtime.py`** — the full path against a fake Realtime server: session
  config has the GA shape, audio output is off at the session level, audio goes
  out as base64 appends, a function call lands in SQLite and is answered, the
  same `call_id` never runs twice, malformed arguments are reported rather than
  crashed on, and dropped sockets reconnect.
- **`test_tools.py`** — the no-silent-defaults rule: missing, empty, wrong-typed
  and out-of-enum fields are all rejected rather than defaulted.
- **`test_store.py`**, **`test_enrich.py`**, **`test_server.py`**,
  **`test_summary.py`** — persistence across restarts, ported logic, the local
  bridge, and HTML escaping of model-supplied text.

The audio *capture* path is Windows-only and is verified by ear with
`scripts/record_test.py`; everything downstream of the mix is covered above.

## Scope

Deliberately not built: macOS and Linux support, packaging and installers,
acoustic echo cancellation, speaker diarization, multi-user, auth, cloud sync.

`mnemosyne/docs/realtime-notes.md` records what was verified against the Realtime
API and when. Re-check it before assuming any of it still holds.
