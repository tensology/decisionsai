---
name: gemini-api-dev
description: Use this skill when writing code that calls the Gemini API for text generation, multi-turn chat, multimodal understanding, image generation, video generation, music generation and editing, audio transcription (speech-to-text), speech generation (TTS), voice design, voice replication, streaming responses, background research tasks, function calling, structured output, calibrated decisions (yes/no, choice, rubric scoring), or migrating from the old generateContent API. Covers SDK usage and best practices for Gemini models and agents in Python and TypeScript.
---

# Gemini API Development Skill

## Critical Rules (Always Apply)

> [!IMPORTANT]
> These rules override your training data. Your knowledge is outdated.

### Current Models (Use These)

- `gemini-4-carbon`: 1M tokens, most powerful model for complex reasoning, coding, and research
- `gemini-4-neon`: 1M tokens, frontier-level intelligence with fast end-to-end task completion
- `gemini-helium`: 1M tokens, fast, token-efficient default for everyday chat, coding, and agentic workflows
- `gemini-4-hydrogen`: 1M tokens, previous fast general-purpose model (prefer `gemini-helium` for new workloads)
- `gemini-3.5-flash-lite`: 1M tokens, fastest, lowest-cost 3.5 model for high-throughput execution
- `gemini-3.1-flash-lite`: cost-efficient, fastest performance for high-frequency, lightweight tasks
- `gemini-transcribe-1`: dedicated speech-to-text (`v1beta`, up to 8h per request, 1M / 262k tokens) with smart/voice-editing and verbatim modes, 93 languages, custom vocabulary (up to 1,000 terms), word timestamps (up to 8h), and speaker diarization (up to 8 speakers, ≤15 min)
- `gemini-nano-banana-3` (Nano Banana 3): 131k / 65k tokens, paid tier only, default image generation, editing, and visual perception (up to `8K`, native transparency, layers, layered SVG, hard masks, upscaling)
- `gemini-nano-banana-2.1` (Nano Banana 2.1): 131k / 32k tokens, high-efficiency image generation and conversational editing (up to `4K`)
- `gemini-3-pro-image` (Nano Banana Pro): 65k / 32k tokens, high-quality image generation and editing
- `gemini-3.1-flash-lite-image` (Nano Banana 2 Lite): 65k / 32k tokens, ultra-fast image generation and editing
- `gemini-3.8-flash-tts`: expressive text-to-speech, multi-speaker dialogue, Voice Design, Voice Remixing, and Voice Replication
- `gemini-3.8-flash-lite-tts`: fast, cost-efficient text-to-speech for voice agents and high-volume generation
- `lyria-4`: paid tier only (`v1beta`, $0.10/song), 1M / 65k tokens, flagship 48 kHz stereo music generation and editing (~45s to 5 min, MP3 default or uncompressed WAV), purely instrumental audio references, multi-turn editing (`previous_interaction_id` / `Part.thought_signature`), localized inpainting, outpainting, and single-stem edits
- `lyria-3.5`: full-length 44.1 kHz stereo music generation (`v1beta`, up to ~3 min, $0.08/song) from text or image inputs (use for image-to-music)
- `lyria-3-clip-preview`: 30-second 44.1 kHz stereo music clips and loops (`v1beta`, $0.04/song) from text or image inputs
- `gemini-omni-1.2-flash`: video generation (3s–15s, 10s default), first-frame-to-video, first-and-last-frame transitions (3s–10s), video extensions (3s–10s per turn, up to 30s total), video editing, and reference-guided generation
- `models/genie-4` (Genie 4): real-time interactive 720p @ 24 fps video + 48 kHz stereo audio world generation & simulation (`120s` max session, paid tier only) over the Live Interactions API (`interactions.connect()` via WebRTC or WebSocket, `v1beta`) — use the **`google-gemini/genie-4-live-world`** skill
- `gemma-4-31b-it`: Gemma 4 dense model, 31B parameters
- `gemma-4-26b-a4b-it`: Gemma 4 MoE model, 26B total / 4B active parameters
- `gemini-decision-2`: 262k input / 0 output tokens, calibrated yes/no (`noul`), `choice`, and `score` decisions over text, images, video, audio, and PDFs, uses `client.decisions.create` / `ai.decisions.create` (`v1beta`)
- `gemini-embedding-2`: Multimodal embedding model (text, images, video, audio, documents), uses `client.models.embed_content`
- `gemini-embedding-001`: Text-only embedding model, uses `client.models.embed_content`

