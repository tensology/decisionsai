"""Server-side icon catalog and Chromium rasterizer for Cutroom `card` and styled `text` elements."""
from __future__ import annotations

import html
import math
from typing import Any

CUTROOM_ICONS: dict[str, str] = {
    "key": '<circle cx="8" cy="15" r="4.5"/><path d="M11.5 11.5L20 3M17 6l3 3M15 8l2.5 2.5"/>',
    "cpu": '<rect x="5" y="5" width="14" height="14" rx="2.5"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 1v4M15 1v4M9 19v4M15 19v4M1 9h4M1 15h4M19 9h4M19 15h4"/>',
    "bolt": '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
    "spark": '<path d="M12 2l2.6 6.8L21 11.5l-6.4 2.7L12 21l-2.6-6.8L3 11.5l6.4-2.7L12 2z"/>',
    "brain": '<circle cx="12" cy="12" r="9"/><path d="M8 12h8M12 8v8M9.2 9.2l5.6 5.6M14.8 9.2l-5.6 5.6"/>',
    "wave": '<path d="M2 12h3M6 7v10M10 4v16M14 7v10M18 9v6M21 12h1"/>',
    "sliders": '<path d="M4 6h16M4 12h16M4 18h16"/><circle cx="9" cy="6" r="2.2" fill="#0f172a"/><circle cx="15" cy="12" r="2.2" fill="#0f172a"/><circle cx="10" cy="18" r="2.2" fill="#0f172a"/>',
    "swap": '<path d="M7 16l-4-4 4-4M3 12h14M17 8l4 4-4 4M21 12H7"/>',
    "mail": '<rect x="2" y="4" width="20" height="16" rx="2.5"/><path d="M2 7l10 6.5L22 7"/>',
    "server": '<rect x="3" y="3" width="18" height="7" rx="2"/><rect x="3" y="14" width="18" height="7" rx="2"/><circle cx="7" cy="6.5" r="1" fill="currentColor"/><circle cx="7" cy="17.5" r="1" fill="currentColor"/>',
    "inbox": '<path d="M3 12l2-7h14l2 7v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-7z"/><path d="M3 12h5l2 3h4l2-3h5"/>',
    "qr": '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><path d="M14 14h3v3h-3zM18 18h3v3h-3zM14 20h2M20 14h1"/>',
    "chat": '<path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5c-1.4 0-2.8-.3-4-1L3 20.5l1.6-4.8A8.5 8.5 0 1 1 21 11.5z"/>',
    "link": '<path d="M10 13a5 5 0 0 0 7.1 0l2.8-2.8a5 5 0 0 0-7.1-7.1L11 4.8"/><path d="M14 11a5 5 0 0 0-7.1 0L4.1 13.8a5 5 0 0 0 7.1 7.1L13 19.2"/>',
    "phone": '<rect x="6" y="2" width="12" height="20" rx="3"/><path d="M11 18h2"/>',
    "shield": '<path d="M12 2l8 4v6c0 5.2-3.4 9.2-8 10.5C7.4 21.2 4 17.2 4 12V6l8-4z"/><path d="M9 12l2.2 2.2L15.5 10"/>',
    "monitor": '<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/>',
    "zoom": '<circle cx="10.5" cy="10.5" r="7"/><path d="M16 16l5 5M10.5 7.5v6M7.5 10.5h6"/>',
    "keyboard": '<rect x="2" y="5" width="20" height="14" rx="2.5"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01M6 12.5h.01M10 12.5h.01M14 12.5h.01M18 12.5h.01M7 16h10"/>',
    "screens": '<rect x="2" y="5" width="8.5" height="12" rx="1.5"/><rect x="13.5" y="3.5" width="8.5" height="7.5" rx="1.5"/><rect x="13.5" y="13.5" width="8.5" height="6" rx="1.5"/>',
    "snippet": '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/>',
    "cloud": '<path d="M12 13v8M4 14.9A7 7 0 1 1 15.7 8h1.8a4.5 4.5 0 0 1 2.5 8.2"/><path d="M8.5 17L12 13.5 15.5 17"/>',
    "grid": '<rect x="3" y="3" width="7.5" height="7.5" rx="1.5"/><rect x="13.5" y="3" width="7.5" height="7.5" rx="1.5"/><rect x="3" y="13.5" width="7.5" height="7.5" rx="1.5"/><rect x="13.5" y="13.5" width="7.5" height="7.5" rx="1.5"/>',
    "mic": '<rect x="9" y="2" width="6" height="11" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v5M8 22h8"/>',
    "file": '<path d="M6 2h9l5 5v15a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z"/><path d="M14 2v6h6M9 13h6M9 17h4"/>',
    "kanban": '<rect x="3" y="3" width="5" height="18" rx="1.5"/><rect x="10" y="3" width="5" height="12" rx="1.5"/><rect x="17" y="3" width="4" height="15" rx="1.5"/>',
    "volume": '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.5 8.5a5 5 0 0 1 0 7M18.8 5.5a9.5 9.5 0 0 1 0 13"/>',
    "avatar": '<circle cx="12" cy="8.5" r="4.5"/><path d="M4 21c0-4 3.6-7 8-7s8 3 8 7"/>',
    "upload": '<path d="M12 15V4M7.5 8.5L12 4l4.5 4.5"/><path d="M4 16v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"/>',
    "play": '<circle cx="12" cy="12" r="9.5"/><polygon points="10 8.2 16.8 12 10 15.8 10 8.2" fill="currentColor"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2.5"/>',
    "chart": '<path d="M3 20h18"/><rect x="5" y="11" width="3.5" height="9" rx="1"/><rect x="10.25" y="6" width="3.5" height="14" rx="1"/><rect x="15.5" y="13" width="3.5" height="7" rx="1"/>',
    "calendar": '<rect x="3" y="5" width="18" height="16" rx="2.5"/><path d="M3 10h18M8 2.5v4M16 2.5v4"/>',
    "terminal": '<rect x="2.5" y="4" width="19" height="16" rx="2.5"/><path d="M7 10l3.5 2.5L7 15M12.5 15h4.5"/>',
    "layers": '<polygon points="12 3 2 8.5 12 14 22 8.5 12 3"/><path d="M2 13.5L12 19l10-5.5"/>',
    "compass": '<circle cx="12" cy="12" r="9.5"/><polygon points="15.5 8.5 13.4 13.4 8.5 15.5 10.6 10.6 15.5 8.5"/>',
    "none": "",
}

