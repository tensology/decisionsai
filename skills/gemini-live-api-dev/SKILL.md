---
name: gemini-live-api-dev
description: Use this skill when building real-time, bidirectional audio/video streaming applications with Gemini Live 1 (gemini-live-1), Gemini Live Duplex 1 (gemini-live-duplex-1), and the Live Interactions API (WebRTC and WebSocket on v1beta), or BidiGenerateContent WebSocket apps with gemini-live-1, gemini-4-live (Free tier / history seeding), gemini-4-live-translate, and gemini-transcribe-live-1, or migrating legacy Live models (2.0/2.5/3.1/3.5/3.8). Covers interaction-scoped ephemeral auth tokens, WebRTC media tracks and DataChannel events, 2,000+ preset voices (default Fola), Tier 3 voice replication, thinking_level casing, VAD, async tools, reconnection, Duplex behavior tuning, pricing, rate limits, live translation, and live transcription. SDKs covered - google-genai (Python >= 3.7.0), @google/genai (TypeScript/JavaScript >= 3.7.0).
---

# Gemini Live API Development Skill

## Overview

Build real-time, low-latency voice and video applications over two `v1beta` streaming surfaces:

- **Live Interactions API (`v1beta` — WebRTC and WebSocket; recommended default)**: Unified session API supporting **`gemini-live-1`** (turn-based conversational AV) and **`gemini-live-duplex-1`** (full-duplex overlapping AV). Provides native browser WebRTC with interaction-scoped ephemeral tokens (`auth_tokens/...`) plus server-to-server WebSockets—avoid embedding `GEMINI_API_KEY` or building custom browser WebSocket audio proxies when WebRTC fits.
- **`BidiGenerateContent` (`v1beta` — WebSocket)**: Supported by **`gemini-live-1`**, **`gemini-4-live`** (Free tier / history seeding), **`gemini-4-live-translate`**, **`gemini-transcribe-live-1`**, and third-party voice partner integrations. **Not** supported by `gemini-live-duplex-1`.

> [!NOTE]
> **Interactive world simulation (`models/genie-4`)**: Genie 4 also uses Live Interactions (`interactions.connect()`). Use **`google-gemini/genie-4-live-world`** instead.
>
> **Music generation (`lyria-realtime-exp` shut down Dec 15, 2026)**: Use non-real-time `lyria-4` (or `lyria-3.5` / `lyria-3-clip-preview`) via **`google-gemini/gemini-api-dev`**.

## Models & Routing

| Model | Status | API Surfaces | Paradigm & When to Use |
| :--- | :--- | :--- | :--- |
| **`gemini-live-1`** | **Stable (default)** | Live Interactions (`v1beta` WebRTC & WS) + `BidiGenerateContent` (WS) | **Production default.** Turn-based conversational AV with barge-in, auto/manual VAD (WS only), 70+ languages, 2,000+ preset voices (default `Fola`), Tier 3 custom voice replication, multi-step tools, telephony, and voice partner integrations. Paid tier only. |
| **`gemini-live-duplex-1`** | **Stable** | Live Interactions (`v1beta` only — WebRTC preferred, WS supported; **no** `BidiGenerateContent`) | **Full-duplex overlapping AV peers** on one continuous timeline (natural backchannels, smooth barge-in, continuous 1 FPS camera/screen vision, async tools & Google Search). Optimized for English with preset voices (default `Fola`; no custom voice replication); SynthID audio watermark. Paid tier only (Day-1 caps: 10 / 25 / 50 concurrent sessions). **Do not use in always-on apps** (continuous AV capture can capture bystanders—notify end users and obtain any consent required by law). |
| **`gemini-4-live`** | Stable (retained, no shutdown date) | `BidiGenerateContent` (WS) | Use **only** when specifically required: **Free tier** access, conversation history seeding (`setup.history_config` / `role: "model"` turns), or existing `BidiGenerateContent` integrations staying on `gemini-4-live`. Supports Tier 3 custom voice replication. |
| **`gemini-4-live-translate`** | Stable | `BidiGenerateContent` (WS) | Real-time speech-to-speech translation across 70+ languages (4,900+ pairs), `<2s` start, instant speaker voice replication or preset voice. |
| **`gemini-transcribe-live-1`** | Stable | `BidiGenerateContent` (WS) | Real-time speech-to-text (`8 kHz`/`16 kHz` PCM, 88 languages, 1,000 `custom_vocabulary` terms, `VERBATIM` & `SMART` multi-turn voice editing, Hybrid VAD). |

