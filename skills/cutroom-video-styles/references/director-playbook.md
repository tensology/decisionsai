# Cutroom Director Playbook (Adapted from explainer-video)

Core philosophy: Generic agent videos look like either PowerPoint slideshows or dark-blue SaaS dashboards of glowing rounded rectangles. Direct every scene as a physical place or event (a sunlit concrete room, a draining glass tank, a desert monolith, an exploded mechanical assembly) paired with restrained typography and disciplined sound design.

## 0. The Physical-World Art Direction Manifesto

Pass these 4 checks before building a Blender scene, HyperFrame template, or storyboard beat:

1. **Physical Consequence Over Dashboard Cards**: Write a one-sentence visual brief first: *"The viewer sees [physical object] do [physical action] in [believable environment], revealing [idea]."* Avoid wrapping ideas inside generic dark rounded UI boxes or decorative progress bars when a physical object or 3D scene can carry the tension directly.
2. **The Two-Second No-Text Test**: Hide all text for 2 seconds. Does the lighting, scale, and physical motion still communicate the tension? If hiding text leaves only glowing rectangles, redesign around a spatial metaphor.
3. **Break the Dark-UI Monoculture**: Do not default every video to dark-blue neon. Alternate deliberately across bright daylight (`gallery-daylight`), high-altitude sky (`stratosphere-noon`), warm desert shadows (`desert-monument`), sunlit architecture (`sunlit-concrete`), dramatic sunset (`sunset-ocean`), and spotlighted maquettes (`noir-maquette`) with ACES/AgX filmic tone mapping and real cast shadows.
4. **Typographic Restraint (Type Budget)**: Treat type as either a monumental focal mass or a quiet borderless guide. Budget at most **1 primary phrase/number + 1 short supporting line per beat**. Cut tiny uppercase eyebrow clutter and heavy black subtitle boxes unless the style explicitly depicts a terminal or broadcast feed.

## 1. Five Golden Rules of High-Retention Pacing

1. **Open With a Physical Paradox or Pattern Interrupt (0.0s - 3.5s)**: Never open with "Welcome to our video about X." Open directly on physical scale, contradiction, or a fourth-wall break.
2. **Motivated Camera & Earned Holds**: Camera moves should reveal scale or shift the viewer's relationship to the subject (craning up, pushing into a mechanism, holding steady on a focal moment). Never float aimlessly just to keep pixels moving.
3. **Progressive Visual Build (Never Dump Everything at t=0)**: Stagger reveals in narration order:
   - Establish stage/container (`0.0s - 0.3s`).
   - Animate the primary curve, motion, or mechanism (`0.3s - 1.6s`) with crisp easing/springs.
   - Trigger the highlight, stamp, or reveal on the exact punchline timestamp (`1.6s - 2.4s`) paired with a frame-accurate Foley cue.
   - Hold `0.8s - 1.2s` so the eye absorbs the takeaway before cutting.
4. **Beat Pacing**: Change visual focal state or camera framing every **3.5 - 5.0 seconds**.
5. **Deterministic Time Contract**: Every procedural or HyperFrame animation must be a pure function of `t` (no `Math.random()` or `Date.now()`) so preview scrubbing and headless export match frame-for-frame.

## 2. Sound Design & Broadcast Mastering Map

| Visual Action | Foley Archetype | Target Gain |
| --- | --- | :---: |
| Card / paper entrance | `paper_flip` or `whoosh` | `0.65 - 0.80` |
| Marker / highlighter sweep | `marker` | `0.75 - 0.90` |
| Metric badge / pin pop | `pop` or `chime` | `0.60 - 0.75` |
| Big stamp / tier slam / verdict | `stamp` or `sub_drop` | `0.75 - 0.85` |
| Code typing / CLI command | `keystroke` | `0.45 - 0.60` |
| Radar / telemetry lock | `radar_ping` or `data_tick` | `0.55 - 0.70` |
| Tension buildup before reveal | `riser` | `0.65 - 0.75` |

### Underscore BGM Archetypes (keep clear of 200Hz - 4kHz vocal band)
- `editorial_pulse`: Warm rhythmic pluck + chord progression (Vox / Swiss / editorial)
- `minimal_pad`: Deep contemplative ambient fifths (mindset / math / clean explainers)
- `cyber_grid`: Crisp synth pulse (AI pipelines / CLI / blueprint / 3D networks)
- `docu_drone`: Cinematic investigative tension (dossiers / maps / reconstructions)
- `bento_warm`: Bright modern product chords (SaaS / product launches / keynotes)
- `finance_drive`: Propulsive minor-seventh pulse (wealth / rankings / data races)

### Mastering Spec
- Duck underscore BGM by **`-9 dB`** whenever narrator speech is active.
- Normalize final stereo master to **`-14 LUFS`** / **`-1.5 dBTP`** (YouTube broadcast target).
- Optional local reference synthesis & mastering scripts (when `../references/explainer-video` is present):
  - `../references/explainer-video/core/audio/synth_audio.py`
  - `../references/explainer-video/core/audio/mix_master.py`
