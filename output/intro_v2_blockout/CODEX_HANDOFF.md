# Codex Handoff: DecisionsAI Intro Video (v2 continuous rebuild)

Ported by Jupiter on 2026-12-17 (SAST) from Anti-Gravity thread `6bccc466-5a3b-4c08-9b02-b3ee42987045`, at Paul's request, so Codex (Astra) can review the blockout preview and reference sheets with its audio/video perception and continue from here.

## 1. Background and goal

- **Goal:** a single, continuous **7.08s DecisionsAI intro video** that flows as one unbroken camera move with one physical cause-and-effect chain. The story follows the audio punchline: *"Decisions... it really whips a llama's ass! [SCREAM]"*.
- **Why it is being rebuilt:** the previous render was stitched from 6 independent first/last-frame Veo clips (plus a separate `Standing-lightning.mp4` cut). The clips did not hold continuity: camera, lighting and fur reset between clips, the electric wave looked like a blanket in one shot and vanished in the next, and the llama's shocked/screaming expression was duplicated across adjacent clips.
- **New approach (approved by Paul in the Anti-Gravity thread at 17:48 SAST):** one continuous 3D Blender blockout video (`vid1`) + multi-view reference sheets (`llama`, `stage`, `oracle`, `wave`) + one single-pass Seedance 2.5 generation conditioned on them (480p draft first, 1080p final later) + logo and original audio composited in post (HyperFrames / CutRoom). The two video skills were upgraded to make this the default.

### Paul's original complaint (Anti-Gravity, 17:05 SAST), key points
- "The videos don't stitch together properly... individual video clips that don't actually hold continuity at all."
- Story: the Oracle appears on its own out of nowhere; the llama jumps/explodes through it and stands; the audio comes out of the Oracle, wraps around it and around the llama, then goes into its back/rear and up into its body; it screams on that timing while the camera does a theatrical move around the llama; then it pulls back to the llama with the Oracle behind it and the Decisions logo.
- "If the electricity of the audio goes into the back of the llama... the next shot needs to have that effect shown." "It looks like there's a blanket covering the llama and then in the next shot it's completely disappeared."
- "You double up on the expression as well." Be as descriptive as possible throughout so there is no duplication or weird behaviour.
- Study Thomas Lundstrom's workflow: https://www.youtube.com/watch?v=jc0Qh09Qrlo

### Where Anti-Gravity stopped (18:54 SAST)
The $0 pre-production package is complete and waiting for **Paul's sign-off**. Anti-Gravity noted that local Lepton (`http://127.0.0.1:3141`) was **not running**. Next step, only after Paul signs off: start Lepton and run one low-cost **480p Seedance 2.5 draft** conditioned on `vid1` + the 4 references (or run it in Artlist/Kie with the packaged files). It also still has to be verified whether local Lepton forwards the `video` reference `vid1` on `kie:bytedance/seedance-2-5`.

## 2. Upgraded skills

- `/Users/paul/.agents/skills/intro-video-director/SKILL.md`
- `REPO`/.agents/skills/ai-video-storyboard/SKILL.md`

## 3. Assets in output/intro_v2_blockout/ (17 files)

| Path | Bytes | What it is |
| :--- | ---: | :--- |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/DecisionsAI_Intro_Blockout.blend` | 196,650 | Editable Blender source of the continuous blockout. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/DecisionsAI_Intro_Blockout.blend1` | 196,981 | Blender auto-backup of the previous save (not a deliverable). |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/DecisionsAI_Intro_Blockout_7s.mp4` | 1,945,166 | Clean @vid1 video reference for Seedance: 7.00s, 168 frames, 1280x720, 24fps, silent (whole-second duration for the model). |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/DecisionsAI_Intro_Blockout_Preview_7.08s.mp4` | 2,078,775 | Watch & listen preview: blockout muxed with the original decisions.mp3 audio, 7.08s, 1280x720, 24fps, H.264 + AAC. THIS is the audio+video file to review. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/beat1_oracle.png` | 873,821 | Beat 1 still: Birth of the Oracle. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/beat2_burst.png` | 988,463 | Beat 2 still: Llama breakthrough through the Oracle. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/beat3_whip_rear.png` | 984,285 | Beat 3 still: Audio whip and rear/lower-back strike. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/beat4_scream.png` | 979,804 | Beat 4 still: Electric surge and theatrical scream. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/beat5_lockup.png` | 976,675 | Beat 5 still: Pullback and hero brand lockup. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/build_blockout.py` | 25,482 | Blender Python script that builds the blockout (camera, proxies, timing). |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/references/llama_source.png` | 905,748 | Canonical llama identity source (assets/img/llama.png) used for the turnaround. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/references/oracle_source_frame.png` | 185,557 | @oracle: frame extracted from assets/avatars/oracle/0.webm. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/references/ref_llama_sheet.png` | 1,228,884 | @llama: 4-view turnaround + face close-up + fur/headphone material + palette. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/references/ref_stage.png` | 752,375 | @stage: photoreal dark obsidian studio matching the Blender horizon. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/references/wave_source_frame.png` | 7,541 | @wave: frame extracted from assets/img/voice.gif. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/seedance_master_prompt.txt` | 5,581 | Seedance 2.5 master prompt (full text below). |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout/stage_empty_gray.png` | 852,928 | Grayscale empty-stage render from Blender; source for @stage. |

