"""Deterministic CSS-3D HyperFrame templates driven by `window.__timelines` for 1:1 preview/export parity."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

THREE_D_TEMPLATES: tuple[str, ...] = (
    "3d-device-frame",
    "3d-camera-tilt",
    "3d-floating-hero",
)


def _body_for_template(
    *,
    template: str,
    title: str,
    subtitle: str,
    badge: str,
    media_rel_path: str,
    accent_color: str,
    tilt_x: float,
    tilt_y: float,
    orbit_deg: float,
    dur: float,
) -> str:
    safe_title = html.escape(title)
    safe_sub = html.escape(subtitle)
    safe_badge = html.escape(badge or "3D SHOWCASE")
    img_src = f"../../{media_rel_path.lstrip('/')}" if media_rel_path else ""
    screen_html = (
        f'<img src="{html.escape(img_src)}" alt="{safe_title}">'
        if img_src
        else f'<div class="mock-ui"><div class="mock-top"><span></span><span></span><span></span><em>{safe_badge}</em></div><div class="mock-hero"><h1>{safe_title}</h1><p>{safe_sub}</p><div class="mock-bar"><i></i></div></div></div>'
    )

    if template == "3d-device-frame":
        inner = f"""
        <div class="scene" id="scene">
          <div class="floor-shadow" id="shadow"></div>
          <div class="device" id="rig">
            <div class="bezel">
              <div class="screen">{screen_html}</div>
              <div class="glare" id="glare"></div>
            </div>
            <div class="side-rim"></div>
          </div>
          <div class="caption-pill" id="pill"><span>{safe_badge}</span><strong>{safe_title}</strong></div>
        </div>
        """
    elif template == "3d-camera-tilt":
        inner = f"""
        <div class="scene" id="scene">
          <div class="stage-card" id="rig">
            <div class="stage-frame">{screen_html}</div>
            <div class="glare" id="glare"></div>
          </div>
          <div class="badge-tag" id="pill"><span>{safe_badge}</span><strong>{safe_title}</strong></div>
        </div>
        """
    else:  # 3d-floating-hero
        inner = f"""
        <div class="scene" id="scene">
          <div class="glow" id="shadow"></div>
          <div class="hero-card" id="rig">
            <div class="eyebrow">{safe_badge}</div>
            <h1>{safe_title}</h1>
            <p>{safe_sub}</p>
            {f'<div class="hero-media"><img src="{html.escape(img_src)}" alt=""></div>' if img_src else '<div class="bar-track"><i></i></div>'}
          </div>
        </div>
        """

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta data-duration="{dur:.2f}">
<title>{safe_title}</title>
<style>
  @font-face {{ font-family: "Q"; src: url("../../assets/Quicksand.woff2"); }}
  :root {{ --accent: {html.escape(accent_color)}; }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; padding: 0; width: 100%; height: 100%;
    overflow: hidden; background: transparent !important;
    color-scheme: dark light; font-family: "Q", system-ui, -apple-system, sans-serif;
    display: flex; align-items: center; justify-content: center;
  }}
  .scene {{
    position: relative; width: 88%; height: 84%;
    perspective: 1400px; display: flex; flex-direction: column;
    align-items: center; justify-content: center;
  }}
  .floor-shadow, .glow {{
    position: absolute; bottom: 8%; width: 68%; height: 22%;
    border-radius: 999px;
    background: radial-gradient(ellipse at center, color-mix(in srgb, var(--accent) 42%, rgba(0,0,0,0.75)), transparent 72%);
    filter: blur(18px); transform: rotateX(78deg);
  }}
  .device, .stage-card, .hero-card {{
    position: relative; transform-style: preserve-3d;
    border-radius: 20px; border: 2px solid color-mix(in srgb, var(--accent) 65%, rgba(255,255,255,0.28));
    background: rgba(11, 16, 36, 0.92);
    box-shadow: 0 28px 68px rgba(0, 0, 0, 0.56), 0 0 0 1px rgba(255,255,255,0.08) inset;
    overflow: hidden;
  }}
  .device {{ width: 84%; aspect-ratio: 16 / 10; padding: 12px; }}
  .stage-card {{ width: 88%; aspect-ratio: 16 / 9; }}
  .hero-card {{
    width: 78%; padding: 34px 40px; color: #f8fafc;
    box-shadow: 0 28px 72px rgba(0, 0, 0, 0.58), 0 0 42px color-mix(in srgb, var(--accent) 26%, transparent);
  }}
  .bezel, .screen, .stage-frame {{ width: 100%; height: 100%; border-radius: 12px; overflow: hidden; background: #090e22; }}
  .screen img, .stage-frame img, .hero-media img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  .hero-media {{ margin-top: 16px; height: 220px; border-radius: 12px; overflow: hidden; border: 1px solid rgba(255,255,255,0.14); }}
  .glare {{
    position: absolute; inset: 0; pointer-events: none;
    background: linear-gradient(122deg, transparent 22%, rgba(255,255,255,0.16) 48%, transparent 72%);
  }}
  .mock-ui {{ width: 100%; height: 100%; display: flex; flex-direction: column; padding: 18px 24px; color: #f8fafc; background: radial-gradient(circle at 20% 15%, rgba(56,189,248,0.18), rgba(11,16,36,0.96)); }}
  .mock-top {{ display: flex; align-items: center; gap: 7px; font-size: 12px; color: #94a3b8; }}
  .mock-top span {{ width: 10px; height: 10px; border-radius: 999px; background: rgba(255,255,255,0.22); }}
  .mock-top em {{ margin-left: auto; font-style: normal; color: var(--accent); font-weight: 700; letter-spacing: 0.08em; }}
  .mock-hero {{ flex: 1; display: flex; flex-direction: column; justify-content: center; gap: 10px; }}
  .mock-hero h1, .hero-card h1 {{ margin: 0; font-size: 38px; line-height: 1.12; letter-spacing: -0.02em; }}
  .mock-hero p, .hero-card p {{ margin: 0; font-size: 18px; color: #cbd5e1; }}
  .eyebrow {{ font-size: 12px; font-weight: 700; letter-spacing: 0.14em; text-transform: uppercase; color: var(--accent); margin-bottom: 10px; }}
  .bar-track, .mock-bar {{ height: 6px; width: 42%; border-radius: 999px; background: rgba(255,255,255,0.12); overflow: hidden; margin-top: 12px; }}
  .bar-track i, .mock-bar i {{ display: block; height: 100%; width: 72%; background: var(--accent); border-radius: 999px; }}
  .caption-pill, .badge-tag {{
    position: absolute; bottom: 2%; left: 50%; transform: translateX(-50%);
    display: inline-flex; align-items: center; gap: 10px; padding: 9px 18px; border-radius: 999px;
    background: rgba(11, 17, 36, 0.94); border: 1px solid var(--accent); color: #f8fafc;
    font-size: 15px; box-shadow: 0 10px 28px rgba(0, 0, 0, 0.48); white-space: nowrap;
  }}
  .caption-pill span, .badge-tag span {{ color: var(--accent); font-weight: 700; font-size: 12px; letter-spacing: 0.08em; }}
</style>
</head>
<body>
{inner}
<script>
(function() {{
  const DUR = {dur:.4f};
  const TILT_X = {tilt_x:.3f};
  const TILT_Y = {tilt_y:.3f};
  const ORBIT = {orbit_deg:.3f};
  const TEMPLATE = {json.dumps(template)};
  const rig = document.getElementById("rig");
  const shadow = document.getElementById("shadow");
  const glare = document.getElementById("glare");
  const pill = document.getElementById("pill");

  function seek(t) {{
    const clamped = Math.max(0, Math.min(DUR, Number(t) || 0));
    const p = clamped / Math.max(0.05, DUR);
    const inK = Math.min(1, p / 0.18);
    const outK = p > 0.85 ? Math.max(0, (1 - p) / 0.15) : 1;
    const vis = inK * outK;
    const ease = inK * inK * (3 - 2 * inK);
    const rx = TILT_X * (1 - 0.35 * p) + (TEMPLATE === "3d-floating-hero" ? Math.sin(p * Math.PI * 2) * 4 : 0);
    const ry = TILT_Y + (p - 0.5) * ORBIT;
    const scale = 0.88 + 0.12 * ease;
    const ty = (1 - ease) * 26 + (TEMPLATE === "3d-floating-hero" ? Math.sin(p * Math.PI * 2) * 8 : 0);
    if (rig) {{
      rig.style.opacity = String(vis.toFixed(4));
      rig.style.transform = "translateY(" + ty.toFixed(2) + "px) rotateX(" + rx.toFixed(2) + "deg) rotateY(" + ry.toFixed(2) + "deg) scale(" + scale.toFixed(4) + ")";
    }}
    if (shadow) {{
      shadow.style.opacity = String((0.72 * vis).toFixed(4));
      shadow.style.transform = "rotateX(78deg) translateX(" + (-ry * 1.4).toFixed(1) + "px) scale(" + (0.9 + 0.12 * ease).toFixed(3) + ")";
    }}
    if (glare) glare.style.opacity = String((0.35 + 0.45 * Math.sin(p * Math.PI)).toFixed(3));
    if (pill) pill.style.opacity = String(vis.toFixed(4));
  }}

  window.__timelines = {{ main: {{ seek: seek, pause: function() {{}}, duration: function() {{ return DUR; }} }} }};
  window.addEventListener("message", function(ev) {{
    if (ev && ev.data && ev.data.type === "hf-seek") seek(ev.data.time);
  }});
  seek(0);
}})();
</script>
</body>
</html>
"""


