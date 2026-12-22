#!/usr/bin/env python3
"""Copy Gauntlet: deterministic baseline & CI auditor for DecisionsAI copy surfaces.

Audits:
  - README.md
  - CHANGELOG.md (intro + latest release notes)
  - distr/gui/dialogs/about.py (About tab paragraphs + TTS spoken cadence)
  - VERSION (cross-surface version drift check)

Zero external dependencies (Python stdlib only).
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

AI_SLOP_WORDS = [
    "delve",
    "crucial",
    "pivotal",
    "landscape",
    "underscore",
    "underscores",
    "showcase",
    "showcases",
    "showcasing",
    "vibrant",
    "comprehensive",
    "streamlined",
    "robust",
    "leverage",
    "utilize",
    "fostering",
    "highlighting",
    "testament",
    "seamless",
    "seamlessly",
    "revolutionary",
    "cutting-edge",
    "next-generation",
    "supercharge",
    "unlock",
    "empower",
    "game-changer",
    "tapestry",
    "enduring",
    "groundbreaking",
]

NEGATIVE_PARALLELISMS = [
    r"\bnot just\b",
    r"\bnot only\b",
    r"\bnot merely\b",
    r"\bmore than just\b",
]

RETIRED_OR_STALE_TERMS = [
    r"~/\.decisionsai\b",
    r"\b14[- ]step\b",
    r"\bWorkflow Builder\b",
]

# Known domain/product/tool proper nouns that increase cold-reader cognitive load
JARGON_AND_BRAND_NOUNS = [
    "Basejump Live",
    "ANE OCR",
    "Apple Neural Engine",
    "Cutroom",
    "ECC",
    "Lepton",
    "MemPalace",
    "Omarchy",
    "Jarvis",
    "Parakeet",
    "Canary",
    "Kokoro",
    "Vosk",
    "Whisper",
    "MailShot",
    "WebRTC",
    "MCP",
    "Kanban",
    "Agile",
    "Jira",
    "Trello",
    "Ollama",
    "Antigravity",
    "Cursor",
    "Codex",
    "Claude Code",
    "Winamp",
    "Skydive",
    "Desk Dive",
    "Freefall",
    "Mermaid",
    "Hermes",
    "OpenCode",
    "Cline",
    "Warp",
    "KiloCode",
    "Kie.ai",
    "ElevenLabs",
    "Fish Audio",
    "AssemblyAI",
    "OpenRouter",
    "Groq",
    "DeepSeek",
    "Blender",
    "NLE",
    "WYSIWYG",
    "Oracle",
]


@dataclass
class Finding:
    severity: str  # "FAIL", "WARN", "INFO"
    gate: str
    message: str


@dataclass
class SurfaceReport:
    name: str
    path: str
    word_count: int
    sentence_count: int
    avg_words_per_sentence: float
    max_sentence_words: int
    first_120_jargon_count: int
    first_120_jargon_terms: list[str]
    em_en_dash_count: int
    ai_slop_hits: list[str]
    negative_parallelism_hits: int
    score: int
    findings: list[Finding] = field(default_factory=list)
    extra: dict = field(default_factory=dict)


def strip_markdown_noise(text: str) -> str:
    """Remove fenced code blocks, HTML tags, markdown links/images, and tables for prose analysis."""
    text = re.sub(r"```[\s\S]*?```", " ", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    text = re.sub(r"^\|.*\|$", " ", text, flags=re.M)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.M)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    text = re.sub(r"https?://\S+", " ", text)
    return text


def split_sentences(text: str) -> list[str]:
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        return []
    # Avoid splitting on version numbers like 2.10.5 or file extensions
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", clean)
    return [p.strip() for p in parts if len(p.strip().split()) >= 3]


def count_words(text: str) -> int:
    return len(re.findall(r"\b[\w'-]+\b", text))


def find_jargon_in_opening(text: str, word_limit: int = 120) -> list[str]:
    words = text.split()[:word_limit]
    window = " ".join(words)
    found = []
    for term in JARGON_AND_BRAND_NOUNS:
        if re.search(rf"\b{re.escape(term)}\b", window, flags=re.I):
            found.append(term)
    return sorted(set(found))


def find_ai_slop(text: str) -> list[str]:
    hits = []
    for w in AI_SLOP_WORDS:
        if re.search(rf"\b{re.escape(w)}\b", text, flags=re.I):
            hits.append(w)
    return sorted(set(hits))


def count_negative_parallelisms(text: str) -> int:
    total = 0
    for pat in NEGATIVE_PARALLELISMS:
        total += len(re.findall(pat, text, flags=re.I))
    return total


def extract_about_paragraphs(about_py: Path) -> list[str]:
    """Parse about_paragraphs_text list literal from distr/gui/dialogs/about.py."""
    source = about_py.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "about_paragraphs_text":
                    if isinstance(node.value, ast.List):
                        result = []
                        for elt in node.value.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                result.append(elt.value)
                        return result
    return []


def audit_prose(
    name: str,
    rel_path: str,
    raw_text: str,
    *,
    is_spoken: bool = False,
    jargon_budget: int = 4,
    max_sentence_budget: int = 35,
    paragraphs: list[str] | None = None,
    bullets: list[str] | None = None,
) -> SurfaceReport:
    prose = strip_markdown_noise(raw_text)
    words = count_words(prose)
    sentences = split_sentences(prose)
    sent_lengths = [count_words(s) for s in sentences] or [0]
    avg_len = round(sum(sent_lengths) / max(len(sent_lengths), 1), 1)
    max_len = max(sent_lengths)

    jargon_terms = find_jargon_in_opening(prose, word_limit=120)
    em_en = raw_text.count("\u2014") + raw_text.count("\u2013")
    slop = find_ai_slop(prose)
    neg_par = count_negative_parallelisms(prose)

    findings: list[Finding] = []
    score = 100

    # 1. Hard gate: Unicode em/en dashes
    if em_en > 0:
        findings.append(Finding("FAIL", "humanizer-dashes", f"Found {em_en} Unicode em/en dash(es)."))
        score -= min(20, em_en * 5)

    # 2. Jargon budget in opening 120 words
    if len(jargon_terms) > jargon_budget:
        excess = len(jargon_terms) - jargon_budget
        findings.append(
            Finding(
                "FAIL" if excess >= 5 else "WARN",
                "5s-jargon-budget",
                f"Opening 120 words introduce {len(jargon_terms)} product/tech nouns (budget <= {jargon_budget}): {', '.join(jargon_terms)}.",
            )
        )
        score -= min(25, excess * 3)

    # 3. Sentence length / readability
    long_sents = [n for n in sent_lengths if n > max_sentence_budget]
    if long_sents:
        findings.append(
            Finding(
                "WARN",
                "sentence-length",
                f"{len(long_sents)} sentence(s) exceed {max_sentence_budget} words (max {max_len} words; avg {avg_len}).",
            )
        )
        score -= min(15, len(long_sents) * 3)

    # 4. Paragraph walls of text
    if paragraphs:
        dense_paras = [count_words(p) for p in paragraphs if count_words(p) > 85]
        if dense_paras:
            findings.append(
                Finding(
                    "WARN",
                    "wall-of-text",
                    f"{len(dense_paras)} paragraph(s) exceed 85 words (max {max(dense_paras)} words).",
                )
            )
            score -= min(15, len(dense_paras) * 4)

    # 5. Bullet bloat (especially CHANGELOG)
    if bullets:
        bloated = [count_words(b) for b in bullets if count_words(b) > 55]
        if bloated:
            findings.append(
                Finding(
                    "FAIL" if max(bloated) > 120 else "WARN",
                    "bullet-bloat",
                    f"{len(bloated)} bullet(s) exceed 55 words (max {max(bloated)} words).",
                )
            )
            score -= min(20, len(bloated) * 4)

    # 6. AI slop vocabulary
    if slop:
        findings.append(
            Finding("WARN", "humanizer-vocab", f"AI-slop / promotional vocabulary: {', '.join(slop)}.")
        )
        score -= min(15, len(slop) * 3)

    # 7. Negative parallelisms
    if neg_par > 0:
        findings.append(
            Finding("WARN", "humanizer-parallelism", f"Found {neg_par} negative parallelism(s) ('not just...').")
        )
        score -= min(10, neg_par * 4)

    # 8. Retired / stale terms
    for pat in RETIRED_OR_STALE_TERMS:
        if re.search(pat, raw_text, flags=re.I):
            findings.append(Finding("FAIL", "stale-term", f"References retired/stale term matching `{pat}`."))
            score -= 10

    extra: dict = {}
    # 9. Spoken TTS cadence for About dialog
    if is_spoken:
        est_seconds = round((words / 155.0) * 60)
        extra["estimated_tts_seconds"] = est_seconds
        if est_seconds > 85:
            findings.append(
                Finding(
                    "FAIL",
                    "tts-duration",
                    f"About read-aloud is ~{est_seconds}s ({words} words at 155 wpm); target is 45-75s.",
                )
            )
            score -= min(20, (est_seconds - 75) // 10 * 3)
        breath_breakers = [n for n in sent_lengths if n > 28]
        if breath_breakers:
            findings.append(
                Finding(
                    "WARN",
                    "tts-breath",
                    f"{len(breath_breakers)} spoken sentence(s) exceed 28 words (hard to listen to cleanly).",
                )
            )
            score -= min(10, len(breath_breakers) * 2)

    score = max(0, min(100, score))
    return SurfaceReport(
        name=name,
        path=rel_path,
        word_count=words,
        sentence_count=len(sentences),
        avg_words_per_sentence=avg_len,
        max_sentence_words=max_len,
        first_120_jargon_count=len(jargon_terms),
        first_120_jargon_terms=jargon_terms,
        em_en_dash_count=em_en,
        ai_slop_hits=slop,
        negative_parallelism_hits=neg_par,
        score=score,
        findings=findings,
        extra=extra,
    )


def run_audit() -> dict:
    version_file = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    readme_text = (ROOT / "README.md").read_text(encoding="utf-8")
    changelog_text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    about_paras = extract_about_paragraphs(ROOT / "distr/gui/dialogs/about.py")
    about_text = "\n\n".join(about_paras)

    # Extract README intro (before "## Start with the Oracle") + full README
    readme_intro_match = re.split(r"^## Start with the Oracle", readme_text, maxsplit=1, flags=re.M)
    readme_intro = readme_intro_match[0] if readme_intro_match else readme_text[:2500]
    readme_paras = [p.strip() for p in re.split(r"\n\s*\n", strip_markdown_noise(readme_text)) if count_words(p) >= 12]

    # Extract CHANGELOG intro + top 3 releases (up to 2.9.7)
    changelog_sections = re.split(r"(?=^## \[)", changelog_text, flags=re.M)
    changelog_intro = changelog_sections[0] if changelog_sections else ""
    recent_releases = "\n".join(changelog_sections[1:4])
    recent_bullets = re.findall(r"^- (.+)$", recent_releases, flags=re.M)

    reports = [
        audit_prose(
            "README (Full)",
            "README.md",
            readme_text,
            jargon_budget=4,
            paragraphs=readme_paras,
        ),
        audit_prose(
            "About Dialog (Read-Aloud)",
            "distr/gui/dialogs/about.py",
            about_text,
            is_spoken=True,
            jargon_budget=4,
            max_sentence_budget=30,
            paragraphs=about_paras,
        ),
        audit_prose(
            "Changelog (Intro + Last 3 Releases)",
            "CHANGELOG.md",
            changelog_intro + "\n" + recent_releases,
            jargon_budget=4,
            bullets=recent_bullets,
        ),
    ]

    # Cross-surface drift checks
    drift_findings: list[Finding] = []
    readme_ver = re.search(r"Current version:\s*([0-9]+\.[0-9]+\.[0-9]+)", readme_text)
    changelog_ver = re.search(r"^## \[([0-9]+\.[0-9]+\.[0-9]+)\]", changelog_text, flags=re.M)
    r_ver = readme_ver.group(1) if readme_ver else "unknown"
    c_ver = changelog_ver.group(1) if changelog_ver else "unknown"

    if len({version_file, r_ver, c_ver}) > 1:
        drift_findings.append(
            Finding(
                "FAIL",
                "version-drift",
                f"Version mismatch across surfaces: VERSION={version_file}, README={r_ver}, CHANGELOG={c_ver}.",
            )
        )

    # Compare opening definitions across README, About, and CHANGELOG
    readme_def = re.search(r"DecisionsAI is [^\n.]+", readme_text)
    about_def = re.search(r"DecisionsAI is [^\n.]+", about_text)
    changelog_def = re.search(r"DecisionsAI is [^\n.]+", changelog_intro)
    defs = {
        "README": readme_def.group(0).strip() if readme_def else "",
        "About": about_def.group(0).strip() if about_def else "",
        "CHANGELOG": changelog_def.group(0).strip() if changelog_def else "",
    }
    if len(set(defs.values())) > 1:
        drift_findings.append(
            Finding(
                "FAIL",
                "identity-drift",
                "Three different opening definitions across README, About, and CHANGELOG.",
            )
        )

    # Check if CHANGELOG intro omits flagship features promoted in README
    for flagship in ["Basejump Live", "Cutroom", "MemPalace"]:
        if flagship in readme_intro and flagship not in changelog_intro:
            drift_findings.append(
                Finding(
                    "WARN",
                    "feature-drift",
                    f"Flagship feature '{flagship}' is promoted in README intro but missing from CHANGELOG intro.",
                )
            )

    avg_surface_score = round(sum(r.score for r in reports) / len(reports))
    drift_penalty = sum(10 if f.severity == "FAIL" else 4 for f in drift_findings)
    overall_score = max(0, avg_surface_score - drift_penalty)

    return {
        "overall_score": overall_score,
        "version_file": version_file,
        "readme_version": r_ver,
        "changelog_version": c_ver,
        "opening_definitions": defs,
        "drift_findings": [asdict(f) for f in drift_findings],
        "surfaces": [asdict(r) for r in reports],
    }


def print_markdown(result: dict) -> None:
    print(f"# Copy Gauntlet Baseline Report (Overall: {result['overall_score']}/100)\n")
    print("## Cross-Surface Drift")
    if not result["drift_findings"]:
        print("- PASS: No cross-surface drift detected.")
    else:
        for f in result["drift_findings"]:
            print(f"- [{f['severity']}] ({f['gate']}) {f['message']}")
    print("\n### Opening Definitions Compared")
    for k, v in result["opening_definitions"].items():
        print(f"- **{k}**: {v}")

    for s in result["surfaces"]:
        print(f"\n## {s['name']} (`{s['path']}`) - Score: {s['score']}/100")
        extra_str = ""
        if "estimated_tts_seconds" in s["extra"]:
            extra_str = f" | Est. TTS: ~{s['extra']['estimated_tts_seconds']}s"
        print(
            f"Words: {s['word_count']} | Sentences: {s['sentence_count']} "
            f"(avg {s['avg_words_per_sentence']}w, max {s['max_sentence_words']}w) | "
            f"Opening 120w jargon: {s['first_120_jargon_count']}{extra_str}"
        )
        if not s["findings"]:
            print("- PASS: All gates clean.")
        else:
            for f in s["findings"]:
                print(f"- [{f['severity']}] ({f['gate']}) {f['message']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Copy Gauntlet audit on DecisionsAI copy surfaces.")
    parser.add_argument("--json", action="store_true", help="Output JSON instead of Markdown.")
    args = parser.parse_args()
    result = run_audit()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print_markdown(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
