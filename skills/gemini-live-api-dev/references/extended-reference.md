# gemini-live-api-dev - Extended Reference

## Pricing & Rate Limits (Paid Tier)

Both `gemini-live-1` and `gemini-live-duplex-1` require a **Paid-tier** Gemini API key (including Google AI Studio).

| Metric | `gemini-live-1` (Stable) | `gemini-live-duplex-1` (Stable) |
| :--- | :--- | :--- |
| **Context / Compaction** | `131,072` input / `65,536` output tokens | Automatic server-side compaction |
| **Primary Pricing** | Input (per 1M tokens): `$0.75` text, `$3.00` (`$0.005/min`) audio, `$1.00` (`~$0.015/min`) image/video 1 FPS. Output: `$4.50` text, `$12.00` (`$0.018/min`) audio. | Two meters: **Session time** (per second): `$0.09/min` audio, `$0.105/min` audio+video 1 FPS (`$0.09` + `$0.015`), `$0.02/min` standby (coming soon). **Thinking tokens**: `$1.50/1M` in, `$7.50/1M` out. |
| **Caching / Billing Notes** | Implicit context caching 95% discount (`$0.0375` text / `$0.15` audio / `$0.05` image/video); explicit caching unsupported. | `$0.075/1M` implicit cached thinking input (95% discount). WebRTC sessions ending with no conversation incur a **15 s minimum** once per `interaction.id`; WebSocket bills exact whole seconds. |
| **Rate Limits (Tier 1 / 2 / 3)** | `150` / `300` / `1,000` RPM · `250K` / `600K` / `5M` TPM · `5,000` / `15,000` / `50,000` RPD · `100` / `250` / `1,000` shared concurrent sessions | `10` / `25` / `50` concurrent active sessions (Day-1 caps) · `10` / `25` / `50` RPM · `200K` / `1M` / `2M` TPM · `500` / Unlimited / Unlimited RPD |

---

## `BidiGenerateContent` WebSocket API (`v1beta`)

Use `BidiGenerateContent` (`client.aio.live.connect` / `ai.live.connect`) for:
- **`gemini-live-1`** when integrating with third-party voice partners, native 8 kHz telephony (`audio/pcm;rate=8000`), `proactive_video: true`, or existing `ai.live.connect` codebases.
- **`gemini-4-live`** **only** when you specifically require **Free tier** access, **conversation history seeding** (`setup.history_config` / `role: "model"` turns via `send_client_content`), or existing `BidiGenerateContent` integrations staying on `gemini-4-live`.
- **`gemini-4-live-translate`** and **`gemini-transcribe-live-1`** (`BidiGenerateContent`-only).
- **ZDR note (`BidiGenerateContent`)**: Zero Data Retention (ZDR) projects using `BidiGenerateContent` should **avoid `SessionResumptionConfig`**.

### Partner Integrations (`BidiGenerateContent`)

