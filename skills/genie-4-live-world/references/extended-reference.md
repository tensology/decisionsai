# genie-4-live-world - Extended Reference

## Wire Protocol & Controls Reference

### 1. `world_setup` (Mandatory First Client Event)

Send one `world_setup` event immediately after connecting, containing `world_prompt` (a `{"text": "..."}` `WorldPromptContent` block or plain string — do **not** include `"type"`), a **top-level** `reference_image` (`16:9` landscape recommended, `{"mime_type": "...", "data": "..."}` — do **not** include `"type"`; sibling of `world_prompt`, **never** nested inside `world_prompt`), or both:

```json
{
  "event_type": "world_setup",
  "world_prompt": {
    "text": "First-person walk through a lantern-lit Kyoto alley in light rain. Audio: footsteps on wet stone, rain pattering on wooden eaves."
  },
  "reference_image": {
    "mime_type": "image/jpeg",
    "data": "<base64-encoded-16x9-image>"
  }
}
```

- **Prompting guidelines**: Prefer **first-person walking perspectives** (much stabler than third-person cameras or high-speed vehicle driving) and specify concrete **physical contact Foley audio** (footsteps on gravel/stone, water lapping, ceramic clinks, rustling leaves) rather than musical soundtracks or continuous engine drones.

### 2. `user_action` (Real-Time Controls)

```json
{
  "event_type": "user_action",
  "action": "key_down",
  "input": "key_w"
}
```

| Field | Allowed Values | Behavior |
| :--- | :--- | :--- |
| `action` | `"key_down"`, `"key_up"`, `"key_click"` | `"key_down"` holds the input active until a matching `"key_up"`. `"key_click"` triggers a discrete tap. Always ignore `KeyboardEvent.repeat` and emit `"key_up"` for held keys on window `blur`. |
| `input` | `"key_w"`, `"key_a"`, `"key_s"`, `"key_d"`, `"arrow_up"`, `"arrow_down"`, `"arrow_left"`, `"arrow_right"`, `"key_e"`, `"space"` | `key_w/a/s/d` and `arrow_*` drive primary movement and camera navigation (`"key_e"` and `"space"` are also accepted by the `UserActionInput` schema; for custom world actions such as toggling weather or interacting with scene props, bind keys on the client to send a short `input` text event via `session.send(...)`). |

### 3. Mid-Session `input` Steering & Dialogue

Send a plain string (`await conn.send("...")` / `await session.send("...")`) or explicit `input` event to mutate weather, lighting, hazards, or NPC speech mid-stream:

```json
{
  "event_type": "input",
  "content": [
    {
      "type": "text",
      "text": "A wooden shop door opens ahead and a merchant waves, saying \"Come in out of the rain!\""
    }
  ]
}
```

### 4. Connection Lifecycle & Errors

| Method / Exception | Purpose |
| :--- | :--- |
| `await conn.complete()` / `await session.complete()` | Sends `interaction.complete`, persists final state, and **stops video token billing**. Drain `receive()` until `interaction.completed`. |
| `await conn.cancel()` / `await session.cancel()` | Aborts the active interaction immediately (`interaction.cancel`). |
| `await conn.detach()` / `session.detach()` | Sends `interaction.disconnect` and closes the local transport **without** ending the server-side interaction (`close()` does not exist). |
| `APIWebSocketError` / `APIWebRTCError` | Subclasses of `APIConnectionError` carrying `close_code` / `closeCode`, `http_status` / `httpStatus`, and `server_code` / `serverCode`. Only **one** `receive()` iterator may be active per connection at a time. |

## Migrating Early-Access Prototypes to `models/genie-4`

- [ ] Replaced any early-access world-model identifier with `"models/genie-4"` (`api_version="v1beta"`).
- [ ] Upgraded SDKs to `google-genai >= 3.5.0` (Python) and `@google/genai >= 3.5.0` (JS/TS).
- [ ] Replaced custom HTTP `:webrtc` SDP `fetch`, manual `RTCPeerConnection` setup, and raw `new WebSocket(...)` clients with `interactions.create(...)` + `interactions.auth_tokens.create(...)` / `interactions.authTokens.create(...)` + `interactions.connect(...)`.
- [ ] Placed `reference_image` (`{"mime_type": ..., "data": ...}` — no `"type"` field) at the top level of `world_setup` alongside `world_prompt` (`{"text": ...}` or plain string — no `"type"` field).
- [ ] Passed ephemeral tokens via client initialization (`new GoogleGenAI({ apiKey: authToken })` / `genai.Client(api_key=auth_token)`), not to `connect()`.
- [ ] Used `{ transport: "webrtc" }` + `session.transport.setVideoElement(videoEl)` in browser code (preferring the built-in transport option over manual `InteractionWebRTCTransport` instantiation), and compressed WebRTC `reference_image` JPEGs so the JSON event stays under `64 KB`.
- [ ] Removed outer `while True:` loops around `conn.receive()` / `session.receive()`, and ensured teardown calls `await conn.complete()` / `await session.complete()` rather than `detach()` alone.

## Documentation Lookup

### When MCP is Installed (Preferred)

If **`gemini_search_docs`** (or **`search_docs`**) is available from the Gemini Docs MCP server (`https://gemini-api-docs-mcp.dev`), use `gemini_search_docs` or `gemini_get_doc` as your primary documentation source instead of manual URL fetching.

### When MCP is NOT Installed (Fallback)

Fetch these canonical raw Markdown docs when verifying parameters or updates:

- **Genie 4 Model Card & Guide**: [aistudio.google.com/docs/models/genie-4.md](https://aistudio.google.com/docs/models/genie-4.md)
- **Interactions API Overview**: [aistudio.google.com/docs/interactions-overview.md](https://aistudio.google.com/docs/interactions-overview.md)
- **Full Documentation Index**: [aistudio.google.com/llms.txt](https://aistudio.google.com/llms.txt)
