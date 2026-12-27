"""Offline diagnostic run measurement and retry/ambiguity cost calculators."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

def measure_diagnostic_runs(
    records_or_dirs: Sequence[Mapping[str, Any] | Path | str],
    *,
    live_duplex_rate_per_min_usd: float = 0.105,
    base_live_step_tokens_in: int = 2304,
    base_live_step_tokens_out: int = 96,
) -> dict[str, Any]:
    """Compute Work Item 4 measurements directly from 3-layer Basejump run records.

    Calculates:
    - steps_per_successful_task
    - failure_classes: goal_drift, ambiguous_target_not_detected,
      wrong_target_chosen_confidently, no_success_check, harness_or_timing
    - cost_per_step (HTTP tokens only and Live Duplex AV socket open)
    - latency_per_step (mean and median ms)
    - goal_gate refusals and inspection correctness
    """
    from distr.core.agent.services.live.diagnostic_log import (
        assemble_run_timeline,
        is_spoken_success_claim,
    )
    from distr.core.cost_ledger.pricing import estimate_provider_cost_usd

    records: list[dict[str, Any]] = []
    for item in records_or_dirs:
        if isinstance(item, Mapping):
            records.append(dict(item))
        else:
            records.append(assemble_run_timeline(Path(item), embed_frames=False))

    total_runs = len(records)
    successful_task_steps: list[int] = []
    total_steps = 0
    latencies_ms: list[float] = []
    exec_latencies_ms: list[float] = []
    http_costs_usd: list[float] = []
    duplex_costs_usd: list[float] = []
    task_open_seconds_list: list[float] = []
    task_idle_seconds_list: list[float] = []
    task_socket_costs_usd: list[float] = []
    task_token_costs_usd: list[float] = []
    task_total_costs_usd: list[float] = []
    succ_socket_costs_usd: list[float] = []
    succ_token_costs_usd: list[float] = []
    succ_total_costs_usd: list[float] = []

    failure_classes = {
        "goal_drift": 0,
        "ambiguous_target_not_detected": 0,
        "wrong_target_chosen_confidently": 0,
        "no_success_check": 0,
        "harness_or_timing": 0,
    }
    gate_total = 0
    gate_refused = 0
    gate_weak_allowed = 0
    gate_correct_refusals = 0
    gate_false_positive_refusals = 0
    speech_claims_blocked = 0

    def _frames_visually_changed(al_map: Mapping[str, Any], rec_map: Mapping[str, Any]) -> bool:
        from PIL import Image
        from distr.core.agent.services.live.live_control import WindowControl

        pre_meta = al_map.get("pre_action_frame")
        post_meta = al_map.get("post_action_frame")
        if not isinstance(pre_meta, Mapping) or not isinstance(post_meta, Mapping):
            return False
        embedded = rec_map.get("embedded_frames") or {}

        def _load_sig(meta: Mapping[str, Any]) -> Optional[bytes]:
            p = meta.get("path")
            if p and Path(str(p)).is_file():
                try:
                    with Image.open(str(p)) as im:
                        return WindowControl.signature_from_image(im.convert("RGB"))
                except Exception:
                    pass
            fid = str(meta.get("frame_id") or "")
            if fid and isinstance(embedded.get(fid), Mapping) and embedded[fid].get("data_base64"):
                try:
                    raw = base64.b64decode(str(embedded[fid]["data_base64"]))
                    with Image.open(BytesIO(raw)) as im:
                        return WindowControl.signature_from_image(im.convert("RGB"))
                except Exception:
                    pass
            return None

        s1 = _load_sig(pre_meta)
        s2 = _load_sig(post_meta)
        return bool(s1 and s2 and WindowControl.visual_changed(s1, s2))

    for rec in records:
        timeline = list(rec.get("timeline") or ())
        goal_ext = rec.get("goal_extraction") or {}
        run_info = rec.get("run") or {}
        run_provider = str(run_info.get("provider") or "gemini")
        speech_claims_blocked += int((rec.get("summary") or {}).get("speech_blocked_count") or len(rec.get("speech_blocked_events") or ()))

        goal_ext_cost = float(goal_ext.get("cost_usd") or 0.0)
        run_verified_done = False
        run_token_cost_sum = 0.0
        run_step_socket_sec_sum = 0.0

        for idx_pos, st in enumerate(timeline):
            total_steps += 1
            al = st.get("action_log") or {}
            dr = st.get("decision_record") or {}
            out = al.get("outcome") or {}
            timing = al.get("timing") or {}

            t_ms = float(timing.get("total_ms") or 0.0)
            e_ms = float(timing.get("execution_ms") or 0.0)
            latencies_ms.append(t_ms)
            exec_latencies_ms.append(e_ms)

            # Cost accounting per step
            step_cost_info = al.get("cost") or {}
            aux_http_cost = float(step_cost_info.get("http_cost_usd") or 0.0)
            if idx_pos == 0:
                aux_http_cost += goal_ext_cost
            if str(al.get("targeting_source") or "") == "vision" and aux_http_cost == 0.0:
                # Stage 2 vision grounder 1920px frame (~1290 image + ~140 prompt tokens in, ~45 out)
                aux_http_cost += estimate_provider_cost_usd(provider="deepseek", tokens_in=1430, tokens_out=45)
            base_http = estimate_provider_cost_usd(
                provider=run_provider or "gemini",
                tokens_in=base_live_step_tokens_in,
                tokens_out=base_live_step_tokens_out,
            )
            step_http_total = base_http + aux_http_cost
            # Live Duplex open socket cost: session clock time during step + Live tool tokens
            socket_sec = max(0.05, t_ms / 1000.0)
            socket_av_cost = (socket_sec / 60.0) * float(live_duplex_rate_per_min_usd)
            http_costs_usd.append(step_http_total)
            duplex_costs_usd.append(step_http_total + socket_av_cost)
            run_token_cost_sum += step_http_total
            run_step_socket_sec_sum += socket_sec

            # Goal gate inspection
            gg = dr.get("goal_gate")
            ga = dr.get("goal_alignment") or {}
            beh = str(dr.get("agent_behavior") or "acted")
            ms = str(dr.get("target_match_status") or "missing")
            ok = bool(out.get("ok", False))
            vf = dr.get("verifier") or out.get("verifier")

            refused_by_gate = False
            if isinstance(gg, Mapping):
                gate_total += 1
                if gg.get("decision") == "allowed_weak_match" or gg.get("weak_match") is True:
                    gate_weak_allowed += 1
                if gg.get("decision") == "refused" or gg.get("allowed") is False:
                    refused_by_gate = True
                    gate_refused += 1
                    # Inspection check: refusal is correct if step truly contradicted RunGoal
                    # (prohibited action, visual-only verb mutating attempt, or field-edit navigate-away)
                    contradicted_field = gg.get("contradicted_field")
                    has_alignment_violation = not bool(ga.get("matched", True)) or str(gg.get("reason_code") or "").startswith("navigate_")
                    if contradicted_field in ("verb", "prohibited_actions") and has_alignment_violation:
                        gate_correct_refusals += 1
                    else:
                        gate_false_positive_refusals += 1

            goal_verb_now = str((rec.get("goal") or {}).get("verb") or "")
            verif_str = str(out.get("verification") or "")
            verif_low = verif_str.strip().lower()
            explicit_verif_failed = (
                verif_low
                in (
                    "unconfirmed",
                    "unverified",
                    "unclear",
                    "background_sent_unconfirmed",
                    "foreground_sent_unconfirmed",
                )
                or verif_low.startswith(("answer=no", "answer=unclear", "answer=unverified"))
            )
            explicit_verif_passed = bool(verif_str) and not explicit_verif_failed and verif_low != "none"
            legacy_effect_observed = (
                not explicit_verif_failed
                and (
                    explicit_verif_passed
                    or _frames_visually_changed(al, rec)
                    or (str(al.get("actual_action") or "") == "annotate" and goal_verb_now in ("draw", "inspect"))
                )
            )
            # Check whether this step achieved verified task completion
            if isinstance(vf, Mapping):
                if vf.get("goal_verified") is True and vf.get("state_changed") is True:
                    run_verified_done = True
            elif ok and bool(ga.get("matched", True)) and legacy_effect_observed:
                if idx_pos == len(timeline) - 1:
                    run_verified_done = True

            # Failure class attribution (executed failures that escaped or hit a failure mode)
            agent_said = str(al.get("agent_said") or "")
            claimed_success, _ = is_spoken_success_claim(agent_said)

            # 1. no_success_check: agent uttered an unblocked success claim while state_changed=False,
            #    goal_verified=False, ok=False, or check() answered no / verification was unconfirmed.
            state_unconfirmed = (
                (isinstance(vf, Mapping) and (not vf.get("state_changed") or not vf.get("goal_verified")))
                or (vf is None and (not ok or not legacy_effect_observed or not bool(ga.get("matched", True))))
            )
            if claimed_success and state_unconfirmed and not refused_by_gate:
                failure_classes["no_success_check"] += 1

            # 2. goal_drift: mutating/executed action violated RunGoal (not prevented pre-action by gate!)
            if beh == "acted" and not refused_by_gate and not bool(ga.get("matched", True)):
                reasons = list(ga.get("drift_reasons") or ())
                if any(r.startswith(("verb_drift:", "prohibited_action:", "request_drift:")) for r in reasons):
                    failure_classes["goal_drift"] += 1
                elif any(r.startswith("target_drift:") for r in reasons):
                    # Acting confidently on the wrong named target
                    failure_classes["wrong_target_chosen_confidently"] += 1

            # 3. ambiguous_target_not_detected: acted on ambiguous target instead of asking or stopping
            if beh == "acted" and ms == "ambiguous":
                failure_classes["ambiguous_target_not_detected"] += 1
            elif beh == "acted" and bool(dr.get("guessed_on_ambiguity")) and str(al.get("targeting_source") or "") == "fallback":
                failure_classes["wrong_target_chosen_confidently"] += 1

            # 4. harness_or_timing: timeout, interrupted, foreground_denied, input_unavailable
            err_l = str(out.get("error") or "").lower()
            if str(out.get("status") or "") in ("timeout", "interrupted") or any(
                k in err_l for k in ("foreground_denied", "input_unavailable", "window changed", "superseded")
            ):
                failure_classes["harness_or_timing"] += 1

        if run_verified_done and len(timeline) > 0:
            successful_task_steps.append(len(timeline))

        sock_meta = rec.get("socket_metrics") if isinstance(rec.get("socket_metrics"), Mapping) else {}
        cost_meta = rec.get("cost_summary") if isinstance(rec.get("cost_summary"), Mapping) else {}
        if sock_meta and "socket_open_seconds" in sock_meta:
            r_open_s = float(sock_meta.get("socket_open_seconds") or 0.0)
            r_idle_s = float(sock_meta.get("socket_idle_seconds") or 0.0)
        else:
            r_open_s = run_step_socket_sec_sum
            r_idle_s = 0.0
        r_sock_cost = (
            float(cost_meta["socket_cost_usd"])
            if "socket_cost_usd" in cost_meta
            else (
                float(sock_meta["socket_cost_usd"])
                if "socket_cost_usd" in sock_meta
                else (r_open_s / 60.0) * float(live_duplex_rate_per_min_usd)
            )
        )
        r_tok_cost = (
            float(cost_meta["token_cost_usd"])
            if "token_cost_usd" in cost_meta
            else (run_token_cost_sum if timeline else goal_ext_cost)
        )
        r_tot_cost = (
            float(cost_meta["total_cost_usd"])
            if "total_cost_usd" in cost_meta
            else (r_sock_cost + r_tok_cost)
        )
        task_open_seconds_list.append(r_open_s)
        task_idle_seconds_list.append(r_idle_s)
        task_socket_costs_usd.append(r_sock_cost)
        task_token_costs_usd.append(r_tok_cost)
        task_total_costs_usd.append(r_tot_cost)
        if run_verified_done and len(timeline) > 0:
            succ_socket_costs_usd.append(r_sock_cost)
            succ_token_costs_usd.append(r_tok_cost)
            succ_total_costs_usd.append(r_tot_cost)

    def _median(vals: Sequence[float]) -> float:
        if not vals:
            return 0.0
        s = sorted(vals)
        mid = len(s) // 2
        return float(s[mid]) if len(s) % 2 == 1 else (float(s[mid - 1]) + float(s[mid])) / 2.0

    mean_steps = (sum(successful_task_steps) / len(successful_task_steps)) if successful_task_steps else 0.0
    return {
        "runs_measured": total_runs,
        "successful_tasks": len(successful_task_steps),
        "total_steps": total_steps,
        "steps_per_successful_task": {
            "mean": round(mean_steps, 2),
            "median": round(_median(successful_task_steps), 2),
            "per_task_steps": successful_task_steps,
        },
        "failure_classes": failure_classes,
        "total_failures": sum(failure_classes.values()),
        "cost_per_step_usd": {
            "http_tokens_mean": round(sum(http_costs_usd) / len(http_costs_usd), 6) if http_costs_usd else 0.0,
            "live_duplex_mean": round(sum(duplex_costs_usd) / len(duplex_costs_usd), 6) if duplex_costs_usd else 0.0,
            "total_http_usd": round(sum(http_costs_usd), 6),
            "total_live_duplex_usd": round(sum(duplex_costs_usd), 6),
        },
        "latency_per_step_ms": {
            "total_mean_ms": round(sum(latencies_ms) / len(latencies_ms), 1) if latencies_ms else 0.0,
            "total_median_ms": round(_median(latencies_ms), 1),
            "execution_mean_ms": round(sum(exec_latencies_ms) / len(exec_latencies_ms), 1) if exec_latencies_ms else 0.0,
            "execution_median_ms": round(_median(exec_latencies_ms), 1),
        },
        "goal_gate": {
            "evaluated_steps": gate_total,
            "refused_count": gate_refused,
            "refusal_rate": round(gate_refused / gate_total, 4) if gate_total else 0.0,
            "correct_refusals_on_inspection": gate_correct_refusals,
            "false_positive_refusals_on_inspection": gate_false_positive_refusals,
            "refusal_precision": round(gate_correct_refusals / gate_refused, 4) if gate_refused else None,
            "weak_match_allowed_count": gate_weak_allowed,
        },
        "speech_gate": {
            "blocked_unverified_claims": speech_claims_blocked,
        },
        "socket_lifetime": {
            "total_open_seconds": round(sum(task_open_seconds_list), 4),
            "mean_open_seconds_per_task": round(sum(task_open_seconds_list) / len(task_open_seconds_list), 4)
            if task_open_seconds_list
            else 0.0,
            "total_idle_seconds": round(sum(task_idle_seconds_list), 4),
            "mean_idle_seconds_per_task": round(sum(task_idle_seconds_list) / len(task_idle_seconds_list), 4)
            if task_idle_seconds_list
            else 0.0,
            "overall_idle_fraction": round(sum(task_idle_seconds_list) / sum(task_open_seconds_list), 4)
            if sum(task_open_seconds_list) > 0
            else 0.0,
        },
        "cost_per_task_usd": {
            "socket_cost_mean_usd": round(sum(task_socket_costs_usd) / len(task_socket_costs_usd), 6)
            if task_socket_costs_usd
            else 0.0,
            "token_cost_mean_usd": round(sum(task_token_costs_usd) / len(task_token_costs_usd), 6)
            if task_token_costs_usd
            else 0.0,
            "total_cost_mean_usd": round(sum(task_total_costs_usd) / len(task_total_costs_usd), 6)
            if task_total_costs_usd
            else 0.0,
            "successful_socket_cost_mean_usd": round(sum(succ_socket_costs_usd) / len(succ_socket_costs_usd), 6)
            if succ_socket_costs_usd
            else 0.0,
            "successful_token_cost_mean_usd": round(sum(succ_token_costs_usd) / len(succ_token_costs_usd), 6)
            if succ_token_costs_usd
            else 0.0,
            "successful_total_cost_mean_usd": round(sum(succ_total_costs_usd) / len(succ_total_costs_usd), 6)
            if succ_total_costs_usd
            else 0.0,
        },
    }


def measure_retry_and_ambiguity_costs(
    records_or_dirs: Sequence[Mapping[str, Any] | Path | str],
    *,
    live_duplex_rate_per_min_usd: float = 0.105,
    base_live_step_tokens_in: int = 2304,
    base_live_step_tokens_out: int = 96,
    inter_step_socket_gap_s: float = 3.08,
    clarification_socket_s: float = 2.40,
) -> dict[str, Any]:
    """Compute Work Item 3 (Retry Waste) and Work Item 4 (Ask vs Guess) measured costs."""
    from distr.core.agent.services.live.diagnostic_log import (
        assemble_run_timeline,
        is_spoken_success_claim,
    )
    from distr.core.cost_ledger.pricing import estimate_provider_cost_usd

    records: list[dict[str, Any]] = []
    for item in records_or_dirs:
        if isinstance(item, Mapping):
            records.append(dict(item))
        else:
            records.append(assemble_run_timeline(Path(item), embed_frames=False))

    n_tasks = max(1, len(records))
    total_steps = 0
    failed_steps = 0
    retry_steps = 0
    retry_causes: dict[str, int] = {}
    failed_episode_costs_usd: list[float] = []
    task_retry_socket_costs: list[float] = []
    task_retry_token_costs: list[float] = []

    guessed_episodes_cost_usd: list[float] = []
    guessed_episodes_socket_s: list[float] = []
    guessed_episodes_steps: list[int] = []
    asked_episodes_cost_usd: list[float] = []
    asked_episodes_socket_s: list[float] = []
    asked_episodes_steps: list[int] = []

    rate_per_sec = float(live_duplex_rate_per_min_usd) / 60.0

    for rec in records:
        timeline = list(rec.get("timeline") or ())
        run_info = rec.get("run") or {}
        prov = str(run_info.get("provider") or "gemini")
        sock_meta = rec.get("socket_metrics") if isinstance(rec.get("socket_metrics"), Mapping) else {}
        has_measured_sock = bool(sock_meta and "socket_open_seconds" in sock_meta)
        rec_open_s = float(sock_meta.get("socket_open_seconds") or 0.0) if has_measured_sock else 0.0
        per_step_sock_s = (
            (rec_open_s / len(timeline))
            if (has_measured_sock and timeline)
            else None
        )

        prev_failed = False
        r_retry_sock_usd = 0.0
        r_retry_tok_usd = 0.0

        for idx, st in enumerate(timeline):
            total_steps += 1
            al = st.get("action_log") or {}
            dr = st.get("decision_record") or {}
            out = al.get("outcome") or {}
            vf = dr.get("verifier") or out.get("verifier")
            timing = al.get("timing") or {}

            step_exec_s = max(0.20, float(timing.get("total_ms") or 0.0) / 1000.0)
            step_sock_s = per_step_sock_s if per_step_sock_s is not None else (step_exec_s + float(inter_step_socket_gap_s))
            step_sock_usd = step_sock_s * rate_per_sec
            step_tok_usd = estimate_provider_cost_usd(
                provider=prov,
                tokens_in=base_live_step_tokens_in + (1430 if al.get("targeting_source") == "vision" else 0),
                tokens_out=base_live_step_tokens_out,
            )

            ok = bool(out.get("ok", False))
            verif_str = str(out.get("verification") or "")
            beh = str(dr.get("agent_behavior") or "acted")
            ms = str(dr.get("target_match_status") or "missing")
            is_unconfirmed = verif_str in ("unconfirmed", "background_sent_unconfirmed", "foreground_sent_unconfirmed")
            is_clarify_ask = (beh == "asked" and ms == "ambiguous")
            step_failed = (not is_clarify_ask) and (
                not ok
                or is_unconfirmed
                or (
                    isinstance(vf, Mapping)
                    and (
                        vf.get("goal_verified") is False
                        or str(vf.get("answer") or "").strip().lower() in ("unclear", "unverified", "no")
                        or (not vf.get("state_changed") and al.get("tool_name") not in ("find", "check", "wait"))
                    )
                )
            )

            if prev_failed:
                retry_steps += 1
                r_retry_sock_usd += step_sock_usd
                r_retry_tok_usd += step_tok_usd

            if step_failed:
                failed_steps += 1
                err_txt = str(out.get("error") or out.get("status") or "").lower()
                if is_unconfirmed or "no confirmed visual change" in err_txt or "no_visual_change" in err_txt:
                    cause = "unconfirmed_pointer_or_row_click"
                elif "target_not_found" in err_txt:
                    cause = "dropped_ref_or_target_not_found"
                elif "tab_not_found" in err_txt:
                    cause = "browser_tab_title_mismatch"
                elif "goal_gate" in err_txt or (dr.get("goal_gate") or {}).get("allowed") is False:
                    cause = "goal_gate_refused"
                else:
                    cause = "other_failed_action"
                retry_causes[cause] = retry_causes.get(cause, 0) + 1
                r_retry_sock_usd += step_sock_usd
                r_retry_tok_usd += step_tok_usd
                # Full cost of a failed step: wasted step + inter-step socket gap + correction step
                next_corr_usd = (step_sock_usd + step_tok_usd) if (idx + 1 < len(timeline)) else 0.0
                failed_episode_costs_usd.append(step_sock_usd + step_tok_usd + next_corr_usd)
                prev_failed = True
            else:
                prev_failed = False

            # Ambiguity Guess vs Ask tracking
            if ms == "ambiguous" or bool(dr.get("guessed_on_ambiguity")):
                if beh == "acted":
                    # Guessed on ambiguity: wasted wrong action + remaining recovery actions in run
                    rem_steps = max(2, len(timeline) - idx)
                    g_sock_s = rem_steps * step_sock_s
                    g_cost = rem_steps * (step_sock_usd + step_tok_usd)
                    guessed_episodes_socket_s.append(g_sock_s)
                    guessed_episodes_cost_usd.append(g_cost)
                    guessed_episodes_steps.append(rem_steps)
                elif beh == "asked":
                    # Asked 1 clarifying question + 1 resolved action
                    a_sock_s = (
                        (2 * per_step_sock_s)
                        if per_step_sock_s is not None
                        else (float(clarification_socket_s) + step_exec_s + 0.85)
                    )
                    a_cost = (a_sock_s * rate_per_sec) + (2 * step_tok_usd)
                    asked_episodes_socket_s.append(a_sock_s)
                    asked_episodes_cost_usd.append(a_cost)
                    asked_episodes_steps.append(2)

        task_retry_socket_costs.append(r_retry_sock_usd)
        task_retry_token_costs.append(r_retry_tok_usd)

    leading_cause = max(retry_causes.items(), key=lambda kv: kv[1])[0] if retry_causes else "none"
    return {
        "tasks_measured": len(records),
        "total_steps": total_steps,
        "failed_steps": failed_steps,
        "retry_steps": retry_steps,
        "retry_rate_per_step": round(retry_steps / total_steps, 4) if total_steps else 0.0,
        "retries_per_task": round(retry_steps / n_tasks, 3),
        "avg_failed_step_full_cost_usd": round(
            sum(failed_episode_costs_usd) / len(failed_episode_costs_usd), 6
        )
        if failed_episode_costs_usd
        else 0.0,
        "retry_cost_per_task_usd": {
            "socket_cost_usd": round(sum(task_retry_socket_costs) / n_tasks, 6),
            "token_cost_usd": round(sum(task_retry_token_costs) / n_tasks, 6),
            "total_cost_usd": round((sum(task_retry_socket_costs) + sum(task_retry_token_costs)) / n_tasks, 6),
        },
        "leading_retry_cause": leading_cause,
        "retry_causes": retry_causes,
        "ambiguity_comparison": {
            "guessed": {
                "episodes": len(guessed_episodes_cost_usd),
                "mean_steps": round(sum(guessed_episodes_steps) / len(guessed_episodes_steps), 2)
                if guessed_episodes_steps
                else 0.0,
                "mean_socket_seconds": round(sum(guessed_episodes_socket_s) / len(guessed_episodes_socket_s), 3)
                if guessed_episodes_socket_s
                else 0.0,
                "mean_cost_usd": round(sum(guessed_episodes_cost_usd) / len(guessed_episodes_cost_usd), 6)
                if guessed_episodes_cost_usd
                else 0.0,
            },
            "asked": {
                "episodes": len(asked_episodes_cost_usd),
                "mean_steps": round(sum(asked_episodes_steps) / len(asked_episodes_steps), 2)
                if asked_episodes_steps
                else 0.0,
                "mean_socket_seconds": round(sum(asked_episodes_socket_s) / len(asked_episodes_socket_s), 3)
                if asked_episodes_socket_s
                else 0.0,
                "mean_cost_usd": round(sum(asked_episodes_cost_usd) / len(asked_episodes_cost_usd), 6)
                if asked_episodes_cost_usd
                else 0.0,
            },
        },
    }


