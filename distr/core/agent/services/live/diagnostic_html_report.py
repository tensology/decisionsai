"""Self-contained HTML report renderer for Basejump Live diagnostic timelines."""

from __future__ import annotations

from collections.abc import Mapping
import html
from typing import Any

def _render_html_report(record: Mapping[str, Any]) -> str:
    run = record.get("run") or {}
    goal = record.get("goal") or {}
    summary = record.get("summary") or {}
    frames = record.get("embedded_frames") or {}
    timeline = record.get("timeline") or []

    def _esc(val: Any) -> str:
        return html.escape(str(val if val is not None else ""))

    def _img_tag(fmeta: Any, label: str) -> str:
        if not isinstance(fmeta, Mapping):
            return f'<div class="frame-empty">No {_esc(label)} frame</div>'
        fid = str(fmeta.get("frame_id") or "")
        emb = frames.get(fid)
        if isinstance(emb, Mapping) and emb.get("data_base64"):
            uri = f"data:{emb.get('mime_type', 'image/jpeg')};base64,{emb['data_base64']}"
            return (
                f'<figure><img src="{uri}" alt="{_esc(fid)}"/>'
                f'<figcaption>{_esc(label)} ({_esc(fid)}, {_esc(fmeta.get("width"))}x{_esc(fmeta.get("height"))})</figcaption></figure>'
            )
        return f'<div class="frame-empty">{_esc(label)}: {_esc(fmeta.get("path") or fid)}</div>'

    rows_html: list[str] = []
    for st in timeline:
        idx = st.get("step_index")
        al = st.get("action_log") or {}
        dr = st.get("decision_record") or {}
        janks = st.get("jank_labels") or []
        out = al.get("outcome") or {}
        tgt = al.get("chosen_target") or {}
        ga = dr.get("goal_alignment") or {}
        timing = al.get("timing") or {}

        jank_html = ""
        for jl in janks:
            sev = str(jl.get("severity") or "wrong")
            said_did = jl.get("agent_said_and_did") if isinstance(jl.get("agent_said_and_did"), Mapping) else {}
            fref = jl.get("on_screen_frame_ref") if isinstance(jl.get("on_screen_frame_ref"), Mapping) else {}
            frame_pair = "/".join(
                str(x)
                for x in (fref.get("pre_frame_id"), fref.get("post_frame_id"))
                if x
            )
            jank_html += (
                f'<div class="jank jank-{_esc(sev)}">'
                f'<strong>JANK [{_esc(sev.upper())}]</strong> '
                f'Asked: <em>{_esc(jl.get("operator_request"))}</em> | '
                f'Did: <code>{_esc(said_did.get("agent_did"))}</code>'
                + (f' (frames: <code>{_esc(frame_pair)}</code>)' if frame_pair else "")
                + f' | Expected instead: <strong>{_esc(jl.get("expected_instead"))}</strong>'
                f"</div>"
            )

        drift_badge = (
            '<span class="badge ok">Goal matched</span>'
            if ga.get("matched", True)
            else f'<span class="badge err">Goal drift: {_esc(", ".join(ga.get("drift_reasons") or []))}</span>'
        )
        cands = list(dr.get("candidates") or ())
        cands_line = ""
        if len(cands) > 1:
            cand_summaries = [
                f"{c.get('label', '')!r}@({c.get('x', '?')},{c.get('y', '?')}) [{c.get('tree_path', '')}]"
                for c in cands[:5]
                if isinstance(c, Mapping)
            ]
            if cand_summaries:
                cands_line = f'<div><strong>Competing candidates:</strong> {_esc("; ".join(cand_summaries))}</div>'
        out_parts: list[str] = []
        if out.get("verification"):
            out_parts.append(f'verification={out.get("verification")}')
        if "acted" in out:
            out_parts.append(f'acted={out.get("acted")}')
        if out.get("error"):
            out_parts.append(f'error={out.get("error")}')
        if not out_parts:
            out_parts.append(f'ok={out.get("ok")}')
        intr_meta = out.get("interrupted") if isinstance(out.get("interrupted"), Mapping) else None
        intr_html = ""
        if out.get("status") == "interrupted" or intr_meta is not None:
            trig = str((intr_meta or {}).get("trigger") or "user_interrupt")
            what = str((intr_meta or {}).get("what_was_interrupted") or al.get("request_or_subgoal") or al.get("tool_name") or "action")
            ph = str((intr_meta or {}).get("phase") or "in_flight")
            prog = str((intr_meta or {}).get("progress") or "")
            intr_html = (
                f'<div class="jank jank-blocked">'
                f'<strong>HARD STOP / USER INTERRUPT [{_esc(trig)}]</strong> '
                f'Aborted: <code>{_esc(what)}</code> | '
                f'Phase: <code>{_esc(ph)}</code>'
                + (f' (<code>{_esc(prog)}</code>)' if prog else "")
                + f' | acted=<code>{_esc(out.get("acted", False))}</code> | user_intervened=<code>True</code>'
                f"</div>"
            )
        warm_badge = (
            f'<span class="badge">{_esc(timing.get("warm_state"))}</span>'
            if timing.get("warm_state")
            else ""
        )
        pt_map = timing.get("phase_timings_ms") if isinstance(timing.get("phase_timings_ms"), Mapping) else {}
        phase_line = ""
        if pt_map:
            pt_parts = [f"{k}={v}ms" for k, v in pt_map.items() if k != "total_ms"]
            if pt_parts:
                phase_line = f'<div><strong>Phase timings:</strong> <code>{_esc(" | ".join(pt_parts))}</code></div>'
        disp_total_ms = round(
            max(float(timing.get("total_ms") or 0.0), float(pt_map.get("total_ms") or 0.0)),
            1,
        )
        rows_html.append(
            f'<section class="step">'
            f'<header><h3>Step #{_esc(idx)} - {_esc(al.get("actual_action"))} ({_esc(al.get("tool_name"))})</h3>'
            f'<span class="badge">{_esc(al.get("targeting_source"))}</span>'
            f"{warm_badge}"
            f'<span class="badge">{_esc(dr.get("target_match_status"))} / {_esc(dr.get("agent_behavior"))}</span>'
            f'<span class="badge{" err" if out.get("status") == "interrupted" else ""}">{_esc(out.get("status"))} ({_esc(disp_total_ms)} ms, wait {_esc(timing.get("wait_ms"))} ms)</span>'
            f"{drift_badge}</header>"
            f"{intr_html}"
            f"{jank_html}"
            f'<div class="meta">'
            f'<div><strong>Request:</strong> {_esc(al.get("request_or_subgoal"))}</div>'
            f'<div><strong>Target:</strong> {_esc(tgt.get("element_name"))} | role={_esc(tgt.get("role"))} | path={_esc(tgt.get("selector_or_tree_path"))}</div>'
            f'<div><strong>Agent said:</strong> {_esc(al.get("agent_said"))}</div>'
            f'<div><strong>Decision:</strong> candidates={_esc(dr.get("candidate_count"))}, guessed={_esc(dr.get("guessed_on_ambiguity"))}, '
            f'vision_desc={_esc(dr.get("vision_grounding_description"))}, checked={_esc(dr.get("success_condition_checked"))}</div>'
            f"{cands_line}"
            f"{phase_line}"
            f'<div><strong>Outcome detail:</strong> {_esc(" | ".join(out_parts))}</div>'
            f"</div>"
            f'<div class="frames">{_img_tag(al.get("pre_action_frame"), "Pre-action")}{_img_tag(al.get("post_action_frame"), "Post-action")}</div>'
            f"</section>"
        )

    return (
        "<!doctype html><html><head><meta charset='utf-8'/>"
        f"<title>Basejump Run {_esc(run.get('run_id'))}</title>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#0f172a;color:#e2e8f0;margin:20px;line-height:1.45;}"
        "h1,h2,h3{margin:0 0 8px 0;} .card,.step{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:14px;margin-bottom:14px;}"
        ".step header{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:8px;}"
        ".badge{background:#334155;padding:2px 8px;border-radius:999px;font-size:12px;}"
        ".badge.ok{background:#14532d;color:#bbf7d0;} .badge.err{background:#7f1d1d;color:#fecaca;}"
        ".jank{padding:8px 10px;border-radius:8px;margin:6px 0;font-size:13px;}"
        ".jank-blocked{background:#7f1d1d;color:#fee2e2;} .jank-wrong{background:#7c2d12;color:#ffedd5;} .jank-sloppy{background:#713f12;color:#fef9c3;}"
        ".meta{font-size:13px;display:grid;gap:4px;margin-bottom:10px;}"
        ".frames{display:grid;grid-template-columns:1fr 1fr;gap:12px;} figure{margin:0;} img{max-width:100%;border-radius:6px;border:1px solid #475569;}"
        "figcaption,.frame-empty{font-size:12px;color:#94a3b8;margin-top:4px;}"
        "</style></head><body>"
        f"<h1>Basejump Diagnostic Timeline - {_esc(run.get('run_id'))}</h1>"
        f"<div class='card'><strong>Status:</strong> {_esc(run.get('status'))} | "
        f"<strong>Model:</strong> {_esc(run.get('provider'))}:{_esc(run.get('model'))} | "
        f"<strong>Steps:</strong> {_esc(summary.get('total_steps'))} | "
        f"<strong>Jank labels:</strong> {_esc(summary.get('total_jank_labels'))} ({_esc(summary.get('jank_counts'))})<br/>"
        f"<strong>Fixed Goal:</strong> verb=<code>{_esc(goal.get('verb'))}</code>, target=<code>{_esc(goal.get('target'))}</code>, "
        f"success=<code>{_esc(goal.get('success_condition'))}</code>, prohibited=<code>{_esc(goal.get('prohibited_actions'))}</code></div>"
        + "".join(rows_html)
        + "</body></html>"
    )