Full rebuild plan (root-cause audit, tutorial lessons, shot plan): `/Users/paul/.gemini/antigravity/brain/6bccc466-5a3b-4c08-9b02-b3ee42987045/decisions_intro_rebuild_plan.md`
Anti-Gravity transcript: `/Users/paul/.gemini/antigravity/brain/6bccc466-5a3b-4c08-9b02-b3ee42987045/.system_generated/logs/transcript.jsonl`

## 4. Beat and continuity summary (from decisions_intro_rebuild_plan.md)

## 3. Proposed Continuous Shot Plan (Single Continuous Camera Flow)

**Core Rule:** One unbroken 3D world, one continuous physical cause-and-effect chain, **zero expression duplication**, and **continuous VFX handoff** (the electricity never vanishes or turns into a static blanket).

| Time Window | Audio Cue | Camera & Lens | Continuous Action & VFX Handoff | Llama Expression State (Strict Progression) |
| :--- | :--- | :--- | :--- | :--- |
| **Beat 1: Birth of the Oracle** (`0.0s - 1.8s` on 7s cut, or `0.0s - 3.0s` with lead-in) | Opening swell / *"Decisions..."* | Low-angle push-in (35mm -> 50mm), dead-level horizon on dark reflective obsidian stage (`@stage`). | Stage starts dark and empty. A pinpoint cyan spark ignites at center, expanding organically into the living, swirling 3D glass `@oracle` orb with orbiting particle rings and crackling internal energy. | *Not yet in frame.* |
| **Beat 2: Breakthrough** (`1.8s - 2.6s`) | Impact hit / *"it really..."* | Slight dynamic push-back / shockwave recoil on impact, staying eye-level. | The `@llama` (compact proportions, orange headphones, sunset sunglasses) launches and **bursts straight through the center of the `@oracle`**, shattering outer cyan glass sparks outward while the Oracle reforms behind him. He lands solidly on all four hooves on the reflective floor. | **State 1: Confident / Cool.** Cheeky, relaxed smirk as he lands and settles his hooves. |
| **Beat 3: The Audio Whip & Rear Strike** (`2.6s - 4.4s`) | *"...whips a llama's ass!"* | Smooth theatrical arc/orbit starting front-3/4, sweeping around the Llama's flank toward his back/side so the viewer clearly sees the strike. | Bright cyan-and-magenta electric audio energy (`@wave`) erupts **directly out of the `@oracle`**, coils around the Oracle, then whips forward around the Llama in a tight arc, **snapping behind him and striking straight into his rear / lower back**, surging visibly up his spine into his torso. Fur bristles along the path of the charge. | **State 2: Sudden Jolt (Single Transition).** Eyes widen behind sunglasses, ears pin back, body tenses upward **once** at the exact moment of rear impact. *(No early scream yet.)* |
| **Beat 4: Electric Surge & Theatrical Scream** (`4.4s - 5.8s`) | *LLAMA SCREAM!* | Theatrical dramatic whip-orbit / push-in from side-3/4 straight to hero front close-up as the camera sweeps around him. | The electric current that entered his back stays **visibly active** — crackling cyan/magenta arcs ripple through his golden fur, up his neck, and erupt out around his headphones and open mouth. He throws his head toward the camera and lets out **one sustained, wide-open-mouth scream** timed strictly to the scream peak. | **State 3: Full Scream (Peak Only).** Jaw snaps wide open once at `4.8s`, holds open through the peak (`5.4s`), then begins closing as the scream drops (`5.7s`). *(Zero double-reaction.)* |
| **Beat 5: Pullback & Hero Brand Lockup** (`5.8s - 7.08s`) | Low settle / chime tail | Smooth, steady dolly-back to clean wide hero framing. | The electric arcs settle smoothly from the Llama's fur back into a sleek living ribbon flowing between the `@oracle` (hovering behind/beside him) and the Llama. The Llama shakes off the charge, settles into a cool confident stance on the right/left, leaving clean dark negative space for the official **`DecisionsAI` logo** composited cleanly in post via HyperFrames/Cutroom. | **State 4: Recovered Smirk.** Mouth closes, cool composed grin returns, holding steady to the final frame. |

---

## 5. Seedance 2.5 master prompt (full text of seedance_master_prompt.txt)

