"""Repeatable Cutroom comparison for the Decisions AI workflow step runner."""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import cv2
import httpx
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from distr.core.planning import blender_previz, cutroom_continuity, cutroom_director, final_render
from distr.core.planning import cutroom_ops, service
from distr.core.planning.cutroom_patch import splice_video_range
from distr.core.planning.timeline_export import export_storyboard_mp4

FPS = 24
MODELS = ("qwen4:latest", "deepseek-v4.1-flash:cloud")
FLASH_HOSTED = "deepseek/deepseek-v4.1-flash-1214"
HOSTED_ROUTES = {
    "openrouter": ("openrouter_key", "https://openrouter.ai/api/v1/"),
    "kilo": ("kilo_key", "https://ai-gateway.kilo.ai/api/v1/"),
}
TUTORIAL = Path(__file__).resolve().parents[2] / "DecisionsAI_Tutorials" / "media" / "walkthrough"
SCHEMA = {
    "type": "object",
    "properties": {
        "candidate": {"type": "string", "enum": ["A", "B", "C"]},
        "reason": {"type": "string"},
    },
    "required": ["candidate", "reason"],
    "additionalProperties": False,
}


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
                   check=True, timeout=30)


def frames(path):
    cap = cv2.VideoCapture(str(path))
    try:
        pictures = []
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            pictures.append(frame)
        if not pictures:
            raise ValueError(f"Could not decode {path.name}")
        return pictures
    finally:
        cap.release()


def tutorial_candidates(out, scratch):
    voice = TUTORIAL / "audio/ch03_b02.wav"
    video = "walkthrough/capture/032.mp4"
    from distr.core.planning.cutroom_sync import _pcm

    onsets, _ = cutroom_director.soundtrack(_pcm(voice), FPS)
    # Pick a reproducible audible accent in the interior of the excerpt.
    cue = max((onset for onset in onsets if 18 <= onset["frame"] <= 48),
              key=lambda onset: onset["weight"])["frame"]
    rows = []
    for name, offset in (("A", 6), ("B", 0), ("C", -6)):
        cut_frame = cue + offset
        start = perf_counter()
        result = export_storyboard_mp4(
            scratch / "tutorial",
            [
                {"media_path": video, "duration": cut_frame / FPS, "muted": True},
                {"media_path": video, "source_start": 7.0, "duration": (96 - cut_frame) / FPS,
                 "muted": True},
            ],
            project_folder=TUTORIAL.parents[1],
            board_name=f"tutorial-{name}",
            audio_path=voice,
            width=640, height=360, fps=FPS,
        )
        path = out / f"tutorial-{name}.mp4"
        shutil.copyfile(scratch / "tutorial" / "exports" / result["filename"], path)
        evidence = cutroom_director.review(path, master=voice, playhead_s=cut_frame / FPS,
                                           cues=[{"frame": cut_frame, "label": "visual handoff"}])
        pictures = frames(path)
        # The timeline supplies the cut frame. Decode both sides to verify there is a real edit there.
        visual_jump = float(cv2.absdiff(pictures[cut_frame - 1], pictures[cut_frame]).mean())
        rows.append({
            "id": name, "description": {"A": "hold before cutting", "B": "straight cut",
                                        "C": "lead with the new picture"}[name],
            "file": path.name, "cut_frame": cut_frame, "narration_cue_frame": cue,
            "offset_frames": offset, "cut_pixel_change": round(visual_jump, 2),
            "detected_cuts": evidence["cuts"], "frames": len(pictures),
            "preview_seconds": round(perf_counter() - start, 3),
        })
    return rows


