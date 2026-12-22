# OpenAI Realtime API — findings

**Date checked: 2026-07-28** for §1–§8, **2026-12-22** for §9–§11. Everything
below was read from the live docs on those dates. Nothing in §9–§11 has been run
against the live API from this repo — the tests use a fake server — so where a
point is an inference rather than a documented statement, it says so. The GA
interface changed shape from the preview-era API the old Apps Script build
targeted; re-check before assuming any of this still holds.

## 1. Model identifier

The current GA speech-to-speech family is `gpt-realtime`, and the current
snapshot is **`gpt-realtime-2.1`** (released 2026-07-06), with
**`gpt-realtime-2.1-mini`** as the cheaper/faster sibling. The
`gpt-4o-realtime-preview*` identifiers the old build used are still accepted but
are the preview generation and should not be used for new work.

`gpt-realtime-2.1` supports configurable reasoning effort and is explicitly
tuned for instruction following and tool use, which is the whole job here.

Model IDs accepted by `session.update` include: `gpt-realtime`,
`gpt-realtime-1.5`, `gpt-realtime-2`, `gpt-realtime-2.1`,
`gpt-realtime-2.1-mini`, `gpt-realtime-mini`, plus the legacy
`gpt-4o-realtime-preview*` set.

**Default for this app: `gpt-realtime-2.1`.** `gpt-realtime-2.1-mini` is offered
in Settings; it is roughly 3x cheaper on audio input, which matters for an app
that streams audio continuously for an entire meeting.

## 2. Transport, URL, auth

```
wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1
Authorization: Bearer <OPENAI_API_KEY>
```

- The `OpenAI-Beta: realtime=v1` header is **removed** in GA. Sending it selects
  the old interface. Do not send it.
- `OpenAI-Safety-Identifier` is an optional stable, privacy-preserving user
  identifier. We send a hashed machine-local value.
- No ephemeral token exchange is needed for a server-side (Python) client — the
  standard API key goes straight on the WebSocket handshake. The ephemeral
  `/v1/realtime/sessions` dance in the old `code.gs` exists only because the key
  would otherwise be in the browser. It is gone.

## 3. Session configuration shape

Session config is sent as a `session.update` client event after the socket
opens. The GA shape nests audio config; the preview-era flat
`modalities` / `input_audio_format` / `turn_detection` top-level fields are gone.

```json
{
  "type": "session.update",
  "session": {
    "type": "realtime",
    "model": "gpt-realtime-2.1",
    "instructions": "...",
    "output_modalities": ["text"],
    "audio": {
      "input": {
        "format": { "type": "audio/pcm", "rate": 24000 },
        "turn_detection": {
          "type": "server_vad",
          "threshold": 0.5,
          "prefix_padding_ms": 300,
          "silence_duration_ms": 500,
          "create_response": false,
          "interrupt_response": false
        },
        "transcription": { "model": "gpt-transcribe" }
      }
    },
    "tools": [ { "type": "function", "name": "...", "description": "...", "parameters": {} } ],
    "tool_choice": "required",
    "max_output_tokens": 4096
  }
}
```

Notes on individual fields:

- `session.type` must be `"realtime"` (the other value is the
  transcription-session type). This field did not exist pre-GA.
- `output_modalities` defaults to `["audio"]`. See §4.
- `tools` and `tool_choice` sit at the top level of `session`, unchanged in
  spirit from preview.
- `model` cannot be changed by a later `session.update` — neither can `voice`.
  Changing the model means opening a new socket. The Settings panel therefore
  restarts the session when the model changes, and applies VAD changes live.
- To clear fields later: `instructions` takes `""`, `tools` takes `[]`,
  `turn_detection` takes `null`. Omitted fields are left untouched.

## 4. Enforcing "never speaks, never writes" at the session level

**Yes, this is enforceable by config, not just by prompt.** This was the open
question the whole app depends on.

- Set `"output_modalities": ["text"]`. Audio output is then not produced.
- Do **not** send an `audio.output` block at all. Documented gotcha: the service
  treats the presence of output audio configuration as an implicit request for
  audio capability and will start emitting audio tokens even when modalities say
  text. Omit `audio.output` and the `voice` field entirely.
- Set `"tool_choice": "required"`. Every response the model produces must be a
  function call. Combined with the `continue_waiting` no-op tool, the model
  always has a legal way to say "nothing to do here", so `required` never forces
  a spurious task or topic.

There is no `output_modalities: []`. Text is the floor. `tool_choice: required`
is what actually keeps text from being emitted as prose, and `realtime.py` logs
a loud warning if a `response.output_text.delta` or `response.output_audio.delta`
ever arrives, since that means the enforcement broke.

## 5. Audio format and buffer semantics