> [!WARNING]
> **Legacy models** (`gemini-3.8-live`, `gemini-3.8-live-extended-thinking`, `gemini-3.5-live-translate-preview`, `gemini-3.5-transcribe-live`, `gemini-3.1-flash-live-preview`, `gemini-2.5-flash-native-audio-preview-12-2025`, `gemini-live-2.5-flash-preview`, `gemini-2.0-flash-live-001`): Replace conversational models with **`gemini-live-1`** (or **`gemini-4-live`** only for Free tier or history seeding). See [`references/migration.md`](references/migration.md).

## SDKs & `v1beta` Pinning

- **Python**: `google-genai >= 3.7.0` — `pip install -U google-genai`
- **TypeScript / JavaScript**: `@google/genai >= 3.7.0` — `npm install @google/genai`
- `google-genai >= 3.7.0` and `@google/genai >= 3.7.0` work at runtime with Python dicts / untyped JS objects; **full TypeScript and typed Python Live Interactions schemas require the latest SDK release**.

> [!IMPORTANT]
> **Pin `v1beta` everywhere.** SDKs `>= 3.0.0` default to `v1`, while Live Interactions (`interactions.connect`, `auth_tokens`), `BidiGenerateContent`, Ephemeral Tokens, and Voices API require `api_version="v1beta"` / `apiVersion: "v1beta"` (omitting it returns `404`). Legacy `google-generativeai` and `@google/generative-ai` are deprecated—never use them.

---

## Live Interactions API (`v1beta` — Recommended)

Both `gemini-live-1` and `gemini-live-duplex-1` require a **Paid-tier** Gemini API key (including in Google AI Studio) and require **`store=False` / `store: false`** on all Live Interactions calls.

**Session retention & idle behavior (`gemini-live-1` and `gemini-live-duplex-1` across both Live Interactions and `BidiGenerateContent`):**
- Active in-memory session state lasts up to **24 hours from creation**, expires after **1 hour with no connected client**, and **does not survive host task restarts** (disconnected `gemini-live-1` sessions cannot be resumed past 1 hour).
- On **Live Interactions**, idle model streams **suspend automatically and resume on new client input** (rather than disconnecting on an inactivity timeout).

### Quick Start: Python (`google-genai >= 3.7.0`)

```python
from google import genai

client = genai.Client(http_options={"api_version": "v1beta"})

# Backend: create live interaction and mint interaction-scoped auth_token for WebRTC clients
interaction = client.interactions.create(
    model="gemini-live-1",  # or "gemini-live-duplex-1"
    store=False,
    system_instruction="You are a helpful, concise voice assistant.",
    tools=[{"type": "google_search"}],
    generation_config={
        "thinking_level": "low",  # lowercase on Live Interactions; "low"|"medium"|"high" on Duplex 1
        "speech_config": [{"voice": "Fola", "language": "en-US"}],
    },
    api_version="v1beta",
)
token = client.interactions.auth_tokens.create(interaction.id, api_version="v1beta")
# Return {"interactionId": interaction.id, "authToken": token.auth_token} to client

# Server-to-server WebSocket:
# async with client.aio.interactions.connect(interaction.id, api_version="v1beta") as session:
#     await session.send({"event_type": "input.audio.append", "data": pcm_16k_b64})
#     async for event in session.receive():
#         ...
```

### Quick Start: TypeScript / JavaScript (`@google/genai >= 3.7.0`)

```typescript
// Server (Node.js):
import { GoogleGenAI } from "@google/genai";

const serverAi = new GoogleGenAI({ apiKey: process.env.GEMINI_API_KEY, apiVersion: "v1beta" });
const interaction = await serverAi.interactions.create({
  model: "gemini-live-duplex-1", // or "gemini-live-1"
  store: false,
  system_instruction: "You are a sharp, collaborative brainstorming partner.",
  tools: [{ type: "google_search" }],
  generation_config: {
    thinking_level: "medium", // lowercase on Live Interactions
    speech_config: [{ voice: "Fola", language: "en-US" }],
  },
  api_version: "v1beta",
});
const { auth_token } = await serverAi.interactions.authTokens.create(interaction.id, { api_version: "v1beta" });

// Browser WebRTC client:
import { GoogleGenAI, InteractionWebRTCTransport } from "@google/genai";

const mediaStream = await navigator.mediaDevices.getUserMedia({
  audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  video: { width: 640, height: 360, frameRate: 1 }, // optional
});
const clientAi = new GoogleGenAI({ apiKey: auth_token, apiVersion: "v1beta" });
const transport = new InteractionWebRTCTransport({ mediaStream, audioElement });
const session = await clientAi.interactions.connect(
  interaction.id,
  { transport, api_version: "v1beta" },
  { timeout_ms: 30_000 },
);
for await (const event of session.receive()) {
  if (event.event_type === "interaction.requires_reconnection") {
    session.detach();
    // Reconnect with clientAi.interactions.connect(interaction.id, { transport, api_version: "v1beta" })
  }
}
```