def blender_candidates(out, scratch):
    pdir = scratch / "blender"
    pdir.mkdir()
    (pdir / "film-bible.md").write_text(
        "# Film bible\n\n## Style\nA single luminous blue orb in a dark studio.\n"
        "## Continuity\nKeep the orb centered and retain the setup lighting through the reveal.\n"
    )
    shots = [
        {"shot_key": "setup", "start_s": 0, "end_s": 1, "caption": "OracleOrb setup",
         "note": "Static camera, hold OracleOrb centered", "content_type": "intro_3d"},
        {"shot_key": "reveal", "start_s": 1, "end_s": 2, "caption": "OracleOrb reveal",
         "note": "Static camera, hold OracleOrb centered", "content_type": "intro_3d",
         "join_instruction": "continuous"},
    ]
    manifest = blender_previz.inspect_blend_scene(pdir, 1, None)
    rows = []
    for name, lens in (("A", 85), ("B", 55), ("C", 42)):
        start = perf_counter()
        spec, _, _ = blender_previz.plan_previz_spec_with_ai(
            shots, manifest, 2.0, "workbench", False, pdir, use_ai=False,
            spec_overrides=[{"shot_key": "setup", "lens_mm": 42},
                            {"shot_key": "reveal", "lens_mm": lens}],
        )
        spec.update(width=640, height=360)
        for shot in spec["shots"]:
            for point in ("start", "end"):
                target = shot[f"target_{point}"]
                camera = shot[f"cam_{point}"]
                shot[f"cam_{point}"] = [t + 2.8 * (c - t) for c, t in zip(camera, target)]
        segment = pdir / name
        segment.mkdir()
        spec_file = segment / "spec.json"
        write_json(spec_file, spec)
        blender_previz._run_blender(["--mode", "render", "--spec", str(spec_file),
                                     "--out-dir", str(segment)], use_factory=True)
        path = out / f"blender-{name}.mp4"
        shutil.copyfile(segment / "raw.mp4", path)
        pictures = frames(path)
        if len(pictures) != 48:
            raise ValueError(f"Expected 48 Blender frames, got {len(pictures)}")
        before, after = pictures[23:25]
        middle = cv2.absdiff(before, after).mean()
        # A continuous join can start interpolating its incoming lens during the
        # setup. Look across the setup as well as at the single join frame.
        setup_change = cv2.absdiff(pictures[3], before).mean()
        rows.append({
            "id": name, "description": {"A": "large lens punch-in", "B": "moderate lens punch-in",
                                        "C": "matched focal length"}[name],
            "file": path.name, "reveal_lens_mm": lens, "setup_lens_mm": 42,
            "join_frame": 24, "join_pixel_change": round(float(middle), 2),
            "setup_pixel_change": round(float(setup_change), 2),
            "setup_and_join_pixel_change": round(float(middle + setup_change), 2),
            "frames": len(pictures), "preview_seconds": round(perf_counter() - start, 3),
        })
        if name == "C":
            shutil.copyfile(spec_file, out / "blender-matched-spec.json")
            for source in segment.glob("*.blend"):
                shutil.copyfile(source, out / "blender-matched.blend")
    return rows


def model_response(client, model, messages):
    if model == FLASH_HOSTED:
        response = client.post("chat/completions", json={
            "model": model, "messages": messages, "temperature": 0,
            "max_tokens": 240, "reasoning": {"enabled": False},
            "provider": {"allow_fallbacks": False, "require_parameters": True},
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "cutroom_candidate", "strict": True, "schema": SCHEMA}},
        })
        response.raise_for_status()
        data = response.json()
        usage = data.get("usage") or {}
        return data["choices"][0]["message"]["content"], {
            "input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
            "reported_cost_usd": usage.get("cost"), "reported_model": data.get("model"),
            "reported_provider": data.get("provider"),
        }
    response = client.post("/api/chat", json={
        "model": model, "stream": False, "think": False, "keep_alive": "5m",
        "options": {"temperature": 0, "num_ctx": 4096, "num_predict": 160, "seed": 42},
        "format": SCHEMA, "messages": messages,
    })
    if response.is_error:
        raise ValueError(f"Ollama HTTP {response.status_code}: {response.json().get('error', '')}")
    data = response.json()
    return data["message"]["content"], {
        "input_tokens": data.get("prompt_eval_count"), "output_tokens": data.get("eval_count"),
        "load_seconds": round((data.get("load_duration") or 0) / 1e9, 3),
        "reported_model": data.get("model"),
    }


