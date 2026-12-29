"""Integrity and identity checks for staged evidence. Never publishes a capture."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
import re

from PIL import Image

from .state_capture import SIZES


def require(condition, message):
    if not condition:
        raise ValueError(message)


def audit(folder, inventory):
    catalogue=json.loads((folder/"catalogue.json").read_text())
    require(catalogue["project"]==inventory["project"] and catalogue["inventory"]==inventory["dry_runs"][0],
            "Wrong project or inventory")
    require(not catalogue["published"] and catalogue.get("ended"), "Expected a complete staged batch")
    pages={item["id"] for item in inventory.get("templates",[])}
    pairs=defaultdict(set)
    images=defaultdict(list)
    login=set()
    counts=Counter()
    failures=[]
    seen=set()
    attempts=0
    for result in catalogue["results"]:
        job=result.get("job",result)
        size=job["viewport"]
        identity=(job["page_id"],job["role"],job["state"])
        require(identity[0] in pages and size in SIZES and size not in pairs[identity], "Unknown or repeated job")
        pairs[identity].add(size)
        status=result["status"]
        counts[status]+=1
        if status=="blocked":
            require(result.get("reason"), "Missing blocker")
            continue
        attempts+=1
        require(result["context_closed"] and tuple(result["size"])==SIZES[size], "Invalid capture context")
        if status not in {"verified","login_transition","transition","denied"}:
            failures.append(dict(page_id=identity[0], state=identity[2], viewport=size, reason=status))
        if status=="verified":
            require(result["role_ok"] and result["control"] and result["matched"] and
                    result["http"]==200 and result["final"]==job["final"] and not result["broken"] and
                    not result["error"] and not result["shell"] and result["overlay"]==(job["consent"]=="overlay"),
                    "Unverified page passed")
        if "geometry" not in result:
            require(status not in {"verified","transition","login_transition","denied"}, "Missing evidence")
            continue
        for key in ("geometry","viewport","full"):
            require(re.fullmatch("[0-9a-f]{64}",result[key]),"Invalid evidence ID")
        geometry=json.loads((folder/"geometry"/(result["geometry"]+".json")).read_text())
        require(sha256(json.dumps(geometry,sort_keys=True).encode()).hexdigest()==result["geometry"],"Changed layout")
        require(all(set(row)=={"k","p","t","r"} and len(row["r"])==4 for row in geometry["records"]),
                "Unexpected geometry payload")
        for kind in ("viewport","full"):
            key=result[kind]
            file=folder/"images"/(key+".png")
            require(sha256(file.read_bytes()).hexdigest()==key, "Changed PNG")
            with Image.open(file) as img:
                require(img.format=="PNG" and (kind=="full" or img.size==SIZES[size]), "Bad frame")
                img.verify()
            seen.add(key)
        images[result["full"]].append(result)
        if result["login"]:
            login.add(result["viewport"])
    require({key[0] for key in pairs}==pages and all(sizes==set(SIZES) for sizes in pairs.values()),
            "Missing required viewport")
    duplicates=[]
    for key,group in images.items():
        for result in group:
            if result["status"]=="verified" and result["job"]["role"]!="guest":
                require(result["viewport"] not in login, "Login substituted for private page")
        if len(group)<2:
            continue
        finals={r["final"] for r in group}
        if all(r["login"] for r in group):
            reason="shared login destination"
        elif len(finals)==1:
            reason="same rendered destination"
        elif all(r["status"]!="verified" for r in group):
            reason="rejected duplicate"
        else:
            reason="conflicting destinations, review required"
            failures.append(dict(reason=reason,digest=key))
        duplicates.append(dict(digest=key,reason=reason,states=[r["job"]["state"] for r in group]))
    return dict(project=inventory["project"],name=inventory["name"],templates=len(pages),
                states=len(pairs),attempts=attempts,distinct_pngs=len(seen),status=dict(counts),
                blocker=catalogue.get("blocked"),duplicates=duplicates,rejections=failures)