_ELEMENT_CSS = """
html, body {
  margin: 0; padding: 0;
  background: transparent !important;
  font-family: "Quicksand", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}
#elpad {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 28px;
  box-sizing: border-box;
}
#elbox {
  box-sizing: border-box;
  display: flex;
  justify-content: center;
  align-items: center;
}
.el-text {
  font-weight: 700;
  line-height: 1.25;
  text-align: center;
  word-break: break-word;
}
.el-text.is-transparent {
  background: transparent;
  padding: calc(2px * var(--s, 1)) calc(6px * var(--s, 1));
}
.el-text.is-pill {
  background: rgba(15, 23, 42, .86);
  border: 1px solid rgba(255, 255, 255, .16);
  border-radius: 999px;
  padding: calc(6px * var(--s, 1)) calc(16px * var(--s, 1));
  box-shadow: 0 calc(4px * var(--s, 1)) calc(16px * var(--s, 1)) rgba(0, 0, 0, .35);
}
.el-text.is-white-pill {
  display: inline-block;
  background: #ffffff;
  color: #161e4e !important;
  border-radius: 999px;
  padding: calc(7px * var(--s, 1)) calc(20px * var(--s, 1));
  box-shadow: 0 calc(8px * var(--s, 1)) calc(22px * var(--s, 1)) rgba(0, 0, 0, .32);
}
.el-text.is-card {
  background: rgba(249, 115, 22, .92);
  border-radius: calc(8px * var(--s, 1));
  padding: calc(6px * var(--s, 1)) calc(14px * var(--s, 1));
  box-shadow: 0 calc(4px * var(--s, 1)) calc(16px * var(--s, 1)) rgba(0, 0, 0, .35);
}
.el-text.is-bar {
  display: block;
  width: 100%;
  height: calc(5px * var(--s, 1));
  min-height: 2px;
  border-radius: 999px;
  background: linear-gradient(90deg, #f97316, #ef4444);
  padding: 0;
}
.el-card {
  --card-accent: #f97316;
  box-sizing: border-box;
  width: 100%;
  background: rgba(16, 23, 58, .94);
  border: calc(1.8px * var(--s, 1)) solid color-mix(in srgb, var(--card-accent) 62%, transparent);
  border-radius: calc(18px * var(--s, 1));
  color: #f8fafc;
  text-align: center;
  box-shadow: 0 calc(18px * var(--s, 1)) calc(42px * var(--s, 1)) rgba(0, 0, 0, .44), 0 0 calc(28px * var(--s, 1)) color-mix(in srgb, var(--card-accent) 22%, transparent);
}
.el-card.is-style-tile {
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: calc(12px * var(--s, 1));
  padding: calc(24px * var(--s, 1)) calc(18px * var(--s, 1));
}
.el-card.is-style-emblem {
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: calc(20px * var(--s, 1));
  padding: calc(30px * var(--s, 1)) calc(22px * var(--s, 1));
  border-radius: calc(24px * var(--s, 1));
}
.el-card-icon { color: var(--card-accent); display: flex; align-items: center; justify-content: center; }
.el-card-icon svg { width: calc(56px * var(--s, 1)); height: calc(56px * var(--s, 1)); }
.el-card-emblem {
  width: calc(124px * var(--s, 1));
  height: calc(124px * var(--s, 1));
  border-radius: 999px;
  background: color-mix(in srgb, var(--card-accent) 16%, transparent);
  border: calc(2px * var(--s, 1)) solid color-mix(in srgb, var(--card-accent) 58%, transparent);
  color: var(--card-accent);
  box-shadow: 0 0 calc(28px * var(--s, 1)) color-mix(in srgb, var(--card-accent) 28%, transparent);
  display: flex; align-items: center; justify-content: center;
}
.el-card-emblem svg { width: calc(64px * var(--s, 1)); height: calc(64px * var(--s, 1)); }
.el-card-title {
  margin: 0;
  font-size: calc(21px * var(--s, 1));
  font-weight: 800;
  line-height: 1.2;
  letter-spacing: -.02em;
  color: #f8fafc;
}
.el-card-pill {
  display: inline-block;
  padding: calc(5px * var(--s, 1)) calc(12px * var(--s, 1));
  border-radius: 999px;
  background: color-mix(in srgb, var(--card-accent) 18%, transparent);
  border: 1px solid color-mix(in srgb, var(--card-accent) 55%, transparent);
  color: color-mix(in srgb, var(--card-accent) 82%, #ffffff);
  font-size: calc(13px * var(--s, 1));
  font-weight: 700;
  line-height: 1.2;
  white-space: nowrap;
}
.el-card.is-style-row {
  display: flex; align-items: center; justify-content: space-between;
  gap: calc(14px * var(--s, 1));
  padding: calc(14px * var(--s, 1)) calc(20px * var(--s, 1));
  border-radius: calc(14px * var(--s, 1));
  text-align: left;
}
.el-card-row-icon { color: var(--card-accent); flex: 0 0 auto; display: flex; align-items: center; }
.el-card-row-icon svg { width: calc(24px * var(--s, 1)); height: calc(24px * var(--s, 1)); }
.el-card.is-style-row .el-card-title { flex: 1; font-size: calc(17px * var(--s, 1)); }
"""