- Input format is declared, not assumed: `{"type": "audio/pcm", "rate": 24000}`.
  PCM is 16-bit signed little-endian, mono. 24 kHz remains the documented rate;
  `audio/pcmu` and `audio/pcma` also exist for telephony and are irrelevant here.
- Append chunks with:
  ```json
  { "type": "input_audio_buffer.append", "audio": "<base64 pcm16>" }
  ```
  Maximum 15 MB per single append — far above our ~20–40 ms chunks.
- `input_audio_buffer.commit` finalizes buffered audio as a user message.
  **With server VAD enabled we never send it** — the server commits on detected
  speech end. Manual commit is only for `turn_detection: null`.

## 6. Turn detection

Two modes, both living at `session.audio.input.turn_detection`:

**`server_vad`** — silence-based chunking. Parameters and defaults:

| field | default | meaning |
| --- | --- | --- |
| `threshold` | 0.5 | activation threshold 0.0–1.0; raise it in noisy rooms |
| `prefix_padding_ms` | 300 | audio retained before detected speech onset |
| `silence_duration_ms` | 500 | silence needed to call the turn ended |
| `create_response` | true | auto-create a response when the turn ends |
| `interrupt_response` | true | cut off an in-flight response on new speech |

**`semantic_vad`** — a model decides when the speaker is done, tuned by
`eagerness` (`low` / `auto` / `high`), with the same `create_response` /
`interrupt_response` switches but no threshold or silence duration.

Mapping the old UI sliders:

- "Microphone Sensitivity" → `threshold`. Note the sense is **inverted** from
  what the old label implied: a *higher* threshold means *less* sensitive. The
  Settings panel labels it "VAD threshold" with that stated inline rather than
  keeping the misleading old name.
- "Analysis Delay" → `silence_duration_ms`.

We keep `server_vad` as the default because those two dials are the ones the
spec asks to expose. `semantic_vad` is selectable in Settings and hides the two
numeric dials when chosen. We set `interrupt_response: false` — there is no
audio response to interrupt, and letting a half-finished tool call get cancelled
by the next utterance loses data.

## 7. Session duration limit

**60 minutes** for a GA Realtime session, raised from the 30-minute limit
earlier in GA and the 15 minutes of the preview era. The 19-minute auto-restart
in the old build is obsolete.

There is no server-side parameter to shorten the lifetime, and no way to extend
it. `session.created` carries an `expires_at`; we read it and schedule a restart
a configurable margin before it (default 120 s), rather than hard-coding a
number. If `expires_at` is absent we fall back to 60 minutes from connect.

Restart is a fresh socket plus a fresh `session.update`. Conversation context is
not carried across — acceptable here, because all durable state already lives in
SQLite and the UI, not in the model's context.

## 8. Prompting guide

The guide prescribes a labeled-section prompt rather than a prose paragraph. The
sections it names:

```
# Role and Objective
# Personality and Tone
# Language
# Reasoning
# Message Channels
# Preambles
# Verbosity
# Tools
# Unclear Audio
# Entity Capture
# Long Context Behavior
# Escalation
```

"Not every use case needs every section." `prompt.py` uses the subset that
applies to a silent listener and drops the conversational ones (Preambles,
Verbosity, Escalation), since we emit no speech at all.

The two pieces of guidance that most changed behavior here:

1. **The no-op wait tool is the guide's own recommended pattern.** Verbatim:
   "If the latest audio is silence, background noise, hold music, TV audio, side
   conversation, or speech not addressed to you, call `wait_for_user`." Our
   `continue_waiting` is exactly this, and the prompt now says so in those
   terms. The old build's `continue_waiting` was an afterthought; it is load
   bearing.
2. **"Only respond to clear audio or text."** The guide tells the model not to
   reason, preamble, or call tools on unintelligible audio. Adapted here: on
   unclear audio, call `continue_waiting` rather than guessing at a task.

The guide's suggested clarification behaviors ("Sorry, could you repeat that?")
are dropped — we cannot speak.

## 9. Speaker labels and manual responses

**The Realtime API takes mono and has no diarization.** The conversations guide
says, for PCM, "send 24 kHz mono audio"; nothing in the docs mentions stereo
input or speaker labels in realtime sessions. So attribution has to come from
us, and it can: loopback and microphone are separate streams until `audio.py`
mixes them. `speakers.py` measures which was carrying speech.

To get a label in front of the model *before* it responds, the session runs
with `create_response: false` and we drive the response ourselves:

1. `input_audio_buffer.speech_started` — `item_id`, `audio_start_ms`:
   "Milliseconds from the start of all audio written to the buffer during the
   session when speech was first detected", including `prefix_padding_ms`.