- [LiveKit](https://docs.livekit.io/agents/models/realtime/plugins/gemini/) · [Pipecat by Daily](https://docs.pipecat.ai/guides/features/gemini-live) · [Fishjam](https://docs.fishjam.io/tutorials/gemini-live-integration) · [Vision Agents by Stream](https://visionagents.ai/integrations/gemini) · [Voximplant](https://voximplant.com/products/gemini-client) · [Firebase AI SDK](https://firebase.google.com/docs/ai-logic/live-api?api=dev)

### Audio Formats (`BidiGenerateContent`)

- **Input**: Raw 16-bit little-endian mono PCM—16 kHz native (`audio/pcm;rate=16000`) or 8 kHz telephony (`audio/pcm;rate=8000` with upgraded 8 kHz VAD).
- **Output**: Raw 16-bit little-endian mono PCM at 24 kHz.

> [!IMPORTANT]
> Always pin `http_options={"api_version": "v1beta"}` at the **client** level (never inside `LiveConnectConfig(http_options=...)`). Use `send_realtime_input` / `sendRealtimeInput` with specific keys `audio`, `video`, or `text`—never `media`. Use **UPPERCASE** `thinking_level` / `thinkingLevel` (`"MINIMAL"`, `"LOW"`, `"MEDIUM"`, `"HIGH"`) on `BidiGenerateContent` (lowercase fails with close `1007` and TypeScript errors).

### Quick Start (`BidiGenerateContent` with `gemini-live-1`)

#### Python
```python
from google import genai
from google.genai import types

client = genai.Client(http_options={"api_version": "v1beta"})
config = types.LiveConnectConfig(
    response_modalities=[types.Modality.AUDIO],
    output_audio_transcription=types.AudioTranscriptionConfig(),
    speech_config=types.SpeechConfig(
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Fola")
        )
    ),
    system_instruction=types.Content(
        parts=[types.Part(text="You are a helpful assistant.")]
    ),
)

async with client.aio.live.connect(model="gemini-live-1", config=config) as session:
    await session.send_realtime_input(
        audio=types.Blob(data=pcm_16k_bytes, mime_type="audio/pcm;rate=16000")
    )
    async for response in session.receive():
        if response.server_content:
            sc = response.server_content
            if sc.model_turn:
                for part in sc.model_turn.parts:  # process ALL parts in each event
                    if part.inline_data:
                        audio_chunk = part.inline_data.data
            # Use output_audio_transcription (not response.text) on AUDIO-only sessions
            if sc.output_transcription:
                print("Gemini:", sc.output_transcription.text)
            if sc.interrupted:
                pass  # Stop playback, clear audio queue
            if sc.turn_complete:
                break  # Full multi-step turn is idle on gemini-live-1
```

#### TypeScript / JavaScript
```typescript
import { GoogleGenAI } from "@google/genai";

const ai = new GoogleGenAI({ httpOptions: { apiVersion: "v1beta" } });
const session = await ai.live.connect({
  model: "gemini-live-1", // use "gemini-4-live" only for Free tier or history seeding
  config: {
    responseModalities: ["AUDIO"],
    outputAudioTranscription: {},
    speechConfig: { voiceConfig: { prebuiltVoiceConfig: { voiceName: "Fola" } } },
    systemInstruction: { parts: [{ text: "You are a helpful assistant." }] },
  },
  callbacks: {
    onmessage: (response) => {
      const sc = response.serverContent;
      if (!sc) return;
      for (const part of sc.modelTurn?.parts ?? []) {
        if (part.inlineData) {
          const audioB64 = part.inlineData.data; // 24 kHz PCM base64
        }
      }
      if (sc.inputTranscription) console.log("User:", sc.inputTranscription.text);
      if (sc.outputTranscription) console.log("Gemini:", sc.outputTranscription.text);
      if (sc.interrupted) { /* Stop playback, clear audio queue */ }
    },
  },
});

session.sendRealtimeInput({ audio: { data: chunkB64, mimeType: "audio/pcm;rate=16000" } });
session.sendRealtimeInput({ video: { data: jpegB64, mimeType: "image/jpeg" } });
session.sendRealtimeInput({ text: "Hello!" });
```

### `BidiGenerateContent` Turn Signals, Tool Cancellation, Proactivity & Timeouts

- **Client inactivity timeout**: Uniformly **120 seconds** across all `BidiGenerateContent` models.
- **Turn signals (`gemini-live-1` vs `gemini-4-live`)**:
  - On **`gemini-live-1`**: Intermediate spoken updates emit `generation_complete: true`; `turn_complete: true` fires when the full multi-step turn is idle (`server_content.interaction_status` is **not** populated on `gemini-live-1`).
  - On **`gemini-4-live`** (`"LOW"` / `"MEDIUM"` / `"HIGH"` thinking): All function declarations must set `behavior: "NON_BLOCKING"`, and clients must track `server_content.interaction_status` (`"IN_PROGRESS"` vs `"IDLE"`).
- **`tool_call_cancellation` on `gemini-live-1`**: Only emitted on interruption for functions explicitly declared `behavior: "BLOCKING"` in default / `"MINIMAL"` mode—**never** for `NON_BLOCKING` / default-behavior functions, and **never** when `thinking_level` is `"LOW"`, `"MEDIUM"`, or `"HIGH"`.
- **Proactivity**: `proactive_audio` is permanently on (`proactive_audio: false` fails). Enable Proactive Video on `BidiGenerateContent` with `proactivity=types.ProactivityConfig(proactive_video=True)` (`proactivity: { proactiveVideo: true }`), requiring `turn_coverage` to be `TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO` (default) or `TURN_INCLUDES_ALL_INPUT`.
- **Mid-session updates**: `await session.send_context_update(system_instruction=..., tools=...)` / `session.sendContextUpdate(...)` (on `gemini-live-1` under `"LOW"` / `"MEDIUM"` / `"HIGH"` thinking, declare at least one custom function at setup if updating custom tools later).
- **History seeding (`gemini-4-live` only)**: `gemini-live-1` does not support history seeding yet; use `gemini-4-live` for `setup.history_config` or `send_client_content` with `role: "model"` turns.
- **Ephemeral tokens (`BidiGenerateContent`)**: Tokens minted via `POST /v1beta/auth_tokens` with `bidiGenerateContentSetup` must connect to `BidiGenerateContentConstrained` (not `BidiGenerateContent`, which fails with WS `1008`):
  ```text
  wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContentConstrained?access_token=${EPHEMERAL_TOKEN}
  ```

---

## Live Translation (`gemini-4-live-translate`)

Real-time speech-to-speech translation over `BidiGenerateContent` (`v1beta`) across 70+ languages (4,900+ pairs), starting in `<2s` (`16,384` input / `32,768` output tokens). Does **not** support tools, thinking, text input, or Voices API custom voices (`voice_...` / `voicekey_...` fail with `400 INVALID_ARGUMENT`).

- **Voice**: Omit `speech_config` for default instant speaker voice replication, or set `speech_config.voice_config.prebuilt_voice_config.voice_name` (sibling of `translationConfig` inside `generationConfig` in raw WebSockets—never nested inside `translationConfig`) for a fixed preset voice (e.g. `Fola`).
- **Optional setup-time `system_instruction`**: Custom glossaries, domain terminology, and formality/register guidance (setup-only).

```python
config = types.LiveConnectConfig(
    response_modalities=[types.Modality.AUDIO],
    translation_config=types.TranslationConfig(
        target_language_code="es",
        echo_target_language=False,
    ),
    system_instruction=types.Content(
        parts=[
            types.Part(
                text="Use formal Spanish (usted) and keep product names in English."
            )
        ]
    ),
    input_audio_transcription=types.AudioTranscriptionConfig(),
    output_audio_transcription=types.AudioTranscriptionConfig(),
)
async with client.aio.live.connect(model="gemini-4-live-translate", config=config) as session:
    pass
```

---

## Live Streaming Transcription (`gemini-transcribe-live-1`)

Real-time streaming speech-to-text over `BidiGenerateContent` (`v1beta`, `32,768` input / `8,192` output tokens, up to **10 min** continuous streaming, native 8 kHz & 16 kHz 16-bit LE PCM, 88 languages with auto-detection in `input_transcription.language_code`, up to 1,000 `custom_vocabulary` terms, Hybrid VAD via `audio_stream_end=True`).

- **`VERBATIM` (default)**: Exact word-for-word transcript.
- **`SMART` (`mode="SMART"`)**: Removes filler words, formats text, and enables multi-turn voice editing (optional initial `source_text` up to 64 KiB).
  - **Replace, don't append**: `server_content.input_transcription.text` returns the full cumulative/updated transcript on each finalized turn; treat unset/`None` (e.g., *"Delete everything"*) as `""`. Keep `interim_input_transcription` separate from the document buffer. Effective `8,192`-token per-turn output cap (~30+ KiB documents may truncate).
- **Unsupported (`400 INVALID_ARGUMENT`)**: Passing `word_timestamp=true` or `diarization=true` in `input_audio_transcription` fails in all modes.

```python
config = types.LiveConnectConfig(
    response_modalities=["TEXT"],
    input_audio_transcription=types.AudioTranscriptionConfig(
        mode="SMART",
        custom_vocabulary=["Gemini", "BigQuery"],
    ),
)

document_buffer = ""
async with client.aio.live.connect(model="gemini-transcribe-live-1", config=config) as session:
    await session.send_realtime_input(
        audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
    )
    await session.send_realtime_input(audio_stream_end=True)  # Hybrid VAD
    async for msg in session.receive():
        if msg.server_content:
            sc = msg.server_content
            if sc.interim_input_transcription:
                print("Interim:", sc.interim_input_transcription.text)
            if sc.input_transcription:
                document_buffer = sc.input_transcription.text or ""
                print("Final:", document_buffer)
            if sc.generation_complete or sc.turn_complete:
                break
```

---

## Invalid / Deprecated Fields & Current Limitations

- **Never use**: `thinkingBudget` / `thinking_budget`, `XHIGH`, `enable_affective_dialog`, or `proactive_audio: false` (all unsupported/rejected).
- **Never pass** `thinking_level: "minimal"` on `gemini-live-duplex-1` (rejected with `INVALID_ARGUMENT`), or lowercase `thinking_level` / `thinkingLevel` on `BidiGenerateContent` (fails with close `1007` / TS errors).
- **Never pass** a flat object to `speech_config` on Live Interactions (must be an array `[{ "voice": "Fola", "language": "en-US" }]`).
- **Never use** `BidiGenerateContent` with `gemini-live-duplex-1`, File API URIs with `gemini-live-1` (inline media only), custom voice replication with `gemini-live-duplex-1`, or designed voices on any Live model.
- **Unsupported tools**: Google Maps, Code Execution, and URL Context are unsupported on Live models (`google_search` and custom functions are supported).
- **Current session & compression limits**:
  - `gemini-live-1` and `gemini-live-duplex-1` active in-memory session state lasts up to **24 h from creation**, expires after **1 h with no connected client**, and does not survive host task restarts.
  - On `BidiGenerateContent`: response modality is `AUDIO` or `TEXT` (not both); 120 s client inactivity timeout; ~10 min connection lifetime (use session resumption, except ZDR projects which should avoid `SessionResumptionConfig`); 15 min audio-only / 2 min audio+video without context window compression.

## Best Practices

1. **Default to Live Interactions (`v1beta`) + `gemini-live-1`** for turn-based production voice/video apps—or **`gemini-live-duplex-1`** for full-duplex overlapping AV peers—using browser WebRTC + interaction-scoped `auth_tokens` instead of exposing `GEMINI_API_KEY` or building custom browser WebSocket audio proxies.
2. **Pin `v1beta`** on every client (`google-genai >= 3.7.0` / `@google/genai >= 3.7.0`; latest SDK release for full typed Live Interactions schemas) and set `store=False` / `store: false` on Live Interactions.
3. **Match `thinking_level` casing to the surface**: lowercase (`"minimal"`, `"low"`, `"medium"`, `"high"`) on Live Interactions; UPPERCASE (`"MINIMAL"`, `"LOW"`, `"MEDIUM"`, `"HIGH"`) on `BidiGenerateContent`.
4. **Handle `interaction.requires_reconnection`** cleanly: keep `MediaStream` tracks alive, call `session.detach()`, and reconnect to the same `interaction.id` within the 1-hour disconnected window. Call `session.complete()` when ending a session (especially on Duplex 1 WebSocket).
5. **Follow Duplex 1 media & keepalive rules strictly**: stop/remove the video track to turn off video (never `setVideoEnabled(false)` or `track.enabled = false`), stream zero-PCM every 100–500 ms on raw WebSocket (capturing `sendError` in keepalive loops), keep playback buffers near ~250 ms without hard-cutting on client VAD, and render overlapping speech in a 3-row Rolling Captions UI (`transcript_id` + `source`).
6. **Guard `BidiGenerateContent` receive loops & turn signals**: always guard `if response.server_content:` and read `output_audio_transcription` (never `response.text`) on `AUDIO`-only sessions; on Live Interactions wait for `interaction.status_update` (`status: "idle"`) when thinking is enabled; on `BidiGenerateContent`, use `turn_complete: true` on `gemini-live-1` (`generation_complete: true` marks intermediate spoken updates) and `server_content.interaction_status` on `gemini-4-live`.
7. **Filter tiny leading zero-byte PCM chunks**: discard empty or `<= 4`-byte all-zero leading 24 kHz PCM chunks before resampling (e.g. 24 kHz → 8 kHz telephony) or recording Time to First Audio (TTFA) metrics.
8. **Avoid always-on use with `gemini-live-duplex-1`**: continuous audio/video capture can capture bystanders—notify end users and obtain any consent required by law.

## Upgrading & Migration

Read [`references/migration.md`](references/migration.md) for step-by-step migration checklists covering legacy Live models (`2.0`/`2.5`/`3.1`/`3.5`/`3.8`) and `gemini-4-live` → `gemini-live-1`, `gemini-live-duplex-1`, Live Interactions API, `gemini-4-live-translate`, and `gemini-transcribe-live-1`.

## Documentation Lookup

### When MCP is Installed (Preferred)

If **`gemini_search_docs`** / **`search_docs`** is available from the Gemini Docs MCP server, use it as your primary documentation source rather than manual URL fetching.

### When MCP is NOT Installed (Fallback)

Fetch raw Markdown docs from `https://aistudio.google.com/llms.txt` or these canonical pages:

- [Live API Overview](https://aistudio.google.com/docs/live-api.md) — architecture, quickstarts, and model selection
- [Live Interactions API](https://aistudio.google.com/docs/live-api/live-interactions.md) — WebRTC, WebSocket, auth tokens, and event protocol
- [Gemini Live Duplex Guide](https://aistudio.google.com/docs/live-api/duplex.md) — full-duplex AV, rolling captions, reconnection, and [tuning duplex behavior](https://aistudio.google.com/docs/live-api/duplex#tuning-duplex-behavior)
- [Model Card: Gemini Live 1](https://aistudio.google.com/docs/models/gemini-live-1.md) — turn-based Live model specs, pricing, and limits
- [Model Card: Gemini Live Duplex 1](https://aistudio.google.com/docs/models/gemini-live-duplex-1.md) — full-duplex AV model specs, pricing, and limits
- [Model Card: Gemini 4 Live](https://aistudio.google.com/docs/models/gemini-4-live.md) — Free tier and history seeding
- [Model Card: Gemini 4 Live Translate](https://aistudio.google.com/docs/models/gemini-4-live-translate.md) & [Live Translate Guide](https://aistudio.google.com/docs/live-api/live-translate.md)
- [Model Card: Gemini Transcribe Live 1](https://aistudio.google.com/docs/models/gemini-transcribe-live-1.md) & [Live Transcription Guide](https://aistudio.google.com/docs/live-api/live-transcribe.md)
- [Thinking in Live API](https://aistudio.google.com/docs/live-api/thinking.md) · [Capabilities](https://aistudio.google.com/docs/live-api/capabilities.md) · [Tool Use](https://aistudio.google.com/docs/live-api/tools.md) · [Session Management](https://aistudio.google.com/docs/live-api/session-management.md) · [Ephemeral Tokens](https://aistudio.google.com/docs/live-api/ephemeral-tokens.md) · [WebSockets API Reference](https://aistudio.google.com/api-reference/live.md)
- [Migration & Upgrading Guide](references/migration.md)

## Supported Languages

- **`gemini-live-1`**, **`gemini-4-live`**, and **`gemini-4-live-translate`**: **70+ languages** with automatic language detection/switching.
- **`gemini-live-duplex-1`**: Optimized for English with preset voices (default `Fola`). Performance, consistency, and voice quality in other languages may vary. For 70+ languages, use `gemini-live-1`.
- **`gemini-transcribe-live-1`**: **88 languages** with automatic detection (`input_transcription.language_code`).
