# Mnemosyne

A model listens to a live conversation, never speaks, and never writes prose. It
only emits tool calls, which a local page renders into panels: an emotion
header, a task list, a topic timeline, a train-of-thought prompt for when you
lose your place, and a **sales advisor** that hands you a line to say when the
other side gives you an opening. When the call is over, a **debrief** turns the
whole thing into a rundown and a list of follow-ups with owners, importance and
deadlines.

Both sides of the conversation are captured on Windows via WASAPI loopback plus
the microphone, mixed, and streamed to the OpenAI Realtime API over a WebSocket.
The model is told which side spoke each turn, measured from the two audio
sources before they are mixed. The API key stays in a local `.env`, read by the
Python process. It never reaches the browser.

Each thing the listener does is a **role** you can switch on or off from the
page, per call: full assistance on a sales call, transcript and tasks only when
you just want a stenographer.

**Windows only. Single user. Not packaged for distribution.** See
[Scope](#scope) before filing that as a bug.

---

## Requirements

- Windows 10 or 11
- An OpenAI API key with Realtime access
- **Headphones** — see [The headphone assumption](#the-headphone-assumption)
- Python 3.11+ — if the computer has none, **Start Mnemosyne** installs
  Python 3.13 with `winget`
- Git (Git for Windows or GitHub Desktop) — only for **Update Mnemosyne**

## Start, stop, update

No terminal needed. Get this folder onto the computer by cloning the repository
(GitHub Desktop or Git), then:

| to | do this |
| --- | --- |
| **start** | Double-click **`Start Mnemosyne.bat`**. The first run builds a private Python environment in `.venv` and installs what is needed, which takes a few minutes; after that it starts in about a second. The page opens in your browser. |
| **give it your key** | First time only: the page says it has no OpenAI API key. Open Settings (⚙), paste the key, Save. Listening starts straight away. |
| **stop** | Press **Stop** in the page. Listening ends, the page closes and the program shuts down. Nothing captured is deleted. |
| **update** | Press Stop, then double-click **`Update Mnemosyne.bat`**. It pulls the newest version of the branch this folder is on, reinstalls what that version needs, and lists what changed. |

A black window stays open while Mnemosyne runs: that window *is* the program.
It closes by itself when you press Stop.

**When something goes wrong, the window does not close.** It says what the
problem was and waits for a key press, so there is always time to read it.
Problems that leave Mnemosyne running but unable to listen — no API key, no
microphone, audio capture failing — are shown in a red bar at the top of the
page for as long as they last.

Good to know:

- Double-clicking Start while Mnemosyne is already running just opens its page.
- Stop closes the tab itself when the browser allows it. Chrome and Edge allow
  it for the tab Start opened. Where a browser refuses — or the tab had been
  used for something else first — you get a "Mnemosyne has stopped" screen and
  close the tab yourself. Either way the program has shut down.
- Update refuses to run while Mnemosyne is running, and only works in a folder
  that was cloned with Git — a downloaded ZIP has nothing to pull from.
- Your key (`mnemosyne\.env`), your history (`mnemosyne\mnemosyne.db`) and
  `exports\` are never touched by an update.

Both files are one line each and call `scripts\launch.bat`, which finds Python
and runs [`mnemosyne/launcher.py`](mnemosyne/launcher.py), where the work is.

### By hand

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m mnemosyne.main
```

## Check the audio

Optional, and it needs a terminal with `.venv` activated. If the listener seems
to miss one side of the call, this is how to hear what it hears:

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

## Flags

The UI is served at <http://127.0.0.1:8420>. `python -m mnemosyne.main` takes:

| flag | effect |
| --- | --- |
| `--window` | native window shell via pywebview instead of a browser tab |
| `--no-audio` | serve the UI without capturing (works off-Windows) |
| `--no-browser` | do not open a browser on start |
| `--port N` | listen on a different port |
| `-v` | debug logging |

---

## Roles

The row of toggles under the header. Click one to switch it; it takes effect on
the next turn, without restarting the session, and the choice is remembered.

| role | what it does | tool |
| --- | --- | --- |
| **Transcript** | Keeps a speaker-labelled transcript of the call. Not shown on the page; it is what the debrief reads. | — |
| **Topics** | Timeline of the subjects the conversation moves through | `add_topic` |
| **Tasks** | Action items, with who owns them and any deadline that was said | `add_task` |
| **Emotion** | A read on how *you* are coming across, with one line of advice | `update_emotion_analysis` |
| **Train of thought** | Puts your point back on screen when you lose your place | `what_was_i_talking_about` |
| **Sales advisor** | Watches what the *other side* says and hands you the line to use | `suggest_sales_point` |

A role that is off costs nothing: the model is not offered its tool and is not
given its instructions. With every tool-bearing role off (Transcript only), the
model is never asked for a response at all — turns are transcribed and that is
it.

Adding a role is one `Role(...)` entry in `roles.py` plus a `Tool(...)` entry in
`tools.py` that names it. Settings, the session config, the prompt and the
toggle row are all built from that list.

## Sales advisor

When the other party says something you can use — a pain point, a goal, a
buying signal, an objection, a competitor, budget, who decides, a timeline — a
card appears at the top of the page:

- **They said** — what opened the door, close to their words.
- **Say** — one or two sentences you could say next.
- **Bullets** — two to four points of at most six words, for reading at a glance.

The newest note is drawn in full and the two before it stay underneath as one
line each. **Hide** puts the panel away until the next note arrives.

It only fires on turns the hardware says came from the other side, never on your
own pitch. It is told to state only facts it finds in the **Sales briefing**
(Settings), the session context, or the call itself, and to suggest a question
when it lacks the fact. So fill the briefing in: what you sell, who for,
pricing, what sets you apart, the objections you hear and how you answer them.
Without it the advice is generic.

## What the model does

Six tools, and no other output:

| tool | payload | what happens |
| --- | --- | --- |
| `update_emotion_analysis` | `primary_emotion`, `emotion_intensity` (0–1), *`emoji`*, *`advice`* | Emotion header: emoji, name, intensity bar (colour shifts at 40% and 70%), advice line |
| `add_task` | `task_text`, *`priority`*, *`context`*, *`owner`*, *`deadline`* | Appends to the task list, with "Who" and "Due" when they were said |
| `add_topic` | `topic_text`, *`details`*, *`importance`* | Appends to the topic timeline; dot colour is importance |
| `what_was_i_talking_about` | `point`, *`context`* | Shows the train-of-thought panel with the 5 most recent points; auto-hides after 15s |
| `suggest_sales_point` | `they_said`, `say_this`, `key_points` (2–4), `signal` | A sales advisor card |
| `continue_waiting` | *`keep_waiting`* | Nothing. Lets the model explicitly decline to act |

*Italic fields are optional.* When the model omits one, `enrich.py` fills it in —
priority inferred from keywords, emoji and advice from lookup maps. `owner` and
`deadline` are the exception: there is no honest way to infer who owns a task or
when it is due, so an unstated one stays empty. When a **required** field is
missing the call is rejected and logged; it never lands as a half-populated row.

`continue_waiting` is load bearing rather than decorative. The session runs with
`tool_choice: "required"`, so every response must be a tool call — and this is
the one that means "nothing here", which is the correct answer most of the time.

Tasks, topics, thoughts, sales notes, the transcript, the latest emotion, and
settings persist in SQLite (`mnemosyne/mnemosyne.db`) across restarts.

## After the call

**Debrief this call** (footer) sends the transcript and everything captured to
a text model in one request and gets back:

- a headline and a two-to-four sentence rundown of what was discussed;
- the key points: decisions, facts and numbers worth keeping;
- every follow-up and action item, each with **who** it goes to, **how
  important** it is, and the **deadline** if one was stated — resolved to a date
  where it can be, with the spoken wording kept, e.g. `Fri 25 Dec ("by Friday")`.
  No deadline is ever invented; one that was not said is left blank.

It is shown on the page and written to `exports/` as a self-contained HTML file,
with the topics, sales notes and the full transcript underneath. If the model
refuses, is cut short, or returns something that is not the expected shape, you
get the error and no file — never a partial debrief.

The debrief is much better with the **Transcript** role on. Without it, it only
has the captured topics, tasks and notes to work from.

**New session** (footer) deletes everything from the last call — lists,
transcript, emotion — and restarts the listening session so the model forgets
it too. Settings stay. Do this between calls, or the next debrief will cover
both.

## Summaries

Each list has a **Summary** button, and there is a **Raw export** in the
footer: everything as captured, no AI pass, no network. All of them write a
self-contained HTML file to `exports/`.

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
- **Sales briefing** — what you sell, kept across calls. Only sent while the
  Sales advisor role is on.
- **Debrief model** — the text model that writes the debrief. `gpt-6.2-sol` by
  default.
- **API key** — written to `mnemosyne/.env`, not to the database, so there is one
  home for it. The first key you save starts the listener at once; replacing a
  key takes effect the next time Mnemosyne starts.

---

## The headphone assumption

Mnemosyne captures the far end from WASAPI loopback and your voice from the
microphone, then mixes them. **On speakers, your microphone also picks up the far
end**, so the remote voice lands in both streams a few milliseconds apart. The
result is comb filtering and a smeared duplicate, and the model hears a worse
version of the conversation than you do.

The fix is real acoustic echo cancellation, which is a project of its own and is
deliberately not attempted here. Wear headphones.

Headphones matter twice now. Speaker labels come from which source was carrying
speech during a turn; on speakers the microphone hears the far end too, so their
turns read as "both" and the sales advisor loses its footing.

## Other things worth knowing

- **Loopback captures everything** your computer plays — music, video calls,
  notification sounds. Acceptable: `continue_waiting` exists partly so the model
  can ignore non-conversational audio.
- **Speaker attribution is by channel, not by voice.** The model still receives
  one mixed stream — the Realtime API takes mono and has no diarization. But the
  far end and your microphone are separate streams until they are mixed, so
  `speakers.py` measures which one was carrying speech during each turn and the
  model is sent a note — `[speaker: USER]`, `[speaker: OTHER PARTY]` or
  `[speaker: BOTH]` — before it is asked to respond. That is two-way attribution:
  "you" against "everyone on the other end". Several people on the far end are
  one "other party"; telling *them* apart would need real diarization.
- **Turn on Transcript and you pay for transcription** on top of the realtime
  model. It is cheap next to the audio itself, and it is what the debrief runs
  on.
- **Quiet never ends a session.** A side that delivers no audio is treated as
  silence for as long as it lasts; only Stop ends things. The price: if a device
  is unplugged mid-call, that side simply goes silent with no warning.
  Mnemosyne does not switch to whatever device Windows promoted to default —
  that would change what is being recorded without telling you — so press Stop
  and start again once the device is back.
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
  launcher.py    what the double-click files run: set up, start, update
  main.py        asyncio entrypoint: capture, realtime client, local server
  audio.py       device discovery, loopback + mic capture, resample, mix, PCM16
  realtime.py    Realtime WebSocket client: session config, audio append, turns, events
  roles.py       the role flags: one entry each, with its prompt section
  speakers.py    who spoke each turn, from per-source levels
  tools.py       tool schemas + dispatch map
  prompt.py      system instructions, assembled from the roles that are on
  store.py       SQLite persistence, single surface
  server.py      aiohttp: static files + local WS bridge to the UI
  enrich.py      ported fallbacks (priority/importance/cleanup/dedupe/emoji/advice)
  debrief.py     the after-the-call debrief: one request, one validated answer
  summary.py     one renderer taking a list of sections
  public/        index.html, styles.css, app.js
  docs/          realtime-notes.md — API findings, dated
scripts/         launch.bat (shared by the two double-click files),
                 record_test.py, list_devices.py
tests/
Start Mnemosyne.bat    double-click: set up if needed, then run
Update Mnemosyne.bat   double-click: pull the newest version, reinstall
```

Tasks, topics, thoughts, sales notes and transcript lines are instances of one
pattern — a typed list of items with an id, a timestamp and an optional enum
severity, plus a JSON `data` field for whatever that kind needs beyond those (a
task's owner and deadline, a sales note's bullets, a line's speaker). There is
one table, one set of store operations, one `ListPanel` in `app.js` configured
once per list, and one summary renderer taking a list of sections — the
debrief's follow-ups go through it as one more section. Adding a list means
configuring the existing code once more, not copying it.

## Tests

```powershell
pip install -r requirements-dev.txt
python -m pytest
```

298 tests, none of which need Windows, an audio device, or an OpenAI key:

- **`test_audio.py`** — the resampler (in-band tone preserved, 18 kHz rejected so
  it cannot alias, no drift across odd chunk sizes, continuous across chunk
  boundaries), timestamp alignment under jitter, the mix clip-guard, a side
  that goes quiet for ten seconds without ending the session, and a machine
  with no microphone or speakers getting a sentence instead of a traceback.
- **`test_realtime.py`** — the full path against a fake Realtime server: session
  config has the GA shape, audio output is off at the session level, audio goes
  out as base64 appends, a function call lands in SQLite and is answered, the
  same `call_id` never runs twice, malformed arguments are reported rather than
  crashed on, and dropped sockets reconnect. Also the turn handling: each turn
  is labelled with its speaker before a response is requested, one response
  runs at a time, roles change on the live session, and transcripts come back
  with their speaker.
- **`test_speakers.py`** — speaker labels from per-source levels: one side, the
  other, overlap, a noisy microphone, a far end that idles at digital silence.
- **`test_roles.py`** — a role that is off contributes no tools and no words; a
  briefing is only sent while its role is on.
- **`test_debrief.py`** — the request has the strict structured-output shape,
  the transcript goes in with speakers, and a refusal, a truncated answer or an
  off-schema answer is an error rather than a partial debrief.
- **`test_tools.py`** — the no-silent-defaults rule: missing, empty, wrong-typed
  and out-of-enum fields are all rejected rather than defaulted.
- **`test_launcher.py`** — the double-click path: requirements are installed
  into `.venv` once and again only when they change, a second start opens the
  page instead of a second copy, an update pulls with real Git and refuses
  while Mnemosyne is running, and every failure comes back as a non-zero exit
  code with a sentence explaining it.
- **`test_main.py`** — problems that leave Mnemosyne running but deaf are held
  in its status until fixed, an API error is not repainted as "connected", and
  saving the first API key starts the listener.
- **`test_store.py`**, **`test_enrich.py`**, **`test_server.py`**,
  **`test_summary.py`** — persistence across restarts, ported logic, the local
  bridge (Stop included), and HTML escaping of model-supplied text.

The audio *capture* path is Windows-only and is verified by ear with
`scripts/record_test.py`; everything downstream of the mix is covered above.

What the tests cannot tell you is how *good* the sales advice is, or how well
the speaker gate's thresholds suit your microphone. Those need a real call. Run
with `-v` to see each turn's measured speaker in the log.

## Scope

Deliberately not built: macOS and Linux support, packaging and installers,
acoustic echo cancellation, speaker diarization beyond you-versus-them,
multi-user, auth, cloud sync.

`mnemosyne/docs/realtime-notes.md` records what was verified against the Realtime
API and when. Re-check it before assuming any of it still holds.