```text
Style: High-end 3D CGI commercial film shot on ARRI Alexa, photorealistic volumetric lighting, rich PBR materials, fine natural film grain, 24fps smooth cinematic motion, no jitter, no morphing, no cartoons, no flat 2D overlays.

CRITICAL: @vid1 is a coarse color-coded 3D Blender blockout. Follow @vid1 EXACTLY for camera position, continuous camera orbit/movement, lens perspective, and exact timing of every beat, and for where every subject and effect is in frame, how large it is, which way it faces, and when it moves. NEVER copy how @vid1 looks: no red-and-black stripes, no primitive capsules, no flat colored blocks, no solid pink tubes, no yellow jaw cubes, and no grey geometry may appear anywhere in the final video.

Blockout Color Legend:
- Cyan glowing sphere with two orbiting rings = @oracle (living 3D translucent volumetric cyan/blue glass orb with swirling internal fluid core and crisp orbiting particle rings).
- Yellow expanding burst ring at 1.75s = explosive shattering burst of translucent cyan glass shards and bright golden-orange sparks as the Llama breaks through the Oracle.
- Red-and-black striped articulated llama with green headphones, orange visor, and yellow jaw block = @llama (photorealistic 3D shaggy golden-amber llama with compact proportions, cream muzzle, metallic orange over-ear headphones with dangling black cables, and orange-rimmed sunset-gradient sunglasses). Give natural organic fur physics, wind-blown motion, and realistic animal anatomy that strictly follows the proxy's position, facing, head turns, and single jaw opening.
- Bright magenta 3D spline ribbon = @wave (living electric cyan-blue-magenta audio waveform lightning energy emerging from @oracle, never a solid blanket or cloth; always crackling translucent plasma/lightning filaments).
- Glowing cyan ring around the llama's rear/shoulders from 3.8s to 5.8s = active electric current visibly coursing through @llama's back, spine, neck, and crackling around his headphones.
- Dark grey floor and backdrop = @stage (sleek reflective dark obsidian studio floor with subtle atmospheric haze and realistic reflections of all glowing light).

NO MUSIC, CRITICAL: Generate clean silent motion with no background music, no piano, no soundtrack, no voiceover, and no on-screen text or logos (the official DecisionsAI logo and original audio track will be composited in post).

Characters & Assets:
- @llama: Identical to the turnaround sheet in every frame. Compact sturdy golden-amber shaggy llama, cream snout, metallic burnt-orange over-ear headphones with thin black cords, orange-framed reflective sunset sunglasses. No identity drift, no extra limbs, no elongated giraffe neck.
- @oracle: Identical to @oracle reference. Living translucent cyan-blue layered glass orb with swirling volumetric light core and crisp luminous particle rings.
- @wave: Electric cyan, electric blue, and hot magenta crackling audio-waveform plasma ribbon matching @wave reference.
- @stage: Sleek reflective wet obsidian studio floor and deep dark void matching @stage reference.

Continuous Unbroken Action Script (7.00 seconds, single continuous camera, zero cuts):
- 0.0s to 1.75s (Birth of the Oracle): Starting on empty reflective @stage, a pinpoint cyan spark ignites at center and organically grows and swirls into the full living 3D @oracle orb as the camera pushes smoothly forward on a dead-level horizon. Energy crackles alive inside the orb. No llama yet.
- 1.75s to 2.60s (Breakthrough): On the exact burst frame in @vid1, @llama launches straight forward through the center of @oracle, exploding translucent cyan shards and orange sparks outward toward the lens while @oracle reforms behind him. Camera recoils smoothly as @llama lands solidly on all four hooves on the reflective floor, fur settling. Expression: relaxed, cheeky closed-mouth smirk.
- 2.60s to 4.45s (The Audio Whip & Rear Strike): Bright cyan-and-magenta electric audio energy (@wave) erupts directly out of @oracle, coils around @oracle, whips forward around @llama's flank, and snaps behind him as the camera performs a smooth theatrical orbit to a side-rear 3/4 angle so the strike is unmistakably visible. At 3.8s, the electric whip strikes straight into @llama's rear and lower back and surges visibly upward into his spine and torso, making his fur bristle and glow with crackling cyan-magenta arcs. Expression: ONE sudden startled jolt on rear impact (ears pin back, back arches slightly, eyes widen behind sunglasses, mouth still closed; NO scream yet).
- 4.45s to 5.75s (Electric Surge & Theatrical Scream): Carrying the exact same electric current seamlessly forward with zero reset or disappearance, crackling cyan-magenta arcs surge up @llama's neck and flare around his headphones as the camera sweeps smoothly around to a tight hero front-3/4 close-up. Timed strictly to the jaw opening in @vid1 (4.7s to 5.7s), @llama throws his head toward the camera and lets out ONE sustained, wide-open-mouth scream, then cleanly closes his mouth at 5.75s. Zero duplicated reactions.
- 5.75s to 7.00s (Pullback & Hero Lockup): Camera dollies smoothly back to a clean wide hero shot as the electric arcs flow smoothly off @llama's fur back into a sleek living cyan-magenta ribbon streaming from @oracle across the right side of the frame. @llama stands calmly on the left third with a recovered cool closed-mouth smirk, @oracle hovers glowing beside his right shoulder, and the right half of the frame remains clean dark reflective space for the post-production logo. No text or logos generated in-frame.
```

