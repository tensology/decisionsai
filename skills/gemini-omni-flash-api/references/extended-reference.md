# gemini-omni-flash-api - Extended Reference

## Prompting Gemini Omni 1.2 Flash

### Single scene

By default Gemini Omni Flash will try to create a video with a few different shots. It'll attempt to craft an interesting narrative based on the prompt.

If you need the output video to contain a single scene, prompt explicitly for it:

* In a single unbroken scene
* In a single continuous shot
* No scene cuts

For example:

```text
Continuous, unbroken handheld shot of a fluffy tabby cat sitting on a sunny windowsill, looking out into a leafy garden. The cat's tail twitches slowly, and its ears rotate slightly toward ambient noises. Sunbeams illuminate dust motes in the air. Sound design: Gentle breeze, distant bird chirps. No dialogue.
```

### Removing unwanted elements

If the generated video contains things you don't want, include simple negative prompts to avoid them:

* No dialogue
* No embellishments
* No extra sound effects

### Prompts for editing

Simple prompts work best for video editing. Overly descriptive prompts can lead to unintended changes.

Examples of effective editing prompts:

* Make this video anime
* Put a fashionable hat on this person
* Change the lighting to be more dramatic
* Change the text on the sign to say "Omni Flash"

When editing a specific aspect of the video, include `"Keep everything else the same"` to maintain visual consistency:

* **Avoid:** `In the video of the man sitting on the sofa, please add a small black cat that runs from the right side of the screen, jumps onto his lap, and then he starts to stroke its head while looking down.`
  * **Simplify:** `Add a cat that jumps onto his lap, he begins to pet it. Keep everything else the same.`
* **Avoid:** `Please remove the cell phone that the person is holding in their hand and fill in the background so it looks like they are just holding their hand empty.`
  * **Simplify:** `Make the phone invisible. Keep everything else the same.`

### Prompting the audio

By default the model generates an appropriate audio track for a video. Use your prompt to specify the exact soundscape or music style:

* Include calm background music
* The video has a high energy techno beat
* The audio is a low tinny radio broadcast in the background, playing a song

### Timing events

You can prompt for events at specific timestamps using natural language or bracketed timecodes:

* After 3 seconds, a woman enters the scene.
* At 5s the chorus starts in the background audio.
* Every 2s cut to a new frame.
* In a rapid fire sequence, every half a second (12 frames at 24fps) change the scene to a new location.

Timecode syntax example (up to `15s`):

```text
[0-5s] A runner stretches at the starting line in early morning mist
[5-10s] They sprint forward along the wet coastal road
[10-15s] Wide aerial shot as the sun breaks over the cliffs
```

### Meta prompting

You can ask Gemini Omni Flash to pay attention to general qualities or principles of video generation:

* Consider micro-detail, expression and timing to create a rich, detailed, natural scene.
* Be specific in your descriptions of characters and environments, applying costume and production design details.
* Include realistic background activity so the environment feels lived-in.
* Make a rapid-fire video that shows a different rare `[thing]` every 1s with upbeat music and on-screen labels.

### Text in videos

You can prompt to include readable on-screen or diegetic text:

* One word on the screen at a time: "did, you, know, that, Omni, can, do, awesome, text?" Each word appears for 1s with a different animated style. No dialogue.
* There is a street sign that says: "This is an AI generation by Omni", there is a storefront that says: "All you need AI", there's a car with the number plate: "OMNI1.2"

### Prompts for extending a video

With Gemini Omni 1.2 Flash you can extend videos with prompts like `"Extend this video"` or `"The scene continues"` by `3s` to `10s` per turn (`10s` default), up to a cumulative length of `30s`.

Omni creates a continuation that keeps visuals, motion, characters, and audio coherent by using up to the last `10s` of your original video as context. Some final frames of the source clip may be blended to make the transition seamless.