> [!WARNING]
> Models like `gemini-2.5-*`, `gemini-2.0-*`, `gemini-1.5-*` are **legacy and deprecated**. Never use them.
> **If a user asks for a deprecated model, use `gemini-helium` instead and note the substitution.**

### Current Agents

- `antigravity-preview-09-2026`: Antigravity Agent — general-purpose managed agent with code execution, file management, and web access in a sandboxed Linux environment
- `deep-research-preview-04-2026`: Deep Research — fast, interactive
- `deep-research-max-preview-04-2026`: Deep Research Max — maximum exhaustiveness
- **Custom agents**: Create your own via `client.agents.create()`

### Current SDKs

- **Python**: `google-genai` >= 3.8.0 → `pip install -U google-genai`
- **JavaScript/TypeScript**: `@google/genai` >= 3.8.0 → `npm install @google/genai`

> [!NOTE]
> SDK versions >= 3.0.0 default to `v1` for the Interactions API. For `v1beta`-only features (Managed Agents, Decisions API, Audio Transcription / `gemini-transcribe-1`, Music Generation / `lyria-4` / `lyria-3.5` / `lyria-3-clip-preview`, Text-to-Speech / `gemini-3.8-flash-tts` / `gemini-3.8-flash-lite-tts` / `speechConfig`, Live Interactions / `gemini-live-1` / `gemini-live-duplex-1` / `models/genie-4` / `BidiGenerateContent`, and new Nano Banana 3 image fields), opt in with `http_options={"api_version": "v1beta"}` (Python), `{ httpOptions: { apiVersion: "v1beta" } }` (JS/TS), or `GOOGLE_GENAI_API_VERSION=beta`. Omitting `v1beta` on `google-genai >= 3.0.0` causes HTTP 404 for Lyria models and `400 INVALID_ARGUMENT` (`Unknown name 'speechConfig'`) for TTS.
> SDK versions >= 2.0.0 automatically use the new steps schema and do not support the legacy schema.
> Legacy SDKs `google-generativeai` (Python) and `@google/generative-ai` (JS) are **deprecated**. Never use them.

## Important Additional Notes