## 6. Current state and guardrails

- **State:** pre-production done; **pre-spend approval gate open**. Waiting for Paul to review the 7.08s preview + reference sheets and sign off.
- **Do NOT spend any video generation credits**: no Seedance, no Kie.ai, no Artlist generation.
- **Do NOT start local Lepton** (`127.0.0.1:3141` is currently stopped).
- **Do NOT commit, push, restart DecisionsAI, or deploy.** Do not modify the blockout assets or skills unless Paul asks.
- Never print API keys, tokens, or secrets.
- Only after Paul explicitly signs off does the next step become: a single low-cost 480p Seedance 2.5 draft, then inspection, then 1080p final.

## 7. Related story, bible and source assets (outside output/intro_v2_blockout/)

There is no separate file named "bible" for this intro. The creative/continuity bible for the rebuild is `decisions_intro_rebuild_plan.md` (sections 3 and 4 hold the beat/continuity table and the blockout contract). The older story docs are listed here so Codex has the full history.

| Path | Bytes | What it is |
| :--- | ---: | :--- |
| `/Users/paul/.gemini/antigravity/brain/6bccc466-5a3b-4c08-9b02-b3ee42987045/decisions_intro_rebuild_plan.md` | 11,108 | Rebuild plan (root-cause audit, tutorial lessons, continuous shot plan, continuity table). Full text appended below. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/STORYBOARD.md` | 1,431 | Original 7.08s storyboard doc for the old isolated-stills approach (the plan says it drifted from the audio punchline). Full text appended below. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI_Intro_Video/media/STORYBOARD.md` | 7,226 | Audio-locked 10.08s storyboard doc referenced by the Anti-Gravity thread (older direction; superseded by the rebuild plan). Full text appended below. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI_Intro_Video/DecisionsAI Intro - Audio-Locked Storyboard.pdf` | 4,032,099 | Audio-locked storyboard PDF (Dec 13). |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/beat_sheet.json` | 5,404 | Audio beat sheet: duration 7.08s, onset times and 200ms energy buckets for decisions.mp3. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/assets/sounds/decisions.mp3` | 145,696 | Original intro audio, 7.08s. Byte-identical to output/intro_storyboard/decisions_intro_audio_7.08s.mp3; this is the track muxed into the 7.08s preview. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/decisions_intro_audio_7.08s.mp3` | 145,696 | Same audio as assets/sounds/decisions.mp3 (identical MD5). |
| `/Users/paul/.agents/skills/intro-video-director/SKILL.md` | 6,788 | Upgraded intro director skill. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/.agents/skills/ai-video-storyboard/SKILL.md` | 9,333 | Upgraded storyboard skill. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/assets/avatars/oracle/0.webm` | 1,099,988 | Oracle source animation (oracle_source_frame.png extracted from it). |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/assets/img/voice.gif` | 1,102,722 | Waveform source (wave_source_frame.png extracted from it). |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/assets/img/llama.png` | 905,748 | Canonical llama identity image (copied to references/llama_source.png). |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/01_ignite_0.0s-1.8s.png` | 6,125,075 | Previous (v1) storyboard/render asset, for comparison only: this is the discontinuous look Paul rejected. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/02_explode_reveal_1.8s-3.3s.png` | 7,284,717 | Previous (v1) storyboard/render asset, for comparison only: this is the discontinuous look Paul rejected. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/03_llama_player_3.3s-5.2s.png` | 7,320,572 | Previous (v1) storyboard/render asset, for comparison only: this is the discontinuous look Paul rejected. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/03b_llama_scream_4.5s-5.9s.png` | 7,376,856 | Previous (v1) storyboard/render asset, for comparison only: this is the discontinuous look Paul rejected. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/04_hero_lockup_5.2s-7.08s.png` | 6,236,116 | Previous (v1) storyboard/render asset, for comparison only: this is the discontinuous look Paul rejected. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/DecisionsAI_Intro_7.08s.mp4` | 10,941,746 | Previous (v1) storyboard/render asset, for comparison only: this is the discontinuous look Paul rejected. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/DecisionsAI_Intro_recut_7.08s.mp4` | 3,748,313 | Previous (v1) storyboard/render asset, for comparison only: this is the discontinuous look Paul rejected. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_storyboard/DecisionsAI_Intro_480p_Prototype_7.08s.mp4` | 3,276,941 | Previous (v1) storyboard/render asset, for comparison only: this is the discontinuous look Paul rejected. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI_Intro_Video/media/DecisionsAI-Intro-Final-v003.mp4` | 8,016,536 | Previous failed render referenced by the rebuild plan/thread, for comparison only. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI_Intro_Video/media/Compare-Storyboard-vs-Final-v003.mp4` | 5,836,241 | Previous failed render referenced by the rebuild plan/thread, for comparison only. |
| `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI_Intro_Video/media/Standing-lightning.mp4` | 416,469 | Previous failed render referenced by the rebuild plan/thread, for comparison only. |

