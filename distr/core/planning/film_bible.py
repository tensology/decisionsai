"""Per-project film bible for video plans.

One markdown file per project, ``<project>/.planning/film-bible.md``. It is not a plan item and
not a global setting. Saves use the same file helpers as plan items (atomic write, content hash,
dated copy under ``.planning/history/film-bible/``). A bible that was never saved is returned as
the seeded headings without writing anything; the first save creates the file.
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

from distr.core.planning.files import atomic_write, content_hash, history_copy, read_item_file

FILM_BIBLE_FILE = "film-bible.md"
FILM_BIBLE_HISTORY_ID = "film-bible"
FILM_BIBLE_SECTIONS = ("Style", "Tone", "Palette", "Characters", "Continuity", "References")
MAX_FILM_BIBLE_CHARS = 512_000
_HISTORY_NAME = re.compile(r"^(\d{8}T\d{6})(?:-r(\d+))?\.md$")


class FilmBibleConflict(Exception):
    """The file changed since the editor loaded it."""


def film_bible_template() -> str:
    body = "\n".join(f"## {name}\n" for name in FILM_BIBLE_SECTIONS)
    return f"# Film bible\n\n{body}"


def film_bible_path(planning_dir: str | Path) -> Path:
    return Path(planning_dir) / FILM_BIBLE_FILE


def _history_dir(planning_dir: str | Path) -> Path:
    return Path(planning_dir) / "history" / FILM_BIBLE_HISTORY_ID


def read_film_bible(planning_dir: str | Path) -> dict:
    text = read_item_file(film_bible_path(planning_dir))
    exists = text is not None
    content = text if exists else film_bible_template()
    return {
        "content": content,
        "exists": exists,
        "hash": content_hash(content),
        "file": FILM_BIBLE_FILE,
        "history_count": len(list_film_bible_history(planning_dir)),
    }


def save_film_bible(planning_dir: str | Path, content: str, expected_hash: str | None = None) -> dict:
    if not isinstance(content, str):
        raise ValueError("Film bible content must be text.")
    if len(content) > MAX_FILM_BIBLE_CHARS:
        raise ValueError("Film bible is too large to save.")
    target = film_bible_path(planning_dir)
    current = read_item_file(target)
    if expected_hash and current is not None and content_hash(current) != expected_hash:
        raise FilmBibleConflict("A newer revision of the film bible was saved elsewhere.")
    if current is not None and current == content:
        return read_film_bible(planning_dir)
    revision = len(list_film_bible_history(planning_dir)) + 1
    atomic_write(target, content)
    history_copy(
        SimpleNamespace(root_path=str(Path(planning_dir))),
        SimpleNamespace(id=FILM_BIBLE_HISTORY_ID, file_path=str(target), content_format="markdown"),
        content,
        revision,
    )
    return read_film_bible(planning_dir)


def list_film_bible_history(planning_dir: str | Path) -> list[dict]:
    folder = _history_dir(planning_dir)
    if not folder.is_dir():
        return []
    rows = []
    for entry in folder.iterdir():
        match = _HISTORY_NAME.match(entry.name)
        if not entry.is_file() or not match:
            continue
        rows.append({
            "name": entry.name,
            "saved_at": match.group(1),
            "revision": int(match.group(2)) if match.group(2) else None,
            "size": entry.stat().st_size,
        })
    rows.sort(key=lambda row: (row["revision"] or 0, row["saved_at"]), reverse=True)
    return rows