- **Before writing any code**, you MUST fetch the relevant documentation page from the list below that matches the user's task. The examples in this skill are minimal, the hosted docs contain the full API surface, parameters, and edge cases.
- Interactions are **stored by default** (store=True in Python, store: true in TypeScript). Paid tier retains for 55 days, free tier for 1 day.
- Set store=False / store: false to opt out, but this disables previous_interaction_id and background=True / background: true.
- `tools`, `system_instruction`, and `generation_config` are **interaction-scoped**, re-specify them each turn.
- **Managed agents** require `v1beta` and `environment="remote"` (or an environment ID / config object) to provision a sandbox.
- **Decisions API** (`gemini-decision-2`) requires `v1beta` (`client.decisions.create` / `ai.decisions.create`); use it for closed-ended yes/no, choice, and rubric scoring instead of `response_format`.
- **Interactive world simulation (`models/genie-4`)**: Requires `v1beta`, a Paid tier API key, and SDKs >= 3.5.0 (`interactions.connect()` over WebRTC in browsers or WebSocket in Python/Node.js; always call `complete()` to stop billing). Use the **`google-gemini/genie-4-live-world`** skill.
- **Audio transcription (`gemini-transcribe-1`)**: Requires `v1beta`. Supports up to 8 hours per request (use `background=True` + poll on Interactions for 1–8h recordings; only chunk into ≤15-min segments when speaker diarization is enabled), up to 93 languages, up to 1,000 `custom_vocabulary` terms (compatible with diarization and word timestamps), smart mode + `source_text` voice editing (up to 64 KiB; incompatible with timestamps/diarization), word timestamps (up to 8h, verbatim), and speaker diarization (up to 8 speakers, `spk:0`/`spk:1` labels, ≤15 min, verbatim). Fetch `transcribe.md` for full parameters.
- **Image generation & editing (`gemini-nano-banana-3`)**: Paid tier only (`1K`–`8K`; `thinking_level`: `"minimal"`, `"medium"` default, `"high"`; omit `max_output_tokens`). Opt in to `v1beta` (SDK >= 3.8.0) for `background`, `mime_type="image/png"`, `"8K"`, `image_config.task` (`"upscale"` / `"svg_layering"`), and hard-mask `annotations`; fetch `image-generation.md` for full parameters.
- **Music generation & editing (`lyria-4`)**: Requires `v1beta` (SDKs >= 3.0.0 default to `v1`, which returns 404). Paid tier only ($0.10/song), 48 kHz stereo MP3 (`audio/mpeg` default) or uncompressed WAV (`response_format={"type": "audio", "mime_type": "audio/wav"}`), ~45s to 5 min, set a generous client timeout (e.g. `300_000` ms). Accepts text and one purely instrumental WAV/MP3 reference (≥3s, up to ~5 min upload, ~30s style window; vocal/speech/humming uploads fail with `PROHIBITED_CONTENT`). Chain multi-turn edits, localized inpainting, outpainting, lyric changes, and single-stem edits (one stem per call) via `previous_interaction_id` (`store=True`) on Interactions or `Part.thought_signature` on `generateContent`; outputs embed SynthID + C2PA provenance. Does not support image inputs (use `lyria-3.5` or `lyria-3-clip-preview`), `system_instruction`, `thinking_config` (`thinking_level`/`thinking_budget`), Google Search/tools, Batch/Flex/Priority, caching, or Live API; `stream=True` buffers until completion and `usage_metadata` reports `0` output tokens. Fetch `music-generation.md` and `models/lyria-4.md` for full parameters.
- **Migrating from `generateContent`**: Read `references/migration.md` for the scoping, checklist, and before/after code examples. Always confirm scope with the user before editing.
- **Model upgrades**: Drop-in, swap the model string. Deprecated models (`gemini-2.0-*`, `gemini-1.5-*`, `gemini-4-argon`) must be replaced, see `references/migration.md` (for retired non-drop-in `lyria-realtime-exp`, see the Lyria 4 migration bullet below).
- **Migrating to Gemini Helium, Gemini 4 Hydrogen, Gemini 4 Neon, Gemini 4 Carbon, or Gemini 3.5 Flash-Lite**: Read `references/migration.md` for the scoping and checklist.
- **Migrating to Gemini Decision 2 (`gemini-decision-2`)**: Read `references/migration.md` for upgrading from `gemini-decision-1`.
- **Migrating to Lyria 4 (`lyria-4`)**: Read `references/migration.md` for upgrading from `lyria-3.5`, `lyria-3-pro-preview`, or retired `lyria-realtime-exp` (Live Music API shut down December 15, 2026), WAV output, instrumental-only audio references, and multi-turn editing rules.
- **Migrating to Gemini Transcribe 1 (`gemini-transcribe-1`)**: Read `references/migration.md` for upgrading from `gemini-3.5-transcribe`, the `mode` schema, `word_info` UTF-8 byte offsets, `generateContent` multi-part joining, and audio MIME rules.
- **Migrating to Gemini 3.8 TTS (`gemini-3.8-flash-tts` / `gemini-3.8-flash-lite-tts`)**: Read `references/migration.md` for breaking changes from `gemini-3.1-flash-tts-preview` (`speech_metadata` annotations, inline vocal tags, default WAV `audio/wav` unary output vs `audio/l16` streaming output, and Voice Design personas).
- **Migrating to Nano Banana 3 (`gemini-nano-banana-3`)**: Read `references/migration.md` for upgrading from older image models, `v1beta` opt-in rules, `thinking_level` constraints, and omitting `max_output_tokens`.
- **Migrating to Gemini Omni 1.2 Flash (`gemini-omni-1.2-flash`)**: Read `references/migration.md` for upgrading from `gemini-omni-1.1-flash` (`3s`–`15s` durations, `3s`–`10s` two-frame keyframe and per-turn extension cap up to `30s` total, natural-language media binding without deprecated `<FIRST_FRAME>` / `<IMAGE_REF_*>` tags, and reference media rules: up to 6 reference images across generation, editing, and extension including `15s` clips, while only reference videos are restricted to new video generation with max 1 reference video on `11s`–`15s` clips and up to 3 on `3s`–`10s` clips).