### 7a. Full rebuild plan (decisions_intro_rebuild_plan.md)

```markdown
# DecisionsAI Intro Video: Root Cause Audit, Tutorial Study, and Continuous Rebuild Plan

## 1. Root Cause Diagnosis (Why the Previous Render Failed)

| Failure Area | What Went Wrong | Why It Broke Continuity |
| :--- | :--- | :--- |
| **Start / Middle / End Shots** | Built as **6 independent first/last-frame Veo pairs** (Board 259) plus a separate `Standing-lightning.mp4` cut at F219, or static storyboard stills stitched with hard cuts. | Every independent clip resets camera height, lighting, fur/face geometry, and VFX physics. That is why the electric wave looked like a blanket in one shot, vanished in the next, and why the Llama's shocked/screaming face repeated twice across adjacent clips. |
| **The Story (`STORYBOARD.md`)** | Drifted away from the actual audio punchline (*"Decisions... it really whips a llama's ass! [SCREAM]"*). The wave merely floated past the ear and chest and left the mouth. | Without a single physical cause-and-effect chain (Oracle forms -> Llama bursts through -> audio electricity whips behind and **into** the Llama's rear/back -> courses up its body -> triggers the scream -> camera pulls back to hero lockup), every shot felt like an unrelated vignette. |
| **The Skills (`intro-video-director` & `ai-video-storyboard`)** | `intro-video-director` relies on 4-5 isolated storyboard PNGs; `ai-video-storyboard` is built for disconnected 5s TikTok B-roll clips. | Neither skill enforces a **continuous 3D Blender blockout video (`@vid1`)**, **multi-view character/prop turnaround sheets**, a **proxy-to-reference color legend**, a **cross-beat VFX/expression state machine** (preventing duplicated expressions), or a **director approval gate before spending credits**. |
| **Lepton / Model Route** | Used disconnected image-pair generation instead of **single-pass video-conditioned generation** (Seedance 2.5 with `@vid1` blockout + `@reference` sheets, Draft 480p first, Final 1080p second). | A 7s to 10s intro fits inside **one continuous Seedance 2.5 generation** (Seedance 2.5 supports up to 15s-30s per pass). Splitting a 7-10s intro into 6 separate AI generations guarantees discontinuity. *(Before running, we must verify whether local Lepton forwards `video` reference `@vid1` on `kie:bytedance/seedance-2-5`.)* |

---

## 2. Key Lessons from Thomas Lundstrom's Workflow (`jc0Qh09Qrlo`)

1. **Concept + Shot List First (Zero Credits):** Lock the exact story arc, beat list, and director choices (camera feel, focal length, style) through a structured Q&A before building anything.
2. **One Continuous 3D Blender Blockout (`@vid1`):**
   - Build the entire sequence in Blender with **distinct color-coded primitives** (e.g., striped capsule for the Llama with directional eyes/ears, cyan sphere for the Oracle, bright magenta/cyan tube/ribbon for the electric audio whip).
   - Iterate frame-by-frame in Blender until camera moves, timing, framing, and spatial paths are 100% locked at `$0`.
   - Export at an **exact whole-second duration** matching the video model's duration setting (e.g., `10s` or `7s`, never `7.08s` or `13.5s` for generation; pad/trim the final 0.08s cleanly in post).
3. **Dedicated Reference Sheets (Not Isolated Scene Stills):**
   - Render a grayscale empty-stage frame from Blender and convert it into a **Location Reference (`@stage`)** with exact lighting and reflections.
   - Build a **Character Turnaround & Detail Sheet (`@llama`)** showing front, 3/4, side profile, back, close-up face/headphones/sunglasses, fur texture, and color palette.
   - Build crisp **Prop/VFX Reference Sheets** (`@oracle` showing the living translucent cyan/blue orb + particle ring; `@wave` showing the exact DecisionsAI cyan/blue/magenta electric waveform).
   - **Mandatory Sign-Off Gate:** Director approves the **Blender blockout MP4 + all Reference Sheets** before a single video credit is spent.
4. **Hyper-Explicit Master Prompt + Draft 480p -> Final 1080p:**
   - Feed `@vid1` + `@llama` + `@oracle` + `@stage` + `@wave` into **Seedance 2.5** in **one continuous pass**.
   - Include:
     - **CRITICAL Blockout Contract:** Follow `@vid1` exactly for camera position, movement, focal length, framing, subject position/path/facing, and beat timing; never copy primitive shapes, stripes, or grey geometry.
     - **Color-to-Asset Proxy Legend:** Map every proxy shape/color in `@vid1` to its `@reference` asset.
     - **NO MUSIC / Audio Contract:** Generate silent/clean motion so our exact original audio track muxes cleanly without AI piano/music bleed.
     - **Continuous State & Anti-Duplication Script:** Explicitly state the exact starting and ending state of the character's expression, body posture, and electric VFX at every second so nothing resets or repeats.
   - Generate **Draft 480p** first, inspect for any defect, fix the Blender blockout / reference sheet / prompt, and only then render **Final 1080p**.
5. **Post-Production Logo & Audio in HyperFrames / Cutroom:**
   - Do **not** let the video model hallucinate or warp the `DecisionsAI` logo. Composite the exact official `DecisionsAI` wordmark cleanly at the end via **HyperFrames** or **Cutroom**, and mux the unclipped original audio track cleanly.

---

## 3. Proposed Continuous Shot Plan (Single Continuous Camera Flow)

**Core Rule:** One unbroken 3D world, one continuous physical cause-and-effect chain, **zero expression duplication**, and **continuous VFX handoff** (the electricity never vanishes or turns into a static blanket).

| Time Window | Audio Cue | Camera & Lens | Continuous Action & VFX Handoff | Llama Expression State (Strict Progression) |
| :--- | :--- | :--- | :--- | :--- |
| **Beat 1: Birth of the Oracle** (`0.0s - 1.8s` on 7s cut, or `0.0s - 3.0s` with lead-in) | Opening swell / *"Decisions..."* | Low-angle push-in (35mm -> 50mm), dead-level horizon on dark reflective obsidian stage (`@stage`). | Stage starts dark and empty. A pinpoint cyan spark ignites at center, expanding organically into the living, swirling 3D glass `@oracle` orb with orbiting particle rings and crackling internal energy. | *Not yet in frame.* |
| **Beat 2: Breakthrough** (`1.8s - 2.6s`) | Impact hit / *"it really..."* | Slight dynamic push-back / shockwave recoil on impact, staying eye-level. | The `@llama` (compact proportions, orange headphones, sunset sunglasses) launches and **bursts straight through the center of the `@oracle`**, shattering outer cyan glass sparks outward while the Oracle reforms behind him. He lands solidly on all four hooves on the reflective floor. | **State 1: Confident / Cool.** Cheeky, relaxed smirk as he lands and settles his hooves. |
| **Beat 3: The Audio Whip & Rear Strike** (`2.6s - 4.4s`) | *"...whips a llama's ass!"* | Smooth theatrical arc/orbit starting front-3/4, sweeping around the Llama's flank toward his back/side so the viewer clearly sees the strike. | Bright cyan-and-magenta electric audio energy (`@wave`) erupts **directly out of the `@oracle`**, coils around the Oracle, then whips forward around the Llama in a tight arc, **snapping behind him and striking straight into his rear / lower back**, surging visibly up his spine into his torso. Fur bristles along the path of the charge. | **State 2: Sudden Jolt (Single Transition).** Eyes widen behind sunglasses, ears pin back, body tenses upward **once** at the exact moment of rear impact. *(No early scream yet.)* |
| **Beat 4: Electric Surge & Theatrical Scream** (`4.4s - 5.8s`) | *LLAMA SCREAM!* | Theatrical dramatic whip-orbit / push-in from side-3/4 straight to hero front close-up as the camera sweeps around him. | The electric current that entered his back stays **visibly active** — crackling cyan/magenta arcs ripple through his golden fur, up his neck, and erupt out around his headphones and open mouth. He throws his head toward the camera and lets out **one sustained, wide-open-mouth scream** timed strictly to the scream peak. | **State 3: Full Scream (Peak Only).** Jaw snaps wide open once at `4.8s`, holds open through the peak (`5.4s`), then begins closing as the scream drops (`5.7s`). *(Zero double-reaction.)* |
| **Beat 5: Pullback & Hero Brand Lockup** (`5.8s - 7.08s`) | Low settle / chime tail | Smooth, steady dolly-back to clean wide hero framing. | The electric arcs settle smoothly from the Llama's fur back into a sleek living ribbon flowing between the `@oracle` (hovering behind/beside him) and the Llama. The Llama shakes off the charge, settles into a cool confident stance on the right/left, leaving clean dark negative space for the official **`DecisionsAI` logo** composited cleanly in post via HyperFrames/Cutroom. | **State 4: Recovered Smirk.** Mouth closes, cool composed grin returns, holding steady to the final frame. |

---

## 4. Reference Package & Blender Blockout Contract (Before Any Video Spend)

1. **Blender Blockout (`@vid1`):**
   - `Llama_Proxy`: Red/black striped articulated stand-in (head, ears, neck, torso, 4 legs, jaw rig that opens **once** at the scream frame) so Seedance sees exact posture, head turn, and jaw timing.
   - `Oracle_Proxy`: Bright cyan wireframe/sphere with expanding scale and burst particles.
   - `Whip_Proxy`: Bright magenta glowing tube/spline animated along the exact 3D curve: Oracle -> wrap -> behind Llama -> into rear/lower back -> up spine -> crackling aura -> settles back to Oracle.
   - `MainCamera`: Single continuous animated camera with exact focal length keyframes and smooth curves.
2. **Reference Sheets (Generated & Approved Before Video):**
   - `@stage`: Photorealistic dark reflective obsidian stage rendered from Blender's grayscale frame.
   - `@llama`: 5-view character sheet (front, 3/4, side profile, back/rear view, close-up face + headphones/sunglasses + fur texture).
   - `@oracle`: Crisp multi-angle sheet derived directly from `0.webm`.
   - `@wave`: Crisp reference derived directly from `voice.gif` showing the exact cyan/blue/magenta waveform energy.

---

## 5. Skill Upgrades to Implement

To make this our permanent default across all future video work, we should update our skills:
1. **Upgrade `intro-video-director` (`~/.agents/skills/intro-video-director/SKILL.md`):**
   - Replace the old "4-5 isolated storyboard PNGs" pipeline with the **Blender Blockout (`@vid1`) + Multi-View Reference Sheets + Single-Pass Video-Conditioned Seedance 2.5 (480p Draft -> 1080p Final) + HyperFrames Logo Overlay** pipeline.
   - Add a **Mandatory Pre-Blockout Director Intake** (camera feel, focal length, timing/duration, exact cause-and-effect continuity table).
   - Add an **Expression & VFX Continuity State Table** rule (explicitly forbidding duplicated expressions or vanishing VFX across beats).
   - Add a **Hard Approval Gate** requiring user sign-off on the Blender blockout MP4 and Reference Sheets before any credit spend.
2. **Create a Reusable `blender-blockout-director` Skill (or integrate into `ai-video-storyboard`):**
   - Standardize color-coded proxy legends, whole-second segment splitting, grayscale-to-photoreal location conversion, and Seedance 2.5 `@vid1` + `@asset` master prompt templates.
```