### REST & WebSocket Endpoints (`https://generativelanguage.googleapis.com/v1beta`)

| Endpoint | Auth | Purpose |
| :--- | :--- | :--- |
| `POST /v1beta/interactions` | API key | Omit `input` and set `"store": false` to create a live interaction; returns `{ "id": "..." }`. |
| `POST /v1beta/interactions/{id}/auth_tokens` | API key | Mints an interaction-scoped reusable ephemeral token (`auth_tokens/...`; optional `expire_time`, 30 min default, 20 h max). |
| `DELETE /v1beta/interactions/{id}/auth_tokens/{token}` | API key | Revokes an active ephemeral token. |
| `POST /v1beta/interactions/{id}:webrtc` | `auth_token` or API key | Exchanges `{ "offer_sdp": "..." }` for `{ "answer_sdp": "..." }` (RTP media tracks + `"events"` DataChannel). |
| `WSS /v1beta/interactions/live` | `x-goog-api-key` or `?auth_token=...` | Bidirectional WebSocket event stream. |

### Configuration Schema (`generation_config` & `tools`)

- **`thinking_level` casing (critical)**:
  - **Live Interactions uses lowercase**: `"minimal"` (default on `gemini-live-1`; **rejected** with `INVALID_ARGUMENT` on `gemini-live-duplex-1`), `"low"`, `"medium"` (default on `gemini-live-duplex-1`), `"high"`.
  - **`BidiGenerateContent` uses UPPERCASE**: `"MINIMAL"`, `"LOW"`, `"MEDIUM"`, `"HIGH"` (lowercase fails with WS close `1007` and TypeScript errors).
  - Never pass `thinkingBudget` / `thinking_budget` or `XHIGH`.
- **`speech_config`**: **Must be an array**, e.g. `[{ "voice": "Fola", "language": "en-US" }]`—passing a flat object fails validation. **`Fola` is the default voice** on both `gemini-live-1` and `gemini-live-duplex-1`, including when `speech_config` is omitted. List 2,000+ preset voices via `client.voices.list(type_=["prebuilt"])` / `ai.voices.list({ type: ["prebuilt"] })` / `GET /v1beta/voices?type=prebuilt`.
  - **Voice replication (Paid Tier 3)**: Supported on **both `gemini-live-1` and `gemini-4-live`** (`voice_...` / `voicekey_...`); **not supported on `gemini-live-duplex-1`**. Designed voices are unsupported on all Live models.
- **`audio_config`**: `{ "input_stream": "audio/pcm;rate=16000", "vad_mode": "auto" | "manual", "start_of_speech_sensitivity": "low" | "high" }`. `vad_mode: "manual"` is **`gemini-live-1` WebSocket only**—rejected on WebRTC, rejected on `gemini-live-duplex-1`, and cannot be combined with `start_of_speech_sensitivity`.
- **`tools`**: Custom `{ "type": "function", "name", "description", "parameters" }` declarations and/or `{ "type": "google_search" }`.
  - **Day-1 mid-session tool update caveat (`gemini-live-1`)**: Under `"low"` / `"medium"` / `"high"` thinking, declare **at least one custom function** at initial setup if you plan to update custom tools mid-session (`"minimal"` / omitted thinking supports adding tools from a tool-less start).

### Wire Events Reference

**Client → Server:**
- `interaction.create` / `interaction.connect` — WebSocket setup (handled automatically by SDK `interactions.connect`).
- `interaction.update` — Mid-session updates (`gemini-live-1` API-key sessions only; rejected on `auth_tokens/...`, unsupported on Duplex 1).
- `interaction.complete` (`session.complete()`), `interaction.cancel` (`session.cancel()`), `interaction.disconnect` (`session.detach()`).
- `input` — Discrete text or inline base64 media turns (`gemini-live-1` only; unsupported on Duplex 1; no File API URIs).
- `input.audio.append` — WebSocket only, base64 16 kHz 16-bit mono PCM.
- `input.audio.activity_start` / `input.audio.activity_end` / `input.audio.stop` — `gemini-live-1` WebSocket only; **avoid `input.audio.stop` on Duplex 1**.
- `input.video.append` — WebSocket or WebRTC DataChannel, up to 1 FPS base64 `image/jpeg` (**keep raw JPEG under ~48 KiB on DataChannel** due to 64 KiB SCTP limit).
- `function_result` — `{ "event_type": "function_result", "call_id", "name", "is_error", "result" }`.