def scaffold_3d_hyperframe(
    hf_dir: Path,
    *,
    template: str = "3d-device-frame",
    title: str,
    subtitle: str = "",
    badge: str = "",
    media_rel_path: str = "",
    accent_color: str = "#f97316",
    duration_s: float = 5.0,
    tilt_x: float = 12.0,
    tilt_y: float = -14.0,
    orbit_deg: float = 16.0,
    width: int = 1280,
    height: int = 720,
) -> dict[str, Any]:
    """Write a deterministic CSS-3D HyperFrame composition (`index.html` + `hf_meta.json`)."""
    tpl = template if template in THREE_D_TEMPLATES else THREE_D_TEMPLATES[0]
    hf_dir.mkdir(parents=True, exist_ok=True)
    dur = max(0.5, float(duration_s or 5.0))
    html_src = _body_for_template(
        template=tpl,
        title=title,
        subtitle=subtitle,
        badge=badge,
        media_rel_path=media_rel_path,
        accent_color=accent_color,
        tilt_x=float(tilt_x),
        tilt_y=float(tilt_y),
        orbit_deg=float(orbit_deg),
        dur=dur,
    )
    (hf_dir / "index.html").write_text(html_src, encoding="utf-8")
    meta = {
        "title": title,
        "subtitle": subtitle,
        "badge": badge,
        "template": tpl,
        "media_path": media_rel_path,
        "accent_color": accent_color,
        "duration_s": dur,
        "tilt_x": float(tilt_x),
        "tilt_y": float(tilt_y),
        "orbit_deg": float(orbit_deg),
        "width": int(width),
        "height": int(height),
    }
    (hf_dir / "hf_meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return {
        "slug": hf_dir.name,
        "title": title,
        "template": tpl,
        "duration_s": dur,
        "canvas_width": int(width),
        "canvas_height": int(height),
    }