### 7b. Original 7.08s storyboard (DecisionsAI/output/intro_storyboard/STORYBOARD.md)

```markdown
# DecisionsAI Intro Clip Storyboard (7.08s)

Generated via **Lepton + Kie.ai (`kie:nano-banana-pro`)** using your exact DecisionsAI Oracle (`0.webm`) and Headphone Llama (`llama.png`) as living 3D character and prop identity references (full volumetric 3D lighting, wind-blown fur, expressive poses, and 3D glass orb).

- **Audio track:** `decisions_intro_audio_7.08s.mp3` (`7.08s`, plays in full with zero fade-out clipping)
- **Beat 1 (`0.0s - 1.8s`):** `01_ignite_0.0s-1.8s.png` - Living 3D cyan/blue volumetric glass Oracle orb levitating over a reflective obsidian floor with crackling cyan lightning and orange sparks on the opening swell (`1.0s` peak)
- **Beat 2 (`1.8s - 3.3s`):** `02_explode_reveal_1.8s-3.3s.png` - Living 3D shaggy golden Headphone Llama (orange headphones, cables, sunset sunglasses, cheeky grin, wind-blown fur) revealed beside the exploding 3D cyan and orange Oracle shockwave on the `2.5s` peak
- **Beat 3 (`3.3s - 5.2s`):** `03_llama_player_3.3s-5.2s.png` - Living 3D Llama leaning in with a smirk, hoof near a glowing holographic 3D cyan audio waveform while the 3D Oracle hovers behind its shoulder reflecting in its sunglasses on the `4.0s` flourish
- **Beat 4 (`5.2s - 7.08s`):** `04_hero_lockup_5.2s-7.08s.png` - Full-body living 3D Headphone Llama standing beside the glowing 3D Oracle orb and floating glass waveform pill with clean bold 3D-lit `DecisionsAI` title holding cleanly to `7.08s`
```