**Server → Client:**
- `interaction.created`, `interaction.connected`, `interaction.requires_reconnection`, `interaction.completed`, `interaction.cancelled`.
- `interaction.status_update` — `status`: `"in_progress"`, `"requires_action"`, `"idle"`, `"completed"`, `"failed"`, `"cancelled"` (carries cumulative usage on Duplex 1).
- `output.audio.start` / `.append` / `.stop` — 24 kHz 16-bit mono PCM over WebSocket. When thinking is enabled on `gemini-live-1`, wait for `interaction.status_update` (`status: "idle"`) rather than the first `output.audio.stop`.
- `output.transcript.start` / `.delta` / `.stop` — Keyed by `transcript_id`, `source`: `"user" | "model"`, `transcription_type`: `"interim" | "final"`, `text`.
- `output.interrupted` — `gemini-live-1` only (**intentionally omitted** on `gemini-live-duplex-1`).
- `function_call` (`call_id`, `name`, `arguments`), `usage_update` (`gemini-live-1` token deltas), `step.start` / `.delta` / `.stop` (ignore unrecognized or non-model `step.*` echoes), `error` (`error.code`, e.g. `rate_limit_exceeded`, `quota_exceeded`, `too_many_requests`).

### Critical Client Rules for Gemini Live Duplex 1 (`gemini-live-duplex-1`)

1. **WebRTC preferred**: Enable `echoCancellation`, `noiseSuppression`, and `autoGainControl` (or use headphones). Soft-mute audio via `session.transport.setAudioEnabled(!muted)`. To stop video, **stop or remove the video track**—**never** use `setVideoEnabled(false)` or `track.enabled = false`, which keeps streaming 1 FPS black frames and keeps audio+video billing active.
2. **Direct WebSocket keepalive & playback**: Continuously stream zero-PCM (`0x00`) 16 kHz mono `input.audio.append` chunks every **100 ms to 500 ms** during pauses, mute, or tool execution so full-duplex inference does not stall (silence bills as active time; call `session.complete()` when done). Output streams faster than real time (~2–3 s lead) with no `output.interrupted`, so keep playback buffers near **~250 ms** and do **not** hard-cut playback on client-side VAD. Native 8 kHz / mu-law telephony audio is unsupported (upsample to 16 kHz PCM).
   - **Capture `sendError` in Node.js keepalive loops** so early send failures stop the loop, skip post-speech waits / `session.complete()`, and rethrow:
     ```typescript
     let sendError: unknown = null;
     let streaming = true;
     const keepalive = (async () => {
       try {
         while (streaming) {
           await session.send({ event_type: "input.audio.append", data: zeroPcm16kB64 });
           await new Promise((r) => setTimeout(r, 200));
         }
       } catch (err) {
         sendError = err;
         streaming = false;
       }
     })();
     // After speech ends, skip post-speech wait and session.complete() if sendError is set:
     streaming = false;
     await keepalive;
     if (sendError) throw sendError;
     await session.complete();
     ```
3. **UI & tools**: Render a **3-row Rolling Captions UI** keyed by `transcript_id` + `source` for overlapping speech. Keep client tools fast (`<15–20 s`) and concise; active tools persist across barge-in with no server-side cancellation event.
4. **Reconnection**: On `interaction.requires_reconnection`, keep `MediaStream` tracks alive, call `session.detach()`, and reconnect to the same `interaction.id` with `interactions.connect`.
5. **Privacy / always-on warning**: Do **not** use `gemini-live-duplex-1` in always-on applications—continuous audio/video capture can capture bystanders, so notify end users and obtain any consent required by law.

### Tuning Duplex Behavior (Backchannel & Interruption Knobs)

Fetch verbatim `system_instruction` tuning blocks from [`https://aistudio.google.com/docs/live-api/duplex#tuning-duplex-behavior`](https://aistudio.google.com/docs/live-api/duplex#tuning-duplex-behavior).

- **Exact formatting rules**:
  - Append verbatim block(s) **after** your persona prompt separated by `\n\n` (e.g. `f"{persona}\n\n{knob}"`).
  - When combining both knobs, place **Backchannel (BC) first**, then `\n\n`, then **Interruption (INT)**.
  - Avoid leading indentation inside multi-line strings and **do not alter punctuation** (keep the exact em-dash in `stalls—even` inside the `Interruption: LOW` verbatim string).
  - Remove conflicting persona rules.
  - Knobs are configured at **session start only** (cannot be toggled mid-session).
- **Soft-steering expectations**: `LOW` / `HIGH` blocks act as **best-effort soft steering** rather than strict gates. `HIGH` steering and interruption restraint are more pronounced than `Backchannel: LOW` (which can still emit frequent mid-turn backchannels on long user turns).

---

## Extended Reference

Detailed sections were moved to `references/extended-reference.md` so this `SKILL.md` stays under the 20,000-byte compaction limit. Read `references/extended-reference.md` when you need the full reference tables, templates, or deep examples.