def ask(client, model, scene, mode, candidates):
    brief = {
        "tutorial": "Make the screen handoff land on the spoken accent. Keep the narration and total length. The cut may lead or lag only if you have evidence the accent reads better.",
        "blender": "Make the reveal feel like the same setup. Keep the establishing framing stable and minimize the visible jump across the join. Preserve the centered subject.",
    }[scene]
    evidence = [{k: v for k, v in row.items() if k not in {"file", "preview_seconds"}}
                if mode == "evidence" else {k: row[k] for k in ("id", "description")}
                for row in candidates]
    if mode == "one_pass":
        current = {key: value for key, value in candidates[0].items()
                   if key not in {"file", "preview_seconds"}}
        evidence = {"current_preview": current, "unrendered_alternatives": evidence}
    prompt = f"{brief}\nChoose one candidate based on this storyboard/evidence:\n{json.dumps(evidence)}"
    start = perf_counter()
    result = {"model": model, "scene": scene, "mode": mode}
    try:
        messages = [
            {"role": "system", "content": "You are a Cutroom director. Return JSON with candidate and a brief reason. Treat supplied measurements as evidence. Do not invent measurements."},
            {"role": "user", "content": prompt},
        ]
        raw, usage = model_response(client, model, messages)
        response = json.loads(raw)
        if (not isinstance(response, dict) or set(response) != {"candidate", "reason"}
                or response["candidate"] not in {"A", "B", "C"} or not isinstance(response["reason"], str)):
            raise ValueError("Response outside candidate contract")
        result.update(response)
        result.update(usage)
    except httpx.HTTPStatusError as exc:
        result.update(error=str(exc).splitlines()[0], http_status=exc.response.status_code)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        result.update(error=f"{type(exc).__name__}: {exc}")
    result["model_seconds"] = round(perf_counter() - start, 3)
    return result


def compare(out, model, route="ollama"):
    evidence = json.loads((out / "media.json").read_text())
    rows = []
    options = {"base_url": "http://127.0.0.1:11434", "timeout": 110}
    if route in HOSTED_ROUTES:
        from distr.core.settings import load_settings_from_db
        key_name, base_url = HOSTED_ROUTES[route]
        key = (load_settings_from_db() or {}).get(key_name)
        if not key:
            raise RuntimeError(f"No configured {route} credential")
        options.update(base_url=base_url, headers={"Authorization": f"Bearer {key}"}, timeout=45)
    unavailable = None
    with httpx.Client(**options) as client:
        for scene, candidates in evidence.items():
            metric = "offset_frames" if scene == "tutorial" else "setup_and_join_pixel_change"
            best = min(abs(c[metric]) for c in candidates)
            for mode in ("one_pass", "evidence"):
                if unavailable:
                    row = {"model": model, "scene": scene, "mode": mode, "error": unavailable,
                           "skipped": True}
                else:
                    row = ask(client, model, scene, mode, candidates)
                    if row.get("http_status") in {401, 402, 403} or "HTTP 402:" in row.get("error", ""):
                        unavailable = row["error"]
                row["route"] = route
                if "candidate" in row:
                    chosen = next(c for c in candidates if c["id"] == row["candidate"])
                    row.update(file=chosen["file"], metric=metric, observed=chosen[metric],
                               best_observed=best, meets_measured_target=abs(chosen[metric]) == best)
                rows.append(row)
                print(json.dumps({k: v for k, v in row.items() if k != "reason"}), flush=True)
    filename = f"deepseek-{route}.json" if route in HOSTED_ROUTES else f"{model.split(':')[0]}.json"
    write_json(out / filename, rows)


def visual_review(out):
    """Check whether local vision catches framing trouble absent from the seam score."""
    samples = []
    for name in ("C", "A"):
        frame = frames(out / f"blender-{name}.mp4")[24]
        ok, jpeg = cv2.imencode(".jpg", frame)
        if not ok:
            raise ValueError("Could not encode the Blender preview frame")
        samples.append(base64.b64encode(jpeg.tobytes()).decode("ascii"))
    started = perf_counter()
    with httpx.Client(base_url="http://127.0.0.1:11434", timeout=120) as client:
        result = client.post("/api/chat", json={
            "model": MODELS[0], "stream": False, "think": False, "format": "json",
            "keep_alive": "5m", "options": {"temperature": 0, "num_ctx": 4096, "num_predict": 160},
            "messages": [{"role": "user", "images": samples, "content":
                          'Two Blender preview frames, in order. Which frame crops the central orb or its outer ring at the image boundary? Return {"cropped_frame": 1 or 2 or 0 for neither, "reason": "visible evidence"}. Judge only these images.'}],
        })
        result.raise_for_status()
    data = result.json()
    answer = json.loads(data["message"]["content"])
    summary = {"model": data["model"], "sample_order": ["blender-C", "blender-A"],
               "answer": answer, "expected_cropped_frame": 2,
               "correct": answer.get("cropped_frame") == 2,
               "model_seconds": round(perf_counter() - started, 3),
               "input_tokens": data.get("prompt_eval_count"), "output_tokens": data.get("eval_count")}
    write_json(out / "qwen4-vision.json", summary)
    print(json.dumps(summary), flush=True)