> [!TIP]
> **Extending with Reference Images (Omit `task`)**: Leave `generation_config.video_config.task` unset when extending via prompt (`"Extend this video..."`). Omitting `task` lets you pass **reference images** (`--image`) alongside the source video to introduce new characters, objects, or styles into the extended clip. Setting `task="extend"` enforces a strict single-video gateway constraint and blocks reference images.

When extending, apply these guidelines:

* Describe how the audio evolves in the extended segment, e.g., `"The music swells into the chorus"`.
* Specify whether the shot continues unbroken or cuts to a new angle with the same characters, e.g., `"Cut to a wide shot showing the same two characters entering the station"`.
* Include reference images (`--image`) when introducing new characters or props into the continuation, e.g., `"Extend this video: the person in the reference image enters through the doorway"`.
* Timestamps in extension prompts are relative to the start of the extended segment (`0s` = start of the extension).

### Video extension & reference constraints

* **Uploaded source video limit**: Uploaded input videos for editing or extension must be `10` seconds or shorter (multi-turn extensions via `previous_interaction_id` can extend clips by `3s`–`10s` per turn up to `30s` total).
* **Two-frame keyframe cap**: First-and-last-frame interpolation (`--first-frame` + `--last-frame`) supports `3s` to `10s` (`11s`–`15s` requires single-frame, text-to-video, or R2V).
* **Reference images (`--image`) work across generation, editing, and extension**: You can pass up to **6** reference images (including on `15s` clips) for standard reference-to-video (R2V) generation, **video editing** (`--video` or `--previous-interaction-id`), and **prompt-based video extension** (`--extend` or `--previous-interaction-id`, when `--task` is omitted).
* **Only reference videos (`--video-reference`) are restricted**: Unlike reference images, reference videos are supported **only** when generating a new video — **not** during video editing (`--video` or `--previous-interaction-id`) or video extension (`--extend` or `--previous-interaction-id`) — and `11s`–`15s` video generations support at most **1** reference video (up to **3** reference videos for `3s`–`10s` clips; ideal reference clip length is ~`3s`, trim longer clips with `prep_video.py --duration 3`).
* **Spoken dialogue on uploaded videos**: You cannot extend an uploaded video where someone is already speaking in order to add new spoken dialogue (multi-turn voice extension via `previous_interaction_id` is supported).
* **`task` parameter is fallback-only**: Rely on natural-language prompting by default and pass `--task` (`generation_config.video_config.task`) **only** as a fallback when natural-language prompting alone fails to select the intended mode.

### Binding uploaded images and videos with natural language

Gemini Omni 1.2 Flash binds uploaded images and videos to their roles using **natural language** based on their order in `input` — do **not** use deprecated `<FIRST_FRAME>`, `<LAST_FRAME>`, `<IMAGE_REF_N>`, `<VIDEO_REF_N>`, or `[# Sources ...]` prompt tags.

* **Starting frame (`--first-frame`)**: Upload one image followed by your motion prompt, e.g., `"Use this image as the starting frame. The camera slowly pushes in as neon signs flicker on."`
* **Starting and ending keyframes (`--first-frame` + `--last-frame`, up to `10s`)**: Upload the start image first and the end image second, e.g., `"Use the first image as the starting frame and the second image as the final frame, smoothly transitioning from day to night."` (Pass the same image twice for a seamless loop: `"Use this image as both the starting frame and the final frame."`)
* **Multiple reference images (`--image`)**: Upload up to several reference images and refer to them clearly by order or visual content, e.g., `"A studio fashion sequence: the woman from the first image holds the leather bag from the second image while walking across the set shown in the third image. Use the given images as character, prop, and environment references rather than literal starting frames."`
* **Combined image + video references in R2V (`--image` + `--video-reference`)**: Upload the reference image(s) and reference video(s) and describe each asset's role directly, e.g., `"The violinist shown in the reference image performs on a dimly lit stage using the bow movement and camera framing from the reference video."`