def build_element_doc(layer: dict[str, Any], *, width: int, default_w: float = 24.0) -> tuple[str, int]:
    """Return (html_doc, target_element_width_px) matching Cutroom preview CSS 1:1."""
    kind = str(layer.get("kind") or "text").strip().lower()
    w_pct = float(layer.get("width_pct") if layer.get("width_pct") is not None else (layer.get("w") if layer.get("w") is not None else default_w))
    ew = max(32, int(round(width * max(3.0, min(100.0, w_pct)) / 100.0)))
    scale = max(0.2, width / 1280.0)
    rot = float(layer.get("rotation") or 0.0)
    rot_style = f"transform:rotate({rot:.2f}deg);" if abs(rot) > 0.01 else ""
    op = max(0.05, min(1.0, float(layer.get("opacity") if layer.get("opacity") is not None else 1.0)))

    if kind == "card":
        accent = html.escape(str(layer.get("accent_color") or "#f97316").strip())
        icon_key = str(layer.get("icon") or "spark").strip()
        svg_inner = CUTROOM_ICONS.get(icon_key, "")
        style_kind = str(layer.get("card_style") or "tile").strip()
        title = html.escape(str(layer.get("title") or layer.get("text") or layer.get("name") or "Card").strip())
        subtitle = html.escape(str(layer.get("subtitle") or "").strip())
        svg_html = (
            f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{svg_inner}</svg>'
            if svg_inner else ""
        )
        if style_kind == "row":
            body = (
                f'<div class="el-card is-style-row" style="--card-accent:{accent};">'
                f'{f"<span class=\"el-card-row-icon\">{svg_html}</span>" if svg_html else ""}'
                f'<span class="el-card-title">{title}</span>'
                f'{f"<span class=\"el-card-pill\">{subtitle}</span>" if subtitle else ""}'
                f"</div>"
            )
        elif style_kind == "emblem":
            body = (
                f'<div class="el-card is-style-emblem" style="--card-accent:{accent};">'
                f'{f"<div class=\"el-card-emblem\">{svg_html}</div>" if svg_html else ""}'
                f'<h3 class="el-card-title">{title}</h3>'
                f'{f"<span class=\"el-card-pill\">{subtitle}</span>" if subtitle else ""}'
                f"</div>"
            )
        else:
            body = (
                f'<div class="el-card is-style-tile" style="--card-accent:{accent};">'
                f'{f"<div class=\"el-card-icon\">{svg_html}</div>" if svg_html else ""}'
                f'<h3 class="el-card-title">{title}</h3>'
                f'{f"<span class=\"el-card-pill\">{subtitle}</span>" if subtitle else ""}'
                f"</div>"
            )
    else:
        bg_style = str(layer.get("bg_style") or "pill").strip()
        fs = int(layer.get("font_size") or 28)
        fw = int(layer.get("font_weight") or 700)
        fg = "#161e4e" if bg_style == "white-pill" else str(layer.get("color") or "#ffffff")
        cls = {
            "transparent": "is-transparent",
            "white-pill": "is-white-pill",
            "bar": "is-bar",
            "card": "is-card",
        }.get(bg_style, "is-pill")
        txt = "" if bg_style == "bar" else html.escape(str(layer.get("text") or layer.get("name") or ""))
        width_rule = "width:100%;" if bg_style == "bar" else ""
        body = (
            f'<div class="el-text {cls}" style="{width_rule}font-size:calc({fs}px * var(--s,1));'
            f'font-weight:{fw};color:{html.escape(fg)};">{txt}</div>'
        )

    font_fam = html.escape(str(layer.get("font_family") or "").strip())
    font_rule = f"font-family:{font_fam},'Quicksand',sans-serif;" if font_fam else ""
    doc = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<style>{_ELEMENT_CSS}</style></head>"
        f"<body style='{font_rule}'><div id='elpad' style='--s:{scale:.4f};opacity:{op:.3f};'>"
        f"<div id='elbox' style='width:{ew}px;{rot_style}'>{body}</div>"
        "</div></body></html>"
    )
    return doc, ew
