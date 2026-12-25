# Cutroom tutorial production

An editor opens one chapter or the continuous program, plays it, adjusts a selected element, reviews the difference and renders the same edit. The source recording, narration, optional music, captions and timed graphics belong to distinct tracks.

## Acceptance checks

1. Open DecisionsAI Tutorials in Playwright. The continuous timeline lists the fourteen chapters in order. Nonoverlapping clips share their named lane. Simultaneous items remain individually selectable. No duplicate music bed is added to a mix.
2. Play, pause, seek backward, resume and cross a chapter boundary. Video frames and speech advance together. At rest the displayed frame, graphics and caption stay on the selected time. Mute silences all program sound and unmute restores it. A missing video must be visible as an error.
3. Each HyperFrame loads at its composition size, fits the picture, uses local time including trim and disappears at its exclusive end. Compare preview and decoded export at entrance, midpoint and exit. A missing composition must fail export. A long composition must run to its end.
4. Captions are optional and off by default. Export separate WebVTT with chapter offsets. The MP4 contains no burned captions. Caption edits never synthesize speech.
5. Select one spoken line, request Fish Audio, audition the result and apply or cancel. Preserve timing and adjacent lines. Reject overlong audio rather than cutting words. No voice generation on open, seek, caption edit or render.
6. An instruction from chat or a note refers to a selected object. Show the current and proposed values before applying. Cancel leaves the project unchanged. Applying modifies only that object, survives reload and supports undo. Reject stale proposals and out-of-scope fields.
7. Render final from the timeline uses the edited clips, layers and mix. Check the first and last frames, durations, chapter junctions, complete audio decode and intelligibility. Compare identical timecodes against preview.
8. The tutorial starts with installation, then explains open source, local use and bringing one or several provider keys before OpenRouter and Kilo. Every action has a matching visible target or explicitly illustrated example. Keep the instruction area outside controls. Verify the complete sequence, including mobile gestures, tickets and planning.

## Review flow

Open chapter > play or scrub > select clip or layer > edit or propose > preview > apply or cancel > replay > render.

The picture sits above the transport. Captions have their own optional preview. The existing chat and notes stay alongside the picture. Track controls remain in the timeline. Keep the old media until a replacement passes review.

## Sign-off record

See [cutroom-tutorial-acceptance-signoff.md](cutroom-tutorial-acceptance-signoff.md) for the
2026-12-24 exercise on board `decisions:64` (95/107 assertions pass; checks 1, 2, 4, 5, 6 signed
off; check 3, check 7 and check 8 carry open gaps). Evidence is in
`DecisionsAI_Tutorials/.planning/acceptance/`.