### 7c. Audio-locked 10.08s storyboard (DecisionsAI_Intro_Video/media/STORYBOARD.md)

```markdown
# DecisionsAI intro | 10.080 seconds at 24 fps

[View the storyboard](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/project-file?path=.planning%2FIntro%20storyboard%20frames%20and%20direction.pdf)

Play Oracle-glow-10.08s.wav from zero. The rising tone is already mixed in. The original chime starts at 3.000 s.

- [F000 / 0.000 s / Empty stage](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_000)  Hold the wet stage in silence until the first light appears.
- [F012 / 0.500 s / First light](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_012)  One clear high tone fades in with the cyan glint.
- [F030 / 1.250 s / The Oracle forms](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_030)  The tone grows brighter as the glass forms around the blue core.
- [F054 / 2.250 s / Move closer](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_054)  The pitch rises smoothly as the camera moves closer.
- [F072 / 3.000 s / The chime begins](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_072)  The tone bridges the lead-in and cuts on the first hit at 3.177 s.
- [F076 / 3.167 s / Break through](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_076)  On the first hit, he jumps through the glass. The wave escapes with him.
- [F080 / 3.333 s / Clear the shell](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_080)  The nearest shards pass the lens. His headphones and fur follow through.
- [F083 / 3.458 s / Settle once](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_083)  His shoulders absorb the landing. Keep his feet planted as the Oracle reforms.
- [F106 / 4.417 s / Follow the crest](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_106)  Stay at eye level. The pulse slips past the far ear, then sweeps towards the lens.
- [F135 / 5.625 s / Meet his gaze](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_135)  The wave crosses his chest and glints in the lenses. Keep the camera level.
- [F152 / 6.333 s / Reverse](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_152)  The crest disappears behind his ear. He follows with one small turn.
- [F174 / 7.250 s / Gather the wave](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_174)  The coil tightens. The Oracle passes behind him to the right. Settle into profile.
- [F182 / 7.583 s / Take a breath](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_182)  His lips part just before the rise. Hold the same eye-level profile through the scream.
- [F189 / 7.875 s / Scream begins](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_189)  His jaw is fully open as the high note takes hold. The wave leaves his mouth.
- [F202 / 8.417 s / Wave peaks](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_202)  The crest surges towards us. Keep his head level and begin closing his jaw at 8.79 s.
- [F218 / 9.083 s / Recover](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_218)  The note has faded. His smile returns as the camera pulls back and the wave circles him.
- [F219 / 9.125 s / Standing reveal](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_219)  Cut wide at the end of the curl. Keep the Oracle behind him on the right.
- [F223 / 9.292 s / Logo settles](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/interface-shots/shot_tide_223)  The original logo holds on the left. Let the last ripple fade through 10.080 s.

## Motion preparation

Board 259 contains six independent first and last frame pairs for the local Veo 3.1 Fast configuration. These are prepared directions only. Its 8 s output length is independent of the edit. Select a usable native-speed action within each take. Reject timing drift instead of speeding up a whole clip. Never submit the entire storyboard as a pair.

For a later Cutroom session through Lepton, verify the live model and role support first. For a multi-reference Seedance route, use F135 as identity and add just the relevant action frames in chronological order. Treat them as visual guides. Keep the camera and performance directions below. Check the actual outgoing images before spending.

- **Oracle approach / F000 to F072**  Hold on the empty wet stage. A pinpoint appears at centre, then grows into a suspended cyan glass Oracle. Push in steadily at moderate speed. Keep the shell intact and the horizon level. No characters, wave or text.
- **Breakthrough / F072 to F083**  At the first impact the llama bursts through the centre with the wave. Let the glass pass the lens. Absorb the landing with one dip of the shoulders.
- **Bank / F083 to F135**  Hold the camera at eye level. The crest clears the far ear and passes close to the lens. He follows the pulse and returns his gaze to us.
- **Reverse / F135 to F182**  The wave turns behind the ear and curls around the shoulders. The Oracle glides behind the head to screen right. Settle smoothly on the right-facing profile as the lips part.
- **Scream / F182 to F202**  Lock the eye-level profile. Open the jaw during the first third of this beat. Sustain the note with the mouth wide open while the pulse grows and banks out towards the lens.
- **Release / F202 to F218**  Hold the profile as the note falls, then close the jaw and ease back to reveal his stance. The wave curls behind his shoulders.

## Cutroom assembly

Use the mixed WAV once at zero, with no additional delay. F072 starts the original audio. The first strong transient is F076. Keep the camera at eye level during the bank and scream. Round the lips at F182, open fully by F189, hold through F202 and relax as the high note falls at F211. The waveform carries the motion. Track a single depth curve from the Oracle around the far shoulder, forward across the lens, behind the neck and back to the mouth. Match the player wave in voice.gif. Use a foreground matte and rear pass. The stills show the intended composite. Replace any baked guide wave before adding a separate pass so there is only one pulse.

At F219 cut to the standing plate. Slide the official transparent mark from slightly right of its destination to x 86 and y 225 on a 1280 by 720 canvas, preserving the original 527 by 195 pixel artwork by F223. Keep the pulse moving clear of the letters. Hold through F241 and trim to the 10.080 s audio tail. F223 is an edit preview only.

## Previous take

[Original KIE cut](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/generative-video/intro-lepton-v1-final) and [raw motion](http://127.0.0.1:8765/api/workflows/studio/plan-workspaces/32/generative-video/intro-lepton-v1-motion) remain available for comparison. The former stepping direction and old frame order are retired.
```
