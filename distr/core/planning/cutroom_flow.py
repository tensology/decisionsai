"""Read-only visual review. Rules come from the current board, never a prior film."""
from __future__ import annotations

import subprocess
import math

import cv2
import numpy as np

from . import cutroom_sync as sync


def unit(value):
    return round(float(np.clip(value, 0, 1)), 4)


def lighting(frame):
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return {"luma": round(float(gray.mean()), 3), "contrast": round(float(gray.std()), 3)}


def rise(values):
    """Reward a sustained increase. A one-frame switch cannot earn a ramp."""
    x = np.asarray(values, float)
    if len(x) < 2:
        return 0.
    gain = x[-1] - x[0]
    largest = np.diff(x).max()
    return unit(gain / 15) * unit(1.25 * (1 - largest/max(gain, .01)))


def floor(frame, band=(.8, .99)):
    a, b = [round(frame.shape[0]*v) for v in band]
    roi = frame[a:b]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).astype(float)
    peaks = gray - cv2.GaussianBlur(gray, (0, 0), 2)
    blue, green, red = cv2.split(roi.astype(float))
    hot = (peaks > 13) & (gray > 50)
    cyan = (blue > red+25) & (green > red+15) & (gray > 55)
    warm = (red > blue+30) & (red > 100)
    return dict(highlight_fraction=round(float(hot.mean()), 5),
                cyan_fraction=round(float(cyan.mean()), 5), warm_fraction=round(float(warm.mean()), 5),
                reflection_contrast=round(float(peaks.std()), 3),
                wetness=unit(.6*unit(hot.mean()/.025)+.4*unit(peaks.std()/10)))


def transition(before, after):
    delta = cv2.absdiff(before, after)
    mad = float(delta.mean())
    coverage = float((delta.mean(axis=2) > 40).mean())
    return dict(strength=round(mad, 3), changed_fraction=round(coverage, 4),
                hard_cut=mad > 42 and coverage > .38)


