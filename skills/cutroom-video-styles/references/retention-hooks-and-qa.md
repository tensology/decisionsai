# Retention Hooks, Visual Structures & Dual-Aspect QA Gates

Adapted from `references/explainer-video/skills/explainer-video/references/retention-hooks.md` and `dual-aspect-qa.md` for Cutroom HyperFrames, storyboards, and Playwright/FFmpeg export QA.

## 1. Five Opening 3-Second Hook Formulas

1. **The Price Paradox**: Show the sticker price (`$29`) next to the hidden unit cost (`$92`), then slam the loss badge (`-$19`).
2. **The Divergence Gap**: Draw two lines starting together in a baseline year before splitting sharply (`+410%` vs `+12%`).
3. **The Myth Redaction**: Display the conventional claim, sweep a redaction bar or strikethrough across the false word, and stamp the real driver above it.
4. **The Scale Shock**: Place a familiar baseline on the left (`1px` or `$1K`), then pan/crane as the comparison structure towers across the frame.
5. **The Chokepoint Zoom**: Start wide on a map or system topology, then push 3x into the single bottleneck node where flow concentrates.

## 2. Eight Concept-to-Visual Structures (Replace Bullet Walls)

| Concept Type | Visual Structure |
| --- | --- |
| Cause -> Effect / Pipeline | Connected nodes with animated directional flow packets |
| Before vs. After / A vs. B | Split arena or opposing-accent comparison bars/wipe |
| Growth / Crash Over Time | Animated line/area chart with live tracking tip callout |
| Financial / Market Mechanics | Candlestick + moving average or animated donut breakdown |
| Geographic / Supply Chain | Map projection + curved route arcs + animated pins |
| System / Hardware Layers | Isometric 2.5D stack or Blender 3D vertical exploded layers |
| Software / CLI Workflow | Clean window chrome with typed command + focused cursor zoom |
| Probability / Compounding | Deterministic seeded particle/dot simulation sorting into buckets |

## 3. Native Dual-Aspect Safe Zones (`16:9` and `9:16`)

Never letterbox or crop `16:9` into `9:16`. Author responsive layouts for both:

| Aspect | Resolution | Safe X (`left .. right`) | Safe Y (`top .. bottom`) | Layout Pattern |
| --- | :---: | :---: | :---: | --- |
| **`16:9`** | `1920 x 1080` | `96 .. 1824` (`w: 1728`) | `72 .. 988` (`h: 916`) | 2-column spread, panoramic chart/map, bottom caption & chapter rail |
| **`9:16`** | `1080 x 1920` | `72 .. 1008` (`w: 936`) | `140 .. 1700` (`h: 1560`) | Vertical stack (header -> focal visual -> metric chips -> caption above bottom 220px Shorts/Reels UI chrome) |

## 4. Automated Visual QA Gate Thresholds (Readcheck Pattern)

When adding or running automated Playwright/OpenCV QA on Cutroom HyperFrames or rendered frames, enforce these 4 checks:

1. **Zero JS Runtime Errors**: Fail immediately on uncaught exceptions or broken asset/module loads.
2. **Frame Boundary Clearance**: Every visible non-decorative text box (`alpha >= 0.45`) must stay at least **`14px`** inside the canvas edges.
3. **Zero Text Collisions**: Pairwise intersection-over-minimum-box-area between text labels must not exceed **`32%`** (excluding intentional angled stamp overlays).
4. **Non-Blank & Non-Static Verification**: Grayscale pixel standard deviation `>= 4.5` (not blank/solid) and frame-to-frame motion delta `>= 1.2` across animated spans (not frozen).

Reference implementation (when `../references/explainer-video` is present):
`../references/explainer-video/core/render/readcheck.mjs`
