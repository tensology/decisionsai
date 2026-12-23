#!/usr/bin/env python3
"""Publish GitHub releases so the repository's releases mirror CHANGELOG.md.

Every ``## [X.Y.Z] - YYYY-MM-DD`` section in CHANGELOG.md becomes a GitHub
release titled ``DecisionsAI X.Y.Z`` with tag ``vX.Y.Z`` and the section body
as release notes.  The tag points at the first commit that introduced that
version heading in CHANGELOG.md (the release commit for normal releases).

Idempotent: versions that already have a release are skipped.

Usage:
    python bin/publish_releases.py            # backfill every missing release
    python bin/publish_releases.py --dry-run  # list what would be created
    python bin/publish_releases.py --limit 5  # only the 5 most recent missing
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADING_RE = re.compile(r"^## \[(\d+\.\d+\.\d+)\] - (\d{4}-\d{2}-\d{2})\s*$", re.M)


def _run(args: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        cwd=ROOT,
        input=input_text,
        capture_output=True,
        text=True,
    )


def parse_changelog(text: str) -> list[dict[str, str]]:
    """Return changelog entries newest-first with version, date and section body."""
    matches = list(HEADING_RE.finditer(text))
    entries: list[dict[str, str]] = []
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        entries.append(
            {
                "version": m.group(1),
                "date": m.group(2),
                "body": text[start:end].strip(),
            }
        )
    return entries


def first_commit_for_version(version: str, path: str = "CHANGELOG.md") -> str | None:
    """First commit (oldest) that introduced ``## [version]`` into the changelog."""
    r = _run(["git", "log", "--format=%H", "--reverse", "-S", f"## [{version}]", "--", path])
    lines = [line.strip() for line in r.stdout.splitlines() if line.strip()]
    return lines[0] if lines else None


def release_exists(tag: str) -> bool:
    return _run(["gh", "release", "view", tag, "--json", "tagName"]).returncode == 0


def create_release(version: str, body: str, target_sha: str, *, latest: bool) -> subprocess.CompletedProcess:
    tag = f"v{version}"
    cmd = [
        "gh",
        "release",
        "create",
        tag,
        "--title",
        f"DecisionsAI {version}",
        "--notes-file",
        "-",
        "--target",
        target_sha,
        "--latest" if latest else "--latest=false",
    ]
    r = _run(cmd, input_text=body.rstrip() + "\n")
    if r.returncode != 0 and "workflow" in (r.stderr or "").lower() and "scope" in (r.stderr or "").lower():
        # GitHub refuses OAuth-token tag creation when the target commit's history
        # touches .github/workflows.  Push the tag over SSH (no workflow scope needed)
        # and then create the release against the existing tag.
        if _run(["git", "tag", tag, target_sha]).returncode == 0 or _tag_exists_locally(tag):
            pr = _run(["git", "push", "origin", tag])
            if pr.returncode == 0:
                return _run(
                    [
                        "gh",
                        "release",
                        "create",
                        tag,
                        "--title",
                        f"DecisionsAI {version}",
                        "--notes-file",
                        "-",
                        "--verify-tag",
                        "--latest" if latest else "--latest=false",
                    ],
                    input_text=body.rstrip() + "\n",
                )
            return pr
    return r


def _tag_exists_locally(tag: str) -> bool:
    return _run(["git", "rev-parse", "--verify", f"refs/tags/{tag}"]).returncode == 0


def load_changelog() -> str:
    r = _run(["git", "show", "origin/main:CHANGELOG.md"])
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout
    return (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="Publish GitHub releases from CHANGELOG.md (idempotent).")
    ap.add_argument("--dry-run", action="store_true", help="Only print the releases that would be created.")
    ap.add_argument("--limit", type=int, default=0, help="Only the N most recent missing versions (0 = all).")
    args = ap.parse_args()

    entries = parse_changelog(load_changelog())
    if not entries:
        print("No version headings found in CHANGELOG.md", file=sys.stderr)
        return 1
    newest = entries[0]["version"]

    todo: list[tuple[dict[str, str], str]] = []
    for e in entries:
        if release_exists(f"v{e['version']}"):
            continue
        sha = first_commit_for_version(e["version"])
        if not sha:
            print(f"skip {e['version']}: no commit found")
            continue
        todo.append((e, sha))
    if args.limit > 0:
        todo = todo[: args.limit]
    # Create oldest first so the newest release ends up as GitHub's "Latest".
    todo.reverse()

    if not todo:
        print("All changelog versions already have GitHub releases.")
        return 0

    failed = 0
    for e, sha in todo:
        version = e["version"]
        if args.dry_run:
            print(f"would create v{version} at {sha[:8]} ({e['date']})")
            continue
        r = create_release(version, e["body"], sha, latest=(version == newest))
        if r.returncode != 0:
            failed += 1
            print(f"FAILED v{version}: {(r.stderr or r.stdout).strip()[:300]}")
        else:
            print(f"created v{version} at {sha[:8]}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