2. `input_audio_buffer.speech_stopped` — `item_id`, `audio_end_ms`. We keep the
   same clock (milliseconds of audio we have appended on this socket), look up
   the window and label it.
3. `input_audio_buffer.committed` — `item_id`. We send a
   `conversation.item.create` with a `system` message whose text is
   `[speaker: USER]`, `[speaker: OTHER PARTY]` or `[speaker: BOTH]`, then
   `response.create`.

What is documented and what is inferred:

- Documented: "If both `create_response` and `interrupt_response` are set to
  `false`, the model will never respond automatically but VAD events will still
  be emitted."
- Documented: `response.create` is how a client asks for a response.
- **Inferred:** that the server still *commits* the turn on its own with
  `create_response: false`. The reference says server VAD "commits
  automatically" and that committing "will not create a response", which
  together imply it, but no sentence states the combination. If turns stop
  arriving after this change, this is the first thing to check: the log will
  show `speech_stopped` events with no `committed` after them.
- `system` role message items with `input_text` content are listed in the
  client-events reference.

Only one response can run at a time; asking for a second is the error code
`conversation_already_has_active_response`. `realtime.py` tracks
`response.created` / `response.done`, holds a turn that ends mid-response, and
asks once more when the response finishes — one response then covers every turn
that was held.

`session.update` may change "any field except for `voice` and `model`" at any
time, which is what lets a role be toggled mid-call: `tools` and `instructions`
are simply resent.

## 10. Input transcription

Config lives at `session.audio.input.transcription`; `null` switches it off.

```json
"transcription": { "model": "gpt-transcribe" }
```

Current model ids: `gpt-transcribe`, `gpt-live-transcribe`,
`gpt-realtime-whisper`. The VAD guide says `gpt-live-transcribe` and
`gpt-realtime-whisper` require turn detection to be omitted or null, which rules
them out here, so the default is **`gpt-transcribe`**. The docs do not say in so
many words that `gpt-transcribe` works alongside `server_vad` — it is the one
left. The older Whisper-1 and GPT-4o transcription models are scheduled to shut
down on 2027-02-26. It is the `transcription_model` setting if it needs changing.

Events, matched to a turn by `item_id`:

- `conversation.item.input_audio_transcription.completed` — `item_id`,
  `content_index`, `transcript`.
- `conversation.item.input_audio_transcription.failed` — `item_id`, `error`.

"Ordering between completion events from different speech turns isn't
guaranteed." Transcript lines are therefore stored with the time the turn
*started*, not the time its text arrived, and read back in spoken order.

If the session errors on connect after turning Transcript on, switch the role
off: that sends `"transcription": null` and takes it out of the picture.

## 11. The debrief: Responses API with Structured Outputs

One non-streaming `POST https://api.openai.com/v1/responses`:

```json
{
  "model": "gpt-6.2-sol",
  "input": [
    { "role": "system", "content": "..." },
    { "role": "user", "content": "..." }
  ],
  "text": {
    "format": { "type": "json_schema", "name": "conversation_debrief",
                "strict": true, "schema": { } }
  },
  "max_output_tokens": 16000
}
```

- Strict mode: every property of every object is in `required`, and every
  object has `additionalProperties: false`. An optional field is a required
  field whose type allows null: `"type": ["string", "null"]`.
- The answer is in `output[]` → the item with `type: "message"` → `content[]` →
  the part with `type: "output_text"` → `text`. There is no top-level
  `output_text` in the raw JSON; that is an SDK convenience.
- A refusal is a content part of `type: "refusal"`. A truncated answer is
  `status: "incomplete"` with `incomplete_details.reason`. `debrief.py` raises
  on both rather than rendering what it got.
- The system prompt goes in `input` as a `system` item; that is the form every
  example in the Structured Outputs guide uses.

Text models listed on the models page: `gpt-6.3-astra` (flagship),
`gpt-6.2-sol` (balanced, the default here), `gpt-6.1-terra` (fast),
`gpt-6-luna` (most efficient). All four are offered in Settings.

## Sources

- https://developers.openai.com/api/docs/guides/realtime
- https://developers.openai.com/api/docs/guides/realtime-websocket
- https://developers.openai.com/api/docs/guides/realtime-conversations
- https://developers.openai.com/api/docs/guides/realtime-vad
- https://developers.openai.com/api/docs/guides/realtime-models-prompting
- https://developers.openai.com/api/reference/resources/realtime/client-events
- https://developers.openai.com/api/reference/resources/realtime/server-events
- https://developers.openai.com/api/docs/guides/realtime-transcription
- https://developers.openai.com/api/docs/guides/structured-outputs
- https://developers.openai.com/api/docs/models
- https://developers.openai.com/api/reference/resources/responses/methods/create