def cue_audio(ref, output, time, fps):
    # Center the cue in the second correlation window so both lag signs are searchable.
    center = round(time*sync.RATE)
    width = sync.RATE // 5  # 200 ms for an individual beat, alongside the sync tool’s one-second windows.
    start = max(0, min(center-width//2, len(ref)-width))
    left = start - sync.RATE
    def segment(data, stop):
        return np.pad(data[max(0, left):stop].astype(float), (max(0, -left), 0))
    if center >= len(output) or center >= len(ref):
        return dict(status="missing")
    check = sync.compare_audio(segment(ref, start+width),
                               segment(output, start+width+sync.RATE//3), fps)
    row = next((w for w in check["windows"] if w["at_s"] == 1), None)
    if row is None:
        return dict(status="silent", window_start_s=start/sync.RATE, window_ms=200,
                    output_quiet=bool(np.max(np.abs(output[start:start+width])) < .0001))
    return dict(window_start_s=start/sync.RATE, window_ms=200, **{k: v for k, v in row.items() if k != "at_s"})


def offset(observed, target, fps, at=None):
    return dict(observed_frame=observed, expected_frame=target, offset_frames=observed-target,
                offset_ms=round(1000*(observed/fps-(target/fps if at is None else at)), 3))


def jump_frame(frames, target, radius=10):
    """First new central subject or rising silhouette. Independent of the soundtrack."""
    lo = max(0, target-radius)
    start = frames[lo]
    def subject(img):
        b, g, r = cv2.split(img.astype(float))
        return (r > 75) & (r > 1.22*g) & (g > 1.08*b)
    base = subject(start)[0:104, 90:230].mean()
    for i in range(lo+1, min(max(frames)+1 if isinstance(frames, dict) else len(frames), target+radius+1)):
        if subject(frames[i])[:104, 90:230].mean() > base+.004:
            return i
        # Also handle achromatic motion tests with a bright shape on a dark field.
        if np.array_equal(frames[i][:,:,0], frames[i][:,:,2]):
            y, x = np.where(frames[i][:,:,0] > 100)
            old = np.where(start[:,:,0] > 100)[0]
            if len(y) and len(y) < frames[i].shape[0]*frames[i].shape[1]*.5 and (
                    not len(old) or np.mean(y) < np.mean(old)-1):
                return i
    return None


def camera_scale(before, after):
    """Robust apparent scale of the head, from tracked image features."""
    a, b = [cv2.cvtColor(im[:, :215], cv2.COLOR_BGR2GRAY) for im in (before, after)]
    pts = cv2.goodFeaturesToTrack(a, 100, .015, 5)
    if pts is None or len(pts) < 6:
        return None
    end, good, err = cv2.calcOpticalFlowPyrLK(a, b, pts, None)
    keep = (good.ravel() > 0) & (err.ravel() < 28)
    if keep.sum() < 6:
        return None
    matrix, inliers = cv2.estimateAffinePartial2D(pts[keep], end[keep], ransacReprojThreshold=2)
    if matrix is None or inliers.sum() < 6:
        return None
    return round(float(np.linalg.norm(matrix[:, 0])), 5)


def ribbon(frame):
    """Image-space proxies, calibrated for the intro's side profile and ribbon palette."""
    b, g, r = cv2.split(frame.astype(float))
    core = (b > 175) & (g > 150) & (r > 120)
    color = core | ((b > 145) & ((g > 145) | (r > 155)))
    chest = color[137:178, 46:177]
    # A lit path across the front must not stop at the left silhouette.
    wrap = chest.any(axis=0).mean()
    lens = color[120:, 200:].mean()
    mouth = core[90:137, 166:228].any(axis=0).mean()
    return {"chest_coverage": round(float(wrap), 4), "lens_area": round(float(lens), 4),
            "mouth_span": round(float(mouth), 4), "left_arc": round(float(color[92:160,:53].mean()), 4)}


def decode(path, fps, needed):
    cap = cv2.VideoCapture(str(path))
    rows, frames = [], {}
    prev = None
    try:
        if not cap.isOpened() or abs(cap.get(cv2.CAP_PROP_FPS)-fps) > .01:
            raise ValueError("Video is missing or its frame rate differs from the requested board rate.")
        while True:
            ok, image = cap.read()
            if not ok:
                break
            i = len(rows)
            im = cv2.resize(image, (320, 180), interpolation=cv2.INTER_AREA)
            if i in needed:
                frames[i] = im
            rows.append(dict(frame=i, **lighting(im), **transition(im if prev is None else prev, im)))
            prev = im
    finally:
        cap.release()
    if not rows:
        raise ValueError("No decoded frames.")
    return rows, frames


def intro_actions(frames, series, rules, fps, record, flag):
    """The board profile enables these subject-specific measurements only for this intro."""
    a = rules["actions"]
    jump = a["jump"]
    hit = a["hit_s"]
    if not frames or min(frames) > jump-10 or max(frames) < a["pullout"]:
        return
    found = jump_frame(frames, jump)
    evidence = {}
    if found is not None:
        evidence["emergence"] = offset(found, jump, fps, hit)
        tops = []
        for i in range(found, found+6):
            b, g, r = cv2.split(frames[i].astype(float))
            y = np.where(((r > 75) & (r > 1.22*g) & (g > 1.08*b))[:104,90:230])[0]
            tops.append(int(y.min()) if len(y) else None)
        evidence["subject_top_px"] = tops
        up = next((found+i for i in range(1,len(tops)) if None not in tops[i-1:i+1]
                   and tops[i] < tops[i-1]-2), None)
        evidence["upward_motion"] = offset(up, jump, fps, hit) if up else None
    flash = next((i for i in range(jump-6, jump+7) if series[i]["strength"] > 20), None)
    evidence["burst_change_proxy"] = offset(flash, jump, fps, hit) if flash else None
    record(jump, "action", unit(1-abs(found-jump)/5) if found is not None else 0, evidence)
    if found is None or abs(found-jump)>1:
        flag(found if found is not None else jump, "action", "Subject appearance outside the hit tolerance.")

    plant = a["plant"]
    support = {}
    for i in range(jump, plant+5):
        gray = cv2.cvtColor(frames[i], cv2.COLOR_BGR2GRAY)
        support[i] = round(min(float((gray[139:155,x:x+20]<39).mean()) for x in (128,171)), 3)
    contact = next((i for i in range(jump, plant+3) if min(support[i+j] for j in range(3))>.2), None)
    landing = dict(foot_band_dark_coverage=support, method="First sustained dark pair in floor contact band, not a rig contact sensor.")
    if contact is not None:
        landing.update(offset(contact, plant, fps), from_hit_ms=round(1000*(contact/fps-hit), 2))
        record(plant, "action", unit(1-abs(contact-plant)/5), landing)
        if abs(contact-plant)>1:
            flag(contact,"action","Possible early or late forefoot contact. Inspect landing.")
    else:
        record(plant, "action", None, dict(landing, status="No visible pair of feet to measure."))

    for key, field, threshold in (("wrap","chest_coverage",.75), ("lens","lens_area",.4)):
        t = a[key]
        data = ribbon(frames[t])
        score = unit(data[field]/threshold)
        record(t, "action", score, data)
        if score < .75:
            flag(t, "action", "Weak foreground signal at " + key + " cue.")
    mouth = a["mouth"]
    profile = {}
    for i in range(mouth-7, a["release"]+1):
        data = ribbon(frames[i])
        patch = frames[i][97:139,198:231]
        data["bright_exit_pixels"] = int(np.all(patch > [190,160,155], axis=2).sum())
        profile[i] = data
    base = profile[mouth-7]["bright_exit_pixels"]
    onset = next((i for i,d in profile.items() if d["bright_exit_pixels"] > max(80, base*1.65)), None)
    gaps = [i for i,d in profile.items() if d["left_arc"]>.05 and d["mouth_span"]>.45
            and d["chest_coverage"]<.55]
    if gaps:
        flag(gaps[0], "action", f"Visible arc and mouth signal, weak intervening chest coverage through F{gaps[-1]}. Check occlusion.")
    score = unit(1-abs(onset-mouth)/6) if onset is not None else 0.
    record(mouth, "action", score*(1-len(gaps)/len(profile)),
           dict(profile=profile, weak_connection_frames=gaps,
                exit_growth=offset(onset,mouth,fps) if onset else None))
    if onset is None or abs(onset-mouth)>1:
        flag(onset or mouth, "action", "Mouth signal growth off cue or uncertain. Check jaw.")
    peak = a["peak"]
    record(peak, "action", unit(profile[peak]["mouth_span"]), profile[peak])
    end = a["pullout"]
    scales = [camera_scale(frames[i-1],frames[i]) for i in range(a["release"]+1,end+1)]
    valid = [x for x in scales if x is not None]
    scale = math.prod(valid) if len(valid)>=len(scales)*.75 else None
    record(end, "action", unit((1-scale)/.25) if scale else None,
           dict(feature_scales=scales, apparent_scale=round(scale,4) if scale else None))
    if scale is None or scale>.82:
        flag(end,"action","No reliable fast pull-out before the wide cut.")


def judge(video, master, planning, shots, audio, rules):
    fps = audio["fps"]
    if rules.get("fps", fps) != fps:
        raise ValueError("Review rules and timeline must use the same frame rate.")
    opening = rules.get("opening")
    targets = set(rules.get("floor_frames", []))
    if rules.get("actions"):
        targets.update(range(rules["actions"]["jump"]-10, rules["actions"]["pullout"]+1))
    series, frames = decode(video, fps, targets)
    beats = {}
    for shot in shots:
        n = round(shot["start_s"]*fps)
        beats[n] = dict(title=shot.get("note","")[:96], frame=n)
    for cue in audio["cues"]:
        beats[cue["frame"]] = dict(title=cue["title"],frame=cue["frame"])
    for n,title in rules.get("extra_beats",{}).items():
        beats[int(n)] = dict(title=title,frame=int(n))
    if not beats:
        raise ValueError("No beat markers or shots to score.")
    keys = sorted(beats)
    breaks = []
    def flag(f, gap, detail):
        breaks.append(dict(frame=f,time_s=round(f/fps,4),gap=gap,detail=detail))
    def record(f, category, score, evidence):
        beat = beats[min(keys,key=lambda k: abs(f-k))]
        if score is not None:
            beat["scores"][category] = unit(score)
        beat["evidence"][category] = evidence

    ref = sync._pcm(master)
    try:
        out = sync._pcm(video)
    except (ValueError, subprocess.CalledProcessError):
        out = np.array([])
    cuts = set(rules.get("authorized_cuts", []))
    continuous = rules.get("continuous", [])
    joins = dict(rules.get("joins", {}))
    classes = dict(rules.get("motion_classes", {}))
    shot_starts = sorted(round(s["start_s"]*fps) for s in shots)
    for shot in shots:
        start = str(round(shot["start_s"]*fps))
        if shot.get("motion_class"):
            classes[start] = shot["motion_class"]
        if shot.get("join_instruction"):
            joins[start] = shot["join_instruction"]
    times = {c["frame"]: c["time_s"] for c in audio["cues"]}
    # A still beside a cut is not a dropped frame. Require movement on both sides.
    repeats = set()
    start = None
    for i, row in enumerate(series):
        if row["strength"] < .45:
            if start is None:
                start = i
            continue
        if start is not None and start > 0:
            neighbors = (series[start-1], row)
            if all(r["strength"] > 2.5 and not r["hard_cut"] and r["frame"] not in cuts
                   for r in neighbors):
                repeats.update(range(start, i))
        start = None
    for idx,n in enumerate(keys):
        end = keys[idx+1] if idx+1<len(keys) else len(series)
        beat = beats[n]
        stamp = times.get(n,n/fps)
        lag = cue_audio(ref,out,stamp,fps)
        beat.update(time_s=round(stamp,5), scores={}, evidence={"audio":lag})
        quiet = lag["status"] == "silent" and lag.get("output_quiet")
        if not quiet and (lag["status"]!="aligned" or abs(lag.get("lag_ms", 0)) >= 50):
            flag(n,"audio",f"Cue alignment needs review ({lag}).")
        if n>=len(series):
            flag(n,"missing","Video ends before this cue.")
            continue
        window = series[n:end]
        parent = max((k for k in shot_starts if k<=n), default=n)
        mode = classes.get(str(n), classes.get(str(parent)))
        join = joins.get(str(n))
        required = join in ("cut","hard_cut")
        if join and join not in ("continuous", "cut", "hard_cut"):
            flag(n, "join", "Join instruction requires manual review.")
        if n in shot_starts[1:] and not join and n not in cuts and not any(lo<=n<=hi for lo,hi in continuous):
            beat["evidence"]["join_status"] = "unspecified"
        if required and not series[n]["hard_cut"]:
            flag(n,"pacing","Specified hard cut missing.")
        faults = int(required and not series[n]["hard_cut"])
        for row in window:
            i = row["frame"]
            active = any(lo<=i<=hi for lo,hi in continuous) or mode=="motion" or join=="continuous"
            if i in cuts and join!="continuous" or i==n and required:
                continue
            if row["hard_cut"] and (active or mode=="still") and not (mode=="new_scene" and i==n and join!="continuous"):
                flag(i,"pacing","Abrupt visual discontinuity or pose jump.")
                faults += 1
            elif active and i in repeats:
                flag(i,"pacing","Near-duplicate frame between moving frames.")
                faults += .25
        if mode and mode not in ("still","motion","new_scene"):
            raise ValueError("Unknown storyboard motion class.")
        if mode and len(window)>1:
            moving = max(r["strength"] for r in window[1:])>1
            if (mode=="still" and moving) or (mode=="motion" and not moving):
                flag(n,"class","Picture motion conflicts with specified class.")
                faults += 1
        if faults or mode or join or n in cuts or any(lo<=n<=hi for lo,hi in continuous):
            record(n,"pacing",max(0,1-faults),dict(motion_class=mode,join=join,peak_change=max(
                r["strength"] for r in window),boundary_change=series[n]["strength"]))
        if opening and opening[0]<n<=opening[1]:
            trace = [r["luma"] for r in series[opening[0]:n+1]]
            score = rise(trace)
            record(n,"light",score,dict(luma=trace[-1],change=round(trace[-1]-trace[0],3)))
            if n==opening[1] and score<.75:
                flag(n,"light","Insufficient sustained rise from the dark stage.")
    stills = {round(s["start_s"]*fps):s.get("start_frame") for s in shots}
    stills.update(rules.get("references",{}))
    for i in rules.get("floor_frames",[]):
        if i not in frames:
            continue
        name = stills.get(str(i)) or stills.get(i)
        stats = floor(frames[i],rules["floor_band"])
        comparison = None
        if name and all(c.isalnum() or c in "_-" for c in name):
            path = planning/(name+".png")
            if path.is_file() and not path.is_symlink():
                still = cv2.imread(str(path))
                if still is not None:
                    comparison = floor(cv2.resize(still,(320,180),interpolation=cv2.INTER_AREA),rules["floor_band"])
        score = stats["wetness"]
        if comparison:
            for k in ("cyan_fraction","warm_fraction"):
                if comparison[k]>.01 and stats[k]<comparison[k]*.2:
                    score *= .65
        record(i,"texture",score,dict(take=stats,reference=comparison))
        if score<.55:
            flag(i,"texture","Weak floor glints or missing reflected light.")
    if rules.get("actions") and not targets.issubset(frames):
        flag(min(targets.difference(frames)), "missing", "Missing frames for visual review.")
    elif rules.get("actions"):
        intro_actions(frames, series, rules, fps, record, flag)
    for beat in beats.values():
        scores = list(beat["scores"].values())
        beat["score"] = unit(np.mean(scores)) if scores else None
    scored = [b["score"] for b in beats.values() if b["score"] is not None]
    score = unit(np.mean(scored)) if scored else None
    aligned = bool(audio["audio_check"]["aligned"]) and not any(b["gap"]=="audio" for b in breaks)
    missing_classes = [k for k in shot_starts if str(k) not in classes]
    missing_joins = [k for k in keys if beats[k]["evidence"].get("join_status")=="unspecified"]
    return dict(flow_score=score, audio_aligned=aligned, sync=audio,
                breaks=sorted(breaks,key=lambda v:v["frame"]), beats=[beats[i] for i in keys],
                frame_series=series, authorized_cuts=sorted(cuts),
                review_only=True, unclassified_frames=missing_classes, unspecified_joins=missing_joins,
                meets_numeric_gate=bool(score is not None and score>=.75 and aligned and not breaks and shot_starts and not missing_classes and not missing_joins),
                method="Mean applicable scores per beat, then mean of scored beats. Color, coverage and optical scale are proxies. No identity, motion class, licensing or spend approval.")
