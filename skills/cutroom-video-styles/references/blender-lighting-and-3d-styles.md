# Blender Lighting Presets & 3D Video Style Blueprints

Directly adapted from `references/explainer-video/core/runtime/physical-world.js` and the 132-style catalog for use in Cutroom's `blender_previz_runner.py`, `blender_3d_layer.py`, and `cutroom_3d_templates.py`.

## 1. Six Physical-World Lighting Presets (Blender EEVEE / Cycles Ready)

When setting up a Blender world shader + 3-point rig (World/Hemi fill + Key Sun with soft shadows + Rim light + AgX/ACESFilmic view transform), choose one of these 6 calibrated moods instead of defaulting to dark neon:

| Preset | Mood / Use Case | Background Gradient (Top -> Bottom) | Key Sun Color / Intensity / Pos | Rim Color / Intensity / Pos | Floor | Ink Primary / Accent |
| --- | --- | --- | --- | --- | --- | --- |
| `gallery-daylight` | Bright museum studio, product reveals, clean explainers | `#FBF9F5` -> `#EAE5DC` | `#FFF6E8` / `2.35` / `[9, 15, 10]` | `#DBEAFE` / `0.55` / `[-10, 6, -8]` | `#ECE7DE` | `#14161C` / `#E11D48` |
| `stratosphere-noon` | High-altitude scale, aerospace, big comparisons | `#1E4E8C` -> `#DCEAF7` | `#FFFBEB` / `2.60` / `[12, 20, 11]` | `#93C5FD` / `0.70` / `[-12, 8, -10]` | `#E2E8F0` | `#0F172A` / `#2563EB` |
| `desert-monument` | Warm afternoon long shadows, monoliths, monumental data | `#DFC9A6` -> `#F5EDE0` | `#FFDF9E` / `2.85` / `[15, 11, 8]` | `#FDE68A` / `0.45` / `[-10, 5, -9]` | `#DECBB1` | `#1C1917` / `#C2410C` |
| `sunlit-concrete` | Architectural clarity, physical demos, engineering | `#F2EFE9` -> `#DDD7CC` | `#FFF2D6` / `2.75` / `[11, 13, 7]` | `#E2E8F0` / `0.50` / `[-9, 7, -7]` | `#E3DED4` | `#18181B` / `#DC2626` |
| `sunset-ocean` | Dramatic horizon, cinematic intros, emotional arcs | `#1A162B` -> `#D97736` | `#FF9E44` / `3.10` / `[0, 5.5, -18]` | `#38BDF8` / `0.65` / `[-9, 7, 10]` | `#071224` | `#FAF8F5` / `#FDBA74` |
| `noir-maquette` | Spotlighted miniature diorama, investigations, tech drama | `#0F1117` -> `#1B1F2A` | `#FFF1D6` / `3.20` / `[7, 15, 8]` | `#67E8F9` / `0.85` / `[-10, 6, -9]` | `#141720` | `#F8FAFC` / `#F43F5E` |

Note on coordinate systems: `physical-world.js` uses Three.js Y-up `[x, y, z]`. In Blender Z-up, map `[x, y, z]` -> `(x, -z, y)` for light positions.

## 2. Highest-Value Style Blueprints for Cutroom & Blender

When the optional reference clone is present at `../references/explainer-video`, each blueprint lives in `../references/explainer-video/styles/<slug>/` with a `STYLE.md` (camera plan, timing, art direction, palette) and `demo/index.html` (working code reference).

### Product, SaaS & Developer 3D Showcases (great for `cutroom_3d_templates.py` + `blender_3d_layer.py`)
- `macbook-3d-showcase`: Daylight studio titanium laptop reveal
- `saas-spatial-tour`: Linear-grade spatial glass UI walkthrough
- `iphone-spatial-reel`: Warm 3D mobile studio reel
- `spatial-command-k`: Command-K spotlight bar + floating spatial panels
- `bento-keynote`: Apple-style keynote bento spec grid
- `github-3d-skyline`: 3D commit skyline reveal
- `cli-terminal-launch`: Frosted CLI walkthrough with cursor zoom
- `agent-swarm-orch`: Multi-agent topology & live packet flow
- `cinema-code-diff`: Code diff & performance flamegraph

### 3D Cutaways, Architecture & Spatial Reconstructions (great for `blender_previz_runner.py` + `blender_shot_pipeline.py`)
- `fern-3d-crime-room`: Isometric 3D architectural diorama with lowering cutaway wall, single shadow-casting key, logarithmic camera distance easing, and overhead plan transition
- `hoog-3d-monolith`: Stylized 3D civil engineering & moving architecture
- `exploded-3d`: 3D compute node / hardware vertical exploded cutaway
- `branch-hardware-3d`: 3D microchip & silicon layer cutaway
- `machine-cutaway-3d`: Mechanical cutaway with articulated parts
- `civic-infra-exploded`: Infrastructure exploded layers
- `wealth-scale-skyscraper` / `globaldata-3d-scale` / `realdata-3d-columns`: 3D physical scale comparisons in studio or city environments
- `domino-chain-3d`: Exponential 3D domino chain for compounding/leverage stories
- `finance-diorama-3d`: Stylized miniature 3D diorama storytelling

### Editorial, Maps & High-Retention Motion Graphics (great for HyperFrames)
- `vox-halftone`: Editorial halftone, relief maps, highlighter sweeps
- `lemmino-noir-dossier`: Minimalist dark mystery dossier & timelines
- `magnates-corkboard`: Investigative evidence board & ledger trails
- `swiss-kinetic`: Swiss grid kinetic typography manifesto
- `liquid-glass-manifesto`: Optical glass & editorial serif reveals
- `kinetic-stomp-drums`: Fast percussion-synced full-bleed type cards
- `before-after-ux-slider`: Split wipe UX comparison
- `old-vs-new-workflow`: Manual vs AI split-clock comparison
- `system-arch-iso`: Isometric cloud architecture diagram
- `3d-globe-network` / `geopolitics-chokepoint`: 3D globe routes & map flyovers

For all 132 styles (when the optional reference clone is present):
`../references/explainer-video/skills/explainer-video/references/style-catalog.md`