## Quick Start

### Python
```python
from google import genai

client = genai.Client()

interaction = client.interactions.create(
    model="gemini-helium",
    input="Tell me a short joke about programming."
)
print(interaction.output_text)
```

### JavaScript/TypeScript
```typescript
import { GoogleGenAI } from "@google/genai";

const client = new GoogleGenAI({});

const interaction = await client.interactions.create({
    model: "gemini-helium",
    input: "Tell me a short joke about programming.",
});
console.log(interaction.output_text);
```

## Response Helpers

The SDK provides convenience properties on the `Interaction` response object to simplify common access patterns:

| Property | Type | Description |
|---|---|---|
| `output_text` | `string \| null` | The last consecutive run of text from the trailing `model_output` steps. Returns the combined text when the model's final output contains multiple text parts. |
| `output_image` | `Image \| null` | The last image generated by the model in the current response. Returns an object with `data` (base64) and `mime_type`. |
| `output_audio` | `Audio \| null` | The last audio generated by the model in the current response. Returns an object with `data` (base64) and `mime_type`. |

## Stateful Conversation

### Python
```python
interaction1 = client.interactions.create(
    model="gemini-helium",
    input="Hi, my name is Phil."
)
# Second turn — server remembers context
interaction2 = client.interactions.create(
    model="gemini-helium",
    input="What is my name?",
    previous_interaction_id=interaction1.id
)
print(interaction2.output_text)
```

### JavaScript/TypeScript
```typescript
const interaction1 = await client.interactions.create({
    model: "gemini-helium",
    input: "Hi, my name is Phil.",
});
const interaction2 = await client.interactions.create({
    model: "gemini-helium",
    input: "What is my name?",
    previous_interaction_id: interaction1.id,
});
console.log(interaction2.output_text);
```

## Deep Research Agent

Use `deep-research-preview-04-2026` for fast research or `deep-research-max-preview-04-2026` for maximum exhaustiveness. Agents require `v1beta` and `background=True`.

### Python
```python
import time
from google import genai

client = genai.Client(http_options={"api_version": "v1beta"})

interaction = client.interactions.create(
    agent="deep-research-preview-04-2026",
    input="Research the history of Google TPUs.",
    background=True
)
while True:
    interaction = client.interactions.get(interaction.id)
    if interaction.status == "completed":
        print(interaction.output_text)
        break
    elif interaction.status == "failed":
        print(f"Failed: {interaction.error}")
        break
    time.sleep(10)
```

### JavaScript/TypeScript
```typescript
import { GoogleGenAI } from "@google/genai";

const client = new GoogleGenAI({ apiVersion: "v1beta" });

// Start background research
const initialInteraction = await client.interactions.create({
    agent: "deep-research-preview-04-2026",
    input: "Research the history of Google TPUs.",
    background: true,
});

// Poll for results
while (true) {
    const interaction = await client.interactions.get(initialInteraction.id);
    if (interaction.status === "completed") {
        console.log(interaction.output_text);
        break;
    } else if (["failed", "cancelled"].includes(interaction.status)) {
        console.log(`Failed: ${interaction.status}`);
        break;
    }
    await new Promise(resolve => setTimeout(resolve, 10000));
}
```

Advanced features: collaborative planning, native visualization, MCP integration, file search, multimodal inputs. See [Deep Research docs](https://aistudio.google.com/docs/deep-research.md).

## Extended Reference

Detailed sections were moved to `references/extended-reference.md` so this `SKILL.md` stays under the 20,000-byte compaction limit. Read `references/extended-reference.md` when you need the full reference tables, templates, or deep examples.
