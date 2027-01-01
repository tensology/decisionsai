"""Skill router — lazy skill selection over a SQLite FTS5 index.

Replaces "project every skill into every session" with a small always-on router
skill that asks this module for the top-N skills for a task. The index is built
from ``distr.core.skills.catalog.load_registry()`` (native + ECC + imported),
so routing covers the whole federated catalog.

Public API
----------
``route_skills(query, *, limit=3, project_stack=None) -> list[RouteHit]``
``build_index(force=False) -> int``
``instructions_for_group(group) -> str``  (MCP ``decisions_retrieve_instructions``)
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from distr.core.skills.catalog import load_registry, registry_by_id

INDEX_VERSION = 1
_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "for", "from", "how", "i",
    "in", "is", "it", "me", "my", "of", "on", "or", "please", "the", "this", "to", "we", "what",
    "when", "with", "you", "your", "before", "after", "into", "onto", "under", "over",
    "enters", "enter", "main", "branch", "across", "between",
}


def index_path() -> Path:
    explicit = (os.environ.get("DECISIONS_SKILLS_FTS") or "").strip()
    if explicit:
        path = Path(explicit)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    try:
        from distr.core.paths import DB_DIR

        base = Path(DB_DIR)
        base.mkdir(parents=True, exist_ok=True)
        return base / "skills_fts.sqlite"
    except Exception:
        import tempfile

        return Path(tempfile.gettempdir()) / "decisions-skills-fts.sqlite"


@dataclass
class RouteHit:
    id: str
    score: float
    why: str
    name: str = ""
    description: str = ""
    category: str = ""
    tier: str = ""
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def tokenize(query: str) -> list[str]:
    tokens = [t for t in re.split(r"[^a-z0-9]+", (query or "").lower()) if t and t not in _STOPWORDS]
    return tokens[:24]


def _row_text(row: dict[str, Any]) -> str:
    parts = [
        str(row.get("id") or ""),
        str(row.get("name") or ""),
        str(row.get("description") or ""),
        str(row.get("category") or ""),
        str(row.get("tier") or ""),
        " ".join(str(t) for t in (row.get("tags") or []) if t),
        " ".join(str(t) for t in (row.get("allowed_tools") or []) if t),
    ]
    return " ".join(parts)


def _connect() -> sqlite3.Connection:
    path = index_path()
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS skills ("
        " id TEXT PRIMARY KEY, name TEXT, description TEXT, category TEXT, tier TEXT,"
        " source TEXT, tags TEXT, allowed_tools TEXT, payload TEXT)"
    )
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS skills_fts USING fts5("
            " id UNINDEXED, name, description, category, tier, tags, allowed_tools,"
            " tokenize='porter unicode61')"
        )
        conn.execute("SELECT 1 FROM skills_fts LIMIT 1")
    except sqlite3.OperationalError:
        pass


def _registry_signature() -> str:
    rows = load_registry()
    import hashlib

    digest = hashlib.sha256()
    for row in rows:
        digest.update(
            f"{row.get('id')}|{row.get('description')}|{row.get('tier')}|{row.get('proficiency')}|"
            f"{','.join(str(t) for t in (row.get('tags') or []))}\n".encode("utf-8")
        )
    return f"v{INDEX_VERSION}:{len(rows)}:{digest.hexdigest()[:16]}"


def build_index(*, force: bool = False) -> int:
    """Build/refresh the FTS index; returns the number of indexed skills."""
    conn = _connect()
    try:
        _ensure_schema(conn)
        sig = _registry_signature()
        row = conn.execute("SELECT value FROM meta WHERE key='signature'").fetchone()
        count = conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0]
        if not force and row is not None and row[0] == sig and count:
            return int(count)

        rows = list(load_registry())
        conn.execute("DELETE FROM skills")
        try:
            conn.execute("DELETE FROM skills_fts")
        except sqlite3.OperationalError:
            pass
        for item in rows:
            sid = str(item.get("id") or "").strip()
            if not sid:
                continue
            name = str(item.get("name") or sid)
            description = str(item.get("description") or "")
            category = str(item.get("category") or "")
            tier = str(item.get("tier") or "")
            source = str(item.get("source") or "")
            tags = " ".join(str(t) for t in (item.get("tags") or []) if t)
            allowed = " ".join(str(t) for t in (item.get("allowed_tools") or []) if t)
            conn.execute(
                "INSERT OR REPLACE INTO skills (id, name, description, category, tier, source, tags,"
                " allowed_tools, payload) VALUES (?,?,?,?,?,?,?,?,?)",
                (sid, name, description, category, tier, source, tags, allowed, json.dumps(item)),
            )
            try:
                conn.execute(
                    "INSERT INTO skills_fts (id, name, description, category, tier, tags, allowed_tools)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (sid, name, description, category, tier, tags, allowed),
                )
            except sqlite3.OperationalError:
                pass
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('signature', ?)", (sig,))
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('built_at', ?)", (str(time.time()),))
        conn.commit()
        return len(rows)
    finally:
        conn.close()


def _like_fallback(conn: sqlite3.Connection, tokens: list[str], limit: int) -> list[tuple[str, float]]:
    scored: dict[str, float] = {}
    for tok in tokens:
        pattern = f"%{tok}%"
        rows = conn.execute(
            "SELECT id, name, description FROM skills WHERE lower(name) LIKE ? OR lower(id) LIKE ?"
            " OR lower(description) LIKE ? LIMIT 50",
            (pattern, pattern, pattern),
        ).fetchall()
        for row in rows:
            sid = row["id"]
            text_name = str(row["name"] or "").lower()
            text_desc = str(row["description"] or "").lower()
            score = 0.0
            if tok in text_name:
                score += 6.0
            if tok in str(sid).lower():
                score += 4.0
            if tok in text_desc:
                score += 2.0
            scored[sid] = scored.get(sid, 0.0) + score
    return sorted(((sid, s) for sid, s in scored.items()), key=lambda kv: kv[1], reverse=True)[:limit]


def _ecc_allowed(row: dict[str, Any], query: str, include_unverified: bool) -> bool:
    origin = str(row.get("origin") or "").lower()
    is_ecc = origin == "ecc" or str(row.get("source") or "").lower() in {"ecc", "ecc_vendor"}
    if not is_ecc or include_unverified:
        return True
    proficiency = str(row.get("proficiency") or "untested").lower()
    if proficiency == "verified":
        return True
    sid = str(row.get("id") or "").lower()
    name = str(row.get("name") or sid).lower()
    q = str(query or "").lower()
    explicit = (sid and sid in q) or (name and name != sid and name in q) or sid.replace("-", " ") in q
    return bool(explicit)


def _negative_trigger_hit(row: dict[str, Any], tokens: list[str]) -> bool:
    triggers = [str(x).lower().strip() for x in (row.get("negative_triggers") or []) if str(x).strip()]
    if not triggers:
        return False
    token_set = set(tokens)
    for trigger in triggers:
        trigger_tokens = tokenize(trigger)
        if trigger_tokens and all(tok in token_set for tok in trigger_tokens):
            return True
    return False


ROUTER_ENGINES = ("keyword", "local", "hybrid", "laya")
HYBRID_KEYWORD_CONFIDENCE = 18.0
_LAYA_SCORER: Any = None


def register_laya_scorer(scorer: Any) -> None:
    """Register an optional System-1 Laya scorer callable(query, candidates, limit) -> list[dict]."""
    global _LAYA_SCORER
    _LAYA_SCORER = scorer


def _laya_hits(query: str, candidates: list[RouteHit], limit: int) -> list[dict[str, Any]]:
    """Run a fast System-1 Laya typed decision pass over top candidates; empty list on fallback."""
    if os.environ.get("DECISIONS_LAYA_ROUTER") == "0" or not candidates:
        return []
    if callable(_LAYA_SCORER):
        try:
            return list(_LAYA_SCORER(query, candidates, max(1, limit)))
        except Exception:
            return []
    try:
        import laya  # type: ignore

        router = getattr(laya, "Router", None)
        if router is None:
            return []
        questions = [
            {"id": c.id, "text": f"{c.id}: {c.description[:240]}"}
            for c in candidates[: max(limit * 3, 12)]
        ]
        preds = router().predict(query, questions)
        scored: list[dict[str, Any]] = []
        for idx, item in enumerate(preds or []):
            if isinstance(item, dict) and item.get("id"):
                scored.append({"id": str(item["id"]), "score": float(item.get("score", 0.0))})
            elif idx < len(questions) and isinstance(item, (int, float)):
                scored.append({"id": questions[idx]["id"], "score": float(item)})
        scored.sort(key=lambda x: -x["score"])
        return scored[: max(1, limit)]
    except Exception:
        return []


def router_engine(explicit: str | None = None) -> str:
    """Routing backend: explicit > DECISIONS_SKILLS_ROUTER > harness profile default (standard/full hybrid,
    minimal keyword); unknown values fall back to the profile default."""
    if explicit is not None:
        name = str(explicit).strip().lower()
        return name if name in ROUTER_ENGINES else "hybrid"
    env = (os.environ.get("DECISIONS_SKILLS_ROUTER") or "").strip().lower()
    if env:
        return env if env in ROUTER_ENGINES else "hybrid"
    try:
        from distr.core.harness.profile import profile_router

        return profile_router()
    except Exception:
        return "hybrid"


def _local_hits(query: str, limit: int) -> list[dict[str, Any]]:
    try:
        from distr.core.judgment import local_route_skills

        return list(local_route_skills(query, limit=max(1, limit)))
    except Exception:
        return []


def _row_to_hit(sid: str, score: float, why: str, row: dict[str, Any]) -> RouteHit:
    return RouteHit(
        id=sid, score=round(float(score), 3), why=why,
        name=str(row.get("name") or sid), description=str(row.get("description") or ""),
        category=str(row.get("category") or ""), tier=str(row.get("tier") or ""),
        source=str(row.get("source") or ""),
    )


def _enrich_local_hits(
    local: list[dict[str, Any]], query: str, tokens: list[str], limit: int,
    allowed_sources: Iterable[str] | None, include_unverified: bool,
) -> list[RouteHit]:
    known = registry_by_id()
    out: list[RouteHit] = []
    for entry in local:
        sid = str(entry.get("id") or "")
        row = known.get(sid.lower()) or {}
        if not row:
            continue
        if not _ecc_allowed(row, query, include_unverified):
            continue
        if allowed_sources:
            src = str(row.get("source") or "").lower()
            if not any(src.startswith(s.lower()) for s in allowed_sources):
                continue
        if _negative_trigger_hit(row, tokens):
            continue
        out.append(_row_to_hit(sid, float(entry.get("score") or 0.0) * 100.0, "local_model", row))
        if len(out) >= limit:
            break
    return out


def _rrf_merge(keyword_hits: list[RouteHit], local: list[dict[str, Any]], query: str, tokens: list[str],
               limit: int, allowed_sources: Iterable[str] | None, include_unverified: bool) -> list[RouteHit]:
    known = registry_by_id()
    scores: dict[str, float] = {}
    rows: dict[str, dict[str, Any]] = {}
    whys: dict[str, str] = {}
    for rank, hit in enumerate(keyword_hits):
        scores[hit.id] = scores.get(hit.id, 0.0) + 1.0 / (60 + rank + 1)
        rows[hit.id] = known.get(hit.id.lower()) or {}
        whys[hit.id] = "kw_rank"
    for rank, entry in enumerate(local):
        sid = str(entry.get("id") or "")
        if not sid:
            continue
        row = known.get(sid.lower()) or {}
        if not row:
            continue
        scores[sid] = scores.get(sid, 0.0) + 1.0 / (60 + rank + 1)
        rows[sid] = row
        whys[sid] = (whys.get(sid, "") + "+local_rank").lstrip("+")
    out: list[RouteHit] = []
    for sid, score in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0])):
        row = rows.get(sid) or {}
        if not _ecc_allowed(row, query, include_unverified):
            continue
        if allowed_sources:
            src = str(row.get("source") or "").lower()
            if not any(src.startswith(s.lower()) for s in allowed_sources):
                continue
        if _negative_trigger_hit(row, tokens):
            continue
        out.append(_row_to_hit(sid, score * 100.0, f"hybrid_rrf({whys.get(sid, '')})", row))
        if len(out) >= limit:
            break
    return out


def _keyword_route(query: str, tokens: list[str], *, limit: int, stack_tokens: set[str],
                   allowed_sources: Iterable[str] | None, include_unverified: bool) -> list[RouteHit]:
    try:
        build_index()
        conn = _connect()
    except Exception:
        return _route_without_index(tokens, limit=limit, stack_tokens=stack_tokens)

    try:
        hits: list[tuple[str, float]] = []
        fts_query = " OR ".join(f"{t}*" for t in tokens[:12])
        try:
            rows = conn.execute(
                "SELECT id, bm25(skills_fts, 6.0, 4.0, 1.0, 2.0, 1.5, 1.0, 1.5) AS score FROM skills_fts"
                " WHERE skills_fts MATCH ? ORDER BY score LIMIT ?",
                (fts_query, max(limit * 4, 12)),
            ).fetchall()
            hits = [(row["id"], -float(row["score"] or 0.0)) for row in rows]
        except sqlite3.OperationalError:
            hits = []
        if not hits:
            hits = _like_fallback(conn, tokens, limit=max(limit * 4, 12))

        payload_by_id: dict[str, dict[str, Any]] = {}
        if hits:
            placeholders = ",".join("?" for _ in hits)
            for row in conn.execute(
                f"SELECT id, payload FROM skills WHERE id IN ({placeholders})",
                [h[0] for h in hits],
            ).fetchall():
                try:
                    payload_by_id[row["id"]] = json.loads(row["payload"] or "{}")
                except Exception:
                    payload_by_id[row["id"]] = {}
    finally:
        conn.close()

    out: list[RouteHit] = []
    for sid, base_score in hits:
        row = payload_by_id.get(sid) or registry_by_id().get(sid.lower()) or {}
        if not _ecc_allowed(row, query, include_unverified):
            continue
        if allowed_sources:
            src = str(row.get("source") or "").lower()
            if not any(src.startswith(s.lower()) for s in allowed_sources):
                continue
        score = base_score
        why_bits: list[str] = []
        name = str(row.get("name") or sid).lower()
        description = str(row.get("description") or "").lower()
        matched = [t for t in tokens if t in name]
        if matched:
            score += 4.0
            why_bits.append("name:" + ",".join(matched[:3]))
        matched_desc = [t for t in tokens if t in description]
        if matched_desc:
            why_bits.append("desc:" + ",".join(matched_desc[:3]))
        cat = str(row.get("category") or "").lower()
        if stack_tokens and cat and cat in stack_tokens:
            score += 2.0
            why_bits.append(f"stack:{cat}")
        # id-token overlap and exact id phrase: "test-driven-development" should win
        # when the query names those words, even against a verbose rival description.
        id_tokens = [t for t in sid.lower().split("-") if t and t not in _STOPWORDS]
        id_overlap = [t for t in id_tokens if t in tokens]
        if id_overlap:
            score += 1.5 * len(id_overlap)
            if len(id_overlap) == len(id_tokens) and len(id_tokens) >= 2:
                score += 3.0
                why_bits.append("id-phrase")
            else:
                why_bits.append("id-tokens:" + ",".join(id_overlap[:3]))
        # Native/local skills outrank imported ones on near-ties (native > ECC > imported).
        source = str(row.get("source") or "").lower()
        if source == "local":
            score += 1.0
        elif source in {"ecc_vendor", "community_vendor"}:
            score += 0.5
        else:
            score += 0.2
        # Machine-readable skip conditions: any listed trigger whose tokens all occur in the
        # query demotes the skill (token-subset match, order/stopwords irrelevant).
        neg_triggers = [str(x).lower().strip() for x in (row.get("negative_triggers") or []) if str(x).strip()]
        if neg_triggers:
            q_tokens = set(tokens)
            neg_hit = False
            for trigger in neg_triggers:
                trigger_tokens = tokenize(trigger)
                if trigger_tokens and all(tok in q_tokens for tok in trigger_tokens):
                    neg_hit = True
                    break
            if neg_hit:
                why_bits.append("negative_trigger")
                continue
        # Orchestration tiers (recipe/persona/workflow) yield to atomic/hub specialists on near-ties.
        tier = str(row.get("tier") or "atomic").lower()
        factor = {"recipe": 0.85, "persona": 0.92, "workflow": 0.9}.get(tier, 1.0)
        if factor != 1.0:
            score *= factor
            why_bits.append(f"tier:{tier}×{factor}")
        if not why_bits:
            why_bits.append("text-match")
        out.append(
            RouteHit(
                id=sid,
                score=round(score, 3),
                why=" | ".join(why_bits),
                name=str(row.get("name") or sid),
                description=str(row.get("description") or ""),
                category=str(row.get("category") or ""),
                tier=str(row.get("tier") or ""),
                source=str(row.get("source") or ""),
            )
        )
    out.sort(key=lambda h: h.score, reverse=True)
    return out[:limit]




def route_skills(
    query: str,
    *,
    limit: int = 3,
    project_stack: Iterable[str] | None = None,
    allowed_sources: Iterable[str] | None = None,
    include_unverified: bool = False,
    engine: str | None = None,
) -> list[RouteHit]:
    """Return the best skills for a task query (keyword, local model, or hybrid RRF)."""
    tokens = tokenize(query)
    if not tokens:
        return []
    selected = router_engine(engine)
    stack_tokens = {str(s).strip().lower() for s in (project_stack or []) if str(s).strip()}
    if selected == "laya":
        keyword_hits = _keyword_route(query, tokens, limit=max(limit * 4, 12), stack_tokens=stack_tokens,
                                      allowed_sources=allowed_sources, include_unverified=include_unverified)
        laya_scored = _laya_hits(query, keyword_hits, limit)
        if laya_scored:
            enriched = _enrich_local_hits(laya_scored, query, tokens, limit, allowed_sources, include_unverified)
            if enriched:
                return [
                    RouteHit(
                        id=h.id, score=h.score, why="laya_system1",
                        name=h.name, description=h.description, category=h.category,
                        tier=h.tier, source=h.source,
                    )
                    for h in enriched
                ]
        return keyword_hits[:limit]
    if selected in {"local", "hybrid"}:
        local = _local_hits(query, max(limit * 3, 8))
        if selected == "local":
            if local:
                enriched = _enrich_local_hits(local, query, tokens, limit, allowed_sources, include_unverified)
                if enriched:
                    return enriched
            return _keyword_route(query, tokens, limit=limit, stack_tokens=stack_tokens,
                                  allowed_sources=allowed_sources, include_unverified=include_unverified)
        keyword_hits = _keyword_route(query, tokens, limit=max(limit * 2, 6), stack_tokens=stack_tokens,
                                      allowed_sources=allowed_sources, include_unverified=include_unverified)
        if not local:
            return keyword_hits[:limit]
        # Cascade: when keyword routing is already confident (strong top score) trust its ordering;
        # otherwise fuse both with RRF so the local model rescues noisy / degraded queries.
        if keyword_hits and keyword_hits[0].score >= HYBRID_KEYWORD_CONFIDENCE and len(keyword_hits) >= limit:
            return keyword_hits[:limit]
        merged = _rrf_merge(keyword_hits, local, query, tokens, limit, allowed_sources, include_unverified)
        return merged or keyword_hits[:limit]
    return _keyword_route(query, tokens, limit=limit, stack_tokens=stack_tokens,
                          allowed_sources=allowed_sources, include_unverified=include_unverified)


def _route_without_index(tokens: list[str], *, limit: int, stack_tokens: set[str]) -> list[RouteHit]:
    scored: list[tuple[float, RouteHit]] = []
    for row in load_registry():
        sid = str(row.get("id") or "")
        text = _row_text(row).lower()
        score = sum(1.0 for t in tokens if t in text)
        if not score:
            continue
        if stack_tokens and str(row.get("category") or "").lower() in stack_tokens:
            score += 1.0
        scored.append(
            (
                score,
                RouteHit(
                    id=sid,
                    score=float(score),
                    why="keyword",
                    name=str(row.get("name") or sid),
                    description=str(row.get("description") or ""),
                    category=str(row.get("category") or ""),
                    tier=str(row.get("tier") or ""),
                    source=str(row.get("source") or ""),
                ),
            )
        )
    scored.sort(key=lambda kv: kv[0], reverse=True)
    return [hit for _, hit in scored[:limit]]


# ------------------------------------------------------------------ instructions


def _instructions_for_group(group: str) -> str | None:
    from distr.core.mcp_server.groups import instructions_for_group

    return instructions_for_group(group)


def router_instructions() -> str:
    return (
        "# decisions-skills router\n"
        "Call `decisions_route_skills` (or the router skill) with the ticket/task text.\n"
        "Load at most 3 returned skills; never load the whole catalog.\n"
        "Call `decisions_retrieve_instructions(group)` for a tool/skill group contract when needed.\n"
        "If no skill matches, proceed with the built-in workflow and say so.\n"
    )
