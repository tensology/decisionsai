"""Explicit, offline Phase 1 dry runs. No database writes, publication or capture."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from distr.core.planning.project_scan import sitemap_cache_path
from distr.core.planning.project_scan_sitemap import stage_page_inventory
from distr.core.planning.page_inventory import normalize


def digest(obj):
    return sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def write(path, obj):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        json.dump(obj, f, indent=2, sort_keys=True)
    os.replace(f.name, path)


def cards(db, project, root):
    cache = sitemap_cache_path(root)
    data = json.loads(cache.read_text()) if cache.is_file() and not cache.is_symlink() else {}
    sitemap = data.get("model") if data.get("project_root") == str(root) else None
    boards = []
    for wid, board in db.execute("SELECT id,board_key FROM plan_workspaces WHERE project_id=? ORDER BY id", (project,)):
        items = db.execute("SELECT id,content FROM plan_items WHERE workspace_id=? AND item_type='flows' ORDER BY id",
                           (wid,)).fetchall()
        for item, source in items or [(None, "")]:
            result = subprocess.run(["node", str(ROOT / "scripts/inventory_cards.mjs")],
                                    input=json.dumps(dict(sitemap=sitemap, source=source or "")),
                                    text=True, capture_output=True, check=True, timeout=45)
            boards.append(dict(workspace=wid, board=board, item=item, content_digest=digest(source),
                               cache_digest=digest(sitemap) if sitemap else None, **json.loads(result.stdout)))
    return boards


def observed(root, inputs):
    rows, hosts, issues = [], set(), []
    for folder in [root/".planning", root/"planning"]:
        if not folder.is_dir() or folder.is_symlink():
            continue
        for file in sorted(folder.glob("*.json")):
            if file.is_symlink() or file.stat().st_size > 8_000_000:
                continue
            try:
                record = json.loads(file.read_bytes())
            except (ValueError, UnicodeError):
                continue
            if not isinstance(record, dict) or not record.get("captured_at") or not record.get("url"):
                continue
            host = urlsplit(record["url"]).netloc
            if not host or "@" in host:
                continue
            hosts.add(host)
            ref = dict(source=str(file.relative_to(root)), observed=record["captured_at"], origin="capture")
            rows.append(dict(ref, route=record["url"]))
            for link in (record.get("controls") or {}).get("links", []):
                if link.get("kind") == "route" and link.get("to", "").startswith("/"):
                    rows.append(dict(ref, route="https://" + host + link["to"]))
    host = next(iter(hosts)) if len(hosts) == 1 else ""
    if len(hosts) > 1:
        issues.append("multiple capture hosts, unassigned source host")
    approved = set()
    for name, path in inputs:
        data = json.loads(path.read_bytes())
        host = urlsplit(data["url"]).netloc
        approved.add(host)
        if not host or len(approved) != 1 or data["status"] != 200:
            raise ValueError("invalid or mixed deployment evidence")
        ref = dict(source=path.name, observed=data["observed"], origin=name)
        for route in data["links"]:
            if not route.startswith("/") or route.startswith("//"):
                raise ValueError("expected same-host paths")
            rows.append(dict(ref, route=route))
        for check in data.get("checks", []):
            rows.append(dict(ref, origin="probe", route=check["request"], status=check["status"],
                             canonical=normalize(check["canonical"])[1] if check.get("canonical") else "",
                             final=normalize(check["final"])[1]))
    return host, rows, issues


def run(db, project, name, folder, inputs):
    root = Path(folder).expanduser().resolve() if folder else None
    if not root or not root.is_dir():
        saved = cards(db, project, root) if root else []
        return dict(project=project, name=name, status="missing checkout",
                    boards=[{k:v for k,v in b.items() if k != "cards"} for b in saved],
                    cards=[dict(c, workspace=b["workspace"]) for b in saved for c in b["cards"]],
                    discrepancies=["No source checkout, board evidence only"])
    git = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
    boards = cards(db, project, root)
    host, rows, issues = observed(root, inputs)
    report = stage_page_inventory(root, project, boards, host=host, observations=rows)
    report["discrepancies"].extend(issues)
    report.update(name=name, revision=git.stdout.strip() or None, deployment_id=None,
                  boards=[{k:v for k,v in b.items() if k != "cards"} for b in boards],
                  status="review" if report["screen_count"] else "no confirmed screens")
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    scope = ap.add_mutually_exclusive_group(required=True)
    scope.add_argument("--project", type=int)
    scope.add_argument("--all", action="store_true")
    ap.add_argument("--checkout", type=Path, help="Verified alternate root for a single project")
    ap.add_argument("--exclude", type=int, action="append", default=[])
    ap.add_argument("--db", type=Path, default=ROOT/"db/settings.db")
    ap.add_argument("--out", required=True, type=Path)
    for option in ("home", "sitemap", "cms"):
        ap.add_argument("--" + option, type=Path)
    args = ap.parse_args()
    inputs = [(key, getattr(args, key)) for key in ("home", "sitemap", "cms") if getattr(args, key)]
    if (inputs or args.checkout) and not args.project:
        ap.error("deployment evidence must be scoped to one project")
    args.out.mkdir(parents=True, mode=0o700, exist_ok=True)
    summary = []
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        projects = db.execute("SELECT id,name,folder_location FROM projects WHERE deleted_at IS NULL ORDER BY id").fetchall()
        for project, name, folder in projects:
            if project in args.exclude or (not args.all and project != args.project):
                continue
            try:
                if args.checkout:
                    folder = str(args.checkout.resolve())
                start = datetime.now(timezone.utc).isoformat()
                a = run(db, project, name, folder, inputs)
                b = run(db, project, name, folder, inputs)
                if args.checkout:
                    a["checkout_override"] = b["checkout_override"] = folder
                hashes = [digest(a), digest(b)]
                if hashes[0] != hashes[1]:
                    raise ValueError("input or output changed during verification")
                a.update(scanned_at=start, dry_runs=hashes, published=False)
                write(args.out/f"project-{project}.json", a)
                result = dict(id=project, name=name, status=a["status"], screens=a.get("screen_count"),
                              cards=len(a.get("cards", [])), unresolved=len(a.get("unresolved", [])),
                              issues=len(a.get("discrepancies", [])), boards=len(a["boards"]), digest=hashes[0])
            except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
                result = dict(id=project, name=name, status="failed", error=str(exc)[:180])
            summary.append(result)
            print(result, flush=True)
    if not summary:
        ap.error("no matching project")
    write(args.out/("summary.json" if args.all else f"summary-{args.project}.json"), summary)
    return int(any(row["status"] == "failed" for row in summary))


if __name__ == "__main__":
    sys.exit(main())