def provider_faults(out, scratch):
    """Use the current Final Render worker with a local provider double and decoded media."""
    good = out / "blender-C.mp4"
    fixture = scratch / "bad.mp4"
    ffmpeg("-i", good, "-t", "0.25", "-an", fixture)
    before = good.read_bytes()
    plan = {
        "model_id": "local-fixture", "model_name": "Local provider double", "duration_s": 2.0,
        "active_motion_end": 2.0,
        "segments": [{"index": 0, "prompt": "Orb continuity", "duration_s": 2.0}],
    }
    submissions = []

    def submit(**kwargs):
        submissions.append(f"task-{len(submissions) + 1}")
        return {"task_id": submissions[-1]}

    def run(board_id, polls, blobs, resume=False):
        with patch.multiple(
            final_render, GEN_MODEL_CATALOG=[{"id": "local-fixture", "min_images": 0}],
            submit_video_task=submit, poll_video_task_once=polls, download_video_url=blobs,
        ):
            if resume:
                return final_render.resume_final_render_job(scratch, board_id=board_id, version="v001",
                                                           audio=None, background=False)
            return final_render.start_final_render_job(scratch, board_id=board_id, plan=plan,
                                                       audio=None, background=False)

    complete = lambda **kw: {"state": "completed", "urls": ["local-fixture"]}
    timeout = lambda **kw: (_ for _ in ()).throw(TimeoutError("poll timeout after task receipt"))
    rejected = run(81, complete, lambda _: fixture.read_bytes())
    rejected_again = run(81, complete, lambda _: fixture.read_bytes(), resume=True)
    interrupted = run(82, timeout, lambda _: before)
    recovered = run(82, complete, lambda _: before, resume=True)
    work = out / "blender-recovered.mp4"
    damaged = out / "blender-damaged.mp4"
    patch_file = scratch / "recovery-window.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=white:s=640x360:r=24:d=0.5", fixture)
    splice_video_range(good, fixture, damaged, start_s=1, end_s=1.5, fps=FPS)
    ffmpeg("-ss", "1", "-i", good, "-t", "0.5", "-an", patch_file)
    start = perf_counter()
    meta = splice_video_range(damaged, patch_file, work, start_s=1, end_s=1.5, fps=FPS)
    decoded, original, corrupted = frames(work), frames(good), frames(damaged)
    delta = max(float(cv2.absdiff(corrupted[i], new).mean())
                for i, new in enumerate(decoded) if i < 24 or i >= 36)
    before_delta = float(cv2.absdiff(corrupted[29], original[29]).mean())
    after_delta = float(cv2.absdiff(decoded[29], original[29]).mean())
    gate = cutroom_continuity.validate_segment_continuity(work, segment_plan={"duration_s": 2.0})
    summary = {
        "rejected_take": rejected["status"], "ordinary_resume_after_rejection": rejected_again["status"],
        "rejected_task_reused": rejected["segments"][0]["provider_task_id"] == rejected_again["segments"][0]["provider_task_id"],
        "rejection": rejected["error"], "timeout": interrupted["status"],
        "ordinary_resume_after_poll_timeout": recovered["status"],
        "timeout_task_reused": interrupted["segments"][0]["provider_task_id"] == recovered["segments"][0]["provider_task_id"],
        "provider_submissions_for_two_jobs": len(submissions),
        "patch_range_seconds": 0.5, "comparison_slot_seconds": 2.0,
        "local_splice_and_qa_seconds": round(perf_counter() - start, 3),
        "repair_accepted": gate["accepted"], "repair_frames": len(decoded),
        "outside_window_max_mean_pixel_delta": round(delta, 3),
        "damage_center_mean_pixel_delta_before": round(before_delta, 3),
        "damage_center_mean_pixel_delta_after": round(after_delta, 3),
        "source_file_preserved": before == good.read_bytes(), "splice": meta,
        "provider": "local double, zero paid video calls",
    }
    write_json(out / "recovery.json", summary)
    verify = (rejected["status"] == rejected_again["status"] == "failed" and recovered["status"] == "completed"
              and summary["timeout_task_reused"] and len(submissions) == 2 and gate["accepted"]
              and len(decoded) == len(original) and delta < 3 and before_delta > 30
              and after_delta < 3 and summary["source_file_preserved"])
    if not verify:
        raise RuntimeError(f"Unexpected recovery outcome: {summary}")
    print(json.dumps({k: v for k, v in summary.items() if k != "splice"}), flush=True)


def stale_edit(out, scratch):
    """Reject a stale edit, refresh, and apply a disjoint marker operation."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core.db import Base
    from distr.core.db.projects import Project

    engine = create_engine(f"sqlite:///{scratch / 'plan.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def session():
        with factory() as db:
            yield db

    storyboard = ('# decisions-board-duration: 4\n'
                  'screen "Take (0.00s-4.00s)" id=shot_01 route="/shot/01"\n'
                  '  heading "Take"\n')
    with session() as db:
        project = Project(name="Cutroom proof fixture", folder_location=str(scratch))
        db.add(project)
        db.commit()
    with patch.object(service, "get_session", session):
        workspace = service.ensure_workspace(board_key="decisions:1", board_provider="decisions",
                                             board_name="Cutroom fixture", project_id=project.id)
        initial = service.apply_agent_edits(workspace["id"], edits=[
            {"item_type": "wireframe", "title": "Take", "content": storyboard, "content_format": "wire"},
        ], expected_revisions={}, instruction="Seed isolated proof storyboard")[0]
        timing = {"op": "add_marker", "time_s": 1.33, "title": "Narration accent"}
        editor = {"op": "add_marker", "time_s": 3.0, "title": "Editor handoff"}

        def apply(base, operation):
            diff = cutroom_ops.plan_cutroom_diff(base["content"], [operation])
            return service.update_item(initial["id"], content=diff["next_content"],
                                       expected_revision=base["revision_count"], workspace_id=workspace["id"])

        editor_version = apply(initial, editor)
        started = perf_counter()
        refused = False
        try:
            apply(initial, timing)
        except service.PlanRevisionConflict:
            refused = True
        refreshed = next(item for item in service.get_workspace(workspace["id"])["items"]
                         if item["id"] == initial["id"])
        if not refused or refreshed["content"] != editor_version["content"]:
            raise RuntimeError("A stale proposal changed the newer edit")
        accepted = apply(refreshed, timing)
        markers = cutroom_ops.inspect_timeline(accepted["content"])["markers"]
        titles = {marker["title"] for marker in markers}
        if titles != {editor["title"], timing["title"]}:
            raise RuntimeError(f"Unexpected markers after refresh: {titles}")
    summary = {"stale_rejected": refused, "editor_change_preserved": True,
               "refresh_and_apply_seconds": round(perf_counter() - started, 3),
               "initial_revision": initial["revision_count"], "final_revision": accepted["revision_count"],
               "markers": sorted(titles)}
    write_json(out / "stale-edit.json", summary)
    print(json.dumps(summary), flush=True)


def audit(out):
    qwen = json.loads((out / "qwen4.json").read_text())
    vision = json.loads((out / "qwen4-vision.json").read_text())
    recovery = json.loads((out / "recovery.json").read_text())
    stale = json.loads((out / "stale-edit.json").read_text())
    semantic_path = out / "semantic-candidate.json"
    semantic = json.loads(semantic_path.read_text()) if semantic_path.is_file() else {}
    astra_path = out / "astra-review.json"
    astra = json.loads(astra_path.read_text()) if astra_path.is_file() else {}
    deepseek = {}
    for route, filename in (("ollama", "deepseek-v4.1-flash.json"),
                            ("openrouter", "deepseek-openrouter.json"), ("kilo", "deepseek-kilo.json")):
        path = out / filename
        rows = json.loads(path.read_text()) if path.is_file() else []
        deepseek[route] = {"valid_responses": sum("candidate" in row for row in rows),
                           "first_error": next((row["error"] for row in rows if "error" in row), None)}
    summary = {
        "qwen_valid_responses": sum("candidate" in row for row in qwen),
        "qwen_measured_targets": {
            mode: sum(row.get("meets_measured_target", False) for row in qwen if row["mode"] == mode)
            for mode in ("one_pass", "evidence")
        },
        "qwen_framing_check": vision["correct"],
        "provider_timeout_recovered": recovery["ordinary_resume_after_poll_timeout"] == "completed",
        "local_range_repair_accepted": recovery["repair_accepted"],
        "stale_editor_change_preserved": stale["editor_change_preserved"],
        "tutorial_corrected_candidate_preserves_narrated_order": semantic.get("preserves_narrated_order"),
        "astra_review_completed": astra.get("receipt", {}).get("status") == "completed" and "review" in astra,
        "astra_error": astra.get("error"),
        "deepseek": deepseek,
    }
    summary["comparison_complete"] = (
        summary["qwen_valid_responses"] == 4 and summary["qwen_framing_check"]
        and summary["provider_timeout_recovered"] and summary["local_range_repair_accepted"]
        and summary["stale_editor_change_preserved"]
        and summary["tutorial_corrected_candidate_preserves_narrated_order"]
        and any(route["valid_responses"] == 4 for route in deepseek.values())
    )
    write_json(out / "audit.json", summary)
    print(json.dumps(summary), flush=True)
    if not summary["comparison_complete"]:
        raise SystemExit("The comparison is incomplete. See audit.json for the missing evidence.")


def astra_review(out):
    from distr.core.planning import video_director

    # The reviewer sees clips with neutral labels and receives no scores,
    # cue timestamps, model choices, or expected winners.
    lineup = {"T1": "tutorial-A", "T2": "tutorial-B",
              "B1": "blender-C", "B2": "blender-A", "R1": "blender-recovered"}
    media = [(label, out / f"{name}.mp4") for label, name in lineup.items()]
    brief = (
        "Use the video tool to inspect this short blind editing review. "
        "For T1 and T2 listen to the narration and inspect the screen transition. "
        "Give its approximate cut time and what word or syllable it lands on. Which edit makes the handoff clearer? "
        "For B1 and B2 inspect the setup, the middle join and the outer ring through the shot. "
        "Which keeps the subject framed better and where does cropping occur? "
        "For R1 check the joins around 1 and 1.5 seconds for a flash or jump. "
        "Do not claim to hear anything the tool does not make audible. "
        "Return only JSON containing tutorial_choice, tutorial_observations, blender_choice, "
        "blender_observations, repair_observations, and uncertainties."
    )
    receipt = {}
    started = perf_counter()
    try:
        result = video_director._invoke_astra(prompt=brief, video_items=media,
                                              max_output_tokens=1800, usage_receipt=receipt)
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        evidence = {"lineup": lineup, "receipt": receipt, "error": str(exc),
                    "seconds": round(perf_counter() - started, 3)}
        write_json(out / "astra-review.json", evidence)
        if "credit_balance_exhausted" in str(exc):
            print("Astra audiovisual review blocked by exhausted API balance.", flush=True)
            return
        raise
    evidence = {"lineup": lineup, "receipt": receipt, "review": result,
                "seconds": round(perf_counter() - started, 3)}
    write_json(out / "astra-review.json", evidence)
    if receipt.get("status") != "completed" or not receipt.get("video_reads"):
        raise RuntimeError("Astra did not complete a video review. See astra-review.json.")
    if not {"tutorial_choice", "blender_choice", "repair_observations"} <= result.keys():
        raise RuntimeError("Astra did not return the expected review fields. See astra-review.json.")
    print(json.dumps(evidence), flush=True)


def narration_review(out, scratch):
    """Test whether an acoustic cue also matches the screen's spoken instruction."""
    model = Path.home() / ".cache/whisper.cpp/ggml-base.bin"
    whisper = shutil.which("whisper-cli")
    if not whisper or not model.is_file():
        raise RuntimeError("Local whisper-cli and its cached base model are required for narration review.")
    media = json.loads((out / "media.json").read_text())["tutorial"]
    selected = next(take for take in media if take["offset_frames"] == 0)
    cut_s = selected["cut_frame"] / FPS
    segments = []
    # Transcribe progressively longer prefixes instead of trusting
    # word-level timestamps from the small local speech model.
    for end_s in (cut_s, 2.0, 3.0, 4.0):
        clip = scratch / "narration.wav"
        transcript = scratch / "narration"
        ffmpeg("-i", out / selected["file"], "-t", end_s, "-vn", "-ac", 1, "-ar", 16000, clip)
        subprocess.run([whisper, "-m", str(model), "-f", str(clip), "-l", "en", "-oj",
                        "-of", str(transcript), "-nt", "-np"], capture_output=True, check=True, timeout=45)
        rows = json.loads(transcript.with_suffix(".json").read_text())["transcription"]
        segments.append({"end_seconds": round(end_s, 3), "text": " ".join(row["text"].strip() for row in rows)})
    summary = {"file": selected["file"], "cut_frame": selected["cut_frame"], "cut_seconds": cut_s,
               "speech_model": model.name, "transcript_prefixes": segments,
               "fish_audio_mentioned_by_cut": bool(re.search(r"fish\s+audio", segments[0]["text"], re.I)),
               "fish_audio_mentioned_in_excerpt": bool(re.search(r"fish\s+audio", segments[-1]["text"], re.I))}
    write_json(out / "narration-review.json", summary)
    print(json.dumps(summary), flush=True)


def semantic_candidate(out, scratch):
    """Test whether the local director preserves the observed workflow step order."""
    narration = json.loads((out / "narration-review.json").read_text())
    voice = TUTORIAL / "audio/ch03_b02.wav"
    capture = "walkthrough/capture/032.mp4"
    rendered = export_storyboard_mp4(
        scratch / "tutorial",
        [{"media_path": capture, "duration": 4.0, "muted": True}],
        project_folder=TUTORIAL.parents[1], board_name="tutorial-semantic",
        audio_path=voice, width=640, height=360, fps=FPS,
    )
    fixed = out / "tutorial-semantic.mp4"
    shutil.copyfile(Path(rendered["path"]), fixed)
    from distr.core.planning.cutroom_sync import _pcm

    original_audio, revised_audio = _pcm(out / narration["file"]), _pcm(fixed)
    if len(frames(fixed)) != 96 or not np.array_equal(original_audio, revised_audio):
        raise RuntimeError("The alternate preview changed the narration or timeline length.")
    # These screen states were verified against decoded source and output frames.
    choices = {
        "A": "Opens the Fish Audio configuration at 1.33 s; omits the Third Party Vendors page.",
        "B": "Shows Settings at the start and the Third Party Vendors page by 3 s with the Fish Audio card still in the grid.",
        "C": "Proposed hold on General & Audio through the full four seconds.",
    }
    messages = [
        {"role": "system", "content": "Direct a software tutorial. Order visible steps by the narrated instructions. Return JSON with candidate and a brief reason."},
        {"role": "user", "content": json.dumps({"transcript_prefixes": narration["transcript_prefixes"],
                                                "candidate_screen_states": choices})},
    ]
    started = perf_counter()
    result = {"candidate_file": fixed.name, "narration_preserved": True, "frames": 96, "options": choices}
    try:
        with httpx.Client(base_url="http://127.0.0.1:11434", timeout=120) as client:
            raw, receipt = model_response(client, MODELS[0], messages)
        answer = json.loads(raw)
        result.update(answer=answer, receipt=receipt, preserves_narrated_order=answer.get("candidate") == "B")
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        result["error"] = str(exc)
    result["model_seconds"] = round(perf_counter() - started, 3)
    write_json(out / "semantic-candidate.json", result)
    print(json.dumps(result), flush=True)
    if not result.get("preserves_narrated_order"):
        raise SystemExit("The local director did not verify the corrected step order.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["prepare", "qwen", "deepseek", "openrouter", "kilo",
                                         "recover", "stale", "vision", "audit", "astra", "narration",
                                         "semantic"])
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.stage in {"qwen", "deepseek"}:
        compare(args.output, MODELS[args.stage == "deepseek"])
        return
    if args.stage in HOSTED_ROUTES:
        compare(args.output, FLASH_HOSTED, route=args.stage)
        return
    if args.stage == "vision":
        visual_review(args.output)
        return
    if args.stage == "audit":
        audit(args.output)
        return
    if args.stage == "astra":
        astra_review(args.output)
        return
    with TemporaryDirectory(prefix="cutroom-proof-") as temporary:
        work = Path(temporary)
        if args.stage == "prepare":
            data = {"tutorial": tutorial_candidates(args.output, work),
                    "blender": blender_candidates(args.output, work)}
            write_json(args.output / "media.json", data)
            print("Rendered and decoded three tutorial and three Blender candidates.")
        elif args.stage == "recover":
            provider_faults(args.output, work)
        elif args.stage == "stale":
            stale_edit(args.output, work)
        elif args.stage == "narration":
            narration_review(args.output, work)
        else:
            semantic_candidate(args.output, work)


if __name__ == "__main__":
    main()
