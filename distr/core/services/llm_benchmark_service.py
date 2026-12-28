from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

import requests

from distr.core.paths import MODELS_DIR


logger = logging.getLogger(__name__)

TERMINAL_BENCH_URL = "https://www.tbench.ai/leaderboard/terminal-bench/2.1"
ARTIFICIAL_ANALYSIS_URL = "https://artificialanalysis.ai/leaderboards/models"
KILO_URL = "https://kilo.ai/leaderboard"
ONYX_URL = "https://onyx.app/llm-leaderboard"
SWEBENCH_URL = "https://www.swebench.com/"
OPENWEBUI_URL = "https://openwebui.com/leaderboard"
OPEN_LLM_LEADERBOARD_URL = "https://huggingface.co/spaces/open-llm-leaderboard/open_llm_leaderboard#/"

BENCHMARK_CACHE_PATH = os.path.join(MODELS_DIR, "llm_benchmark_cache.json")
BENCHMARK_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60

_refresh_running = False
_refresh_lock = threading.Lock()


def normalize_model_key(value: str | None) -> str:
    raw = (value or "").strip().lower()
    if not raw:
        return ""
    raw = raw.split("/")[-1]
    raw = re.sub(r"\bclaude\s+([0-9.]+)\s+(fable|opus|sonnet|haiku)\b", r"claude \2 \1", raw)
    raw = re.sub(r"\bgpt\s+([0-9.]+)\s+(mini|nano|pro|codex|flash)\b", r"gpt \2 \1", raw)
    raw = re.sub(r"\([^)]*\)", " ", raw)
    raw = raw.replace("_", " ").replace("-", " ")
    raw = re.sub(r"\b(with|fallback|adaptive|reasoning|max|xhigh|high|medium|effort|api|model|preview|latest)\b", " ", raw)
    raw = re.sub(r"[^a-z0-9]+", " ", raw)
    return re.sub(r"\s+", " ", raw).strip()


class _HTMLTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[dict[str, Any]]]] = []
        self._table: list[list[dict[str, Any]]] | None = None
        self._row: list[dict[str, Any]] | None = None
        self._cell: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        if tag == "table":
            self._table = []
            return
        if tag == "tr" and self._table is not None:
            self._row = []
            return
        if tag in {"td", "th"} and self._row is not None:
            self._cell = {"text_parts": [], "hrefs": []}
            return
        if self._cell is None:
            return
        if tag == "a" and attr_map.get("href"):
            self._cell["hrefs"].append(attr_map["href"])
        if attr_map.get("aria-label"):
            self._cell["text_parts"].append(attr_map["aria-label"])
        if tag == "img" and attr_map.get("alt"):
            self._cell["text_parts"].append(attr_map["alt"])

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._cell is not None and self._row is not None:
            text = " ".join(" ".join(self._cell.get("text_parts") or []).split())
            hrefs = [href for href in self._cell.get("hrefs") or [] if href]
            self._row.append({"text": text, "hrefs": hrefs})
            self._cell = None
            return
        if tag == "tr" and self._row is not None and self._table is not None:
            if self._row:
                self._table.append(self._row)
            self._row = None
            return
        if tag == "table" and self._table is not None:
            self.tables.append(self._table)
            self._table = None

    def handle_data(self, data: str) -> None:
        if self._cell is None:
            return
        text = " ".join(data.split())
        if text:
            self._cell["text_parts"].append(text)


def _http_get(url: str) -> str:
    response = requests.get(
        url,
        timeout=30,
        headers={"User-Agent": "Mozilla/5.0 DecisionsAI benchmark fetcher"},
    )
    response.raise_for_status()
    return response.text


def _parse_money(value: str | None) -> float | None:
    text = (value or "").strip().replace(",", "")
    if not text or text in {"--", "N/A", "n/a"}:
        return None
    match = re.search(r"-?\$?([0-9]+(?:\.[0-9]+)?)", text)
    return float(match.group(1)) if match else None


def _parse_percent(value: str | None) -> float | None:
    text = (value or "").strip().replace(",", "")
    if not text or text in {"--", "N/A", "n/a"}:
        return None
    match = re.search(r"(-?[0-9]+(?:\.[0-9]+)?)", text)
    return float(match.group(1)) if match else None


def _parse_float(value: str | None) -> float | None:
    text = (value or "").strip().replace(",", "")
    if not text or text in {"--", "N/A", "n/a"}:
        return None
    match = re.search(r"(-?[0-9]+(?:\.[0-9]+)?)", text)
    return float(match.group(1)) if match else None


def _parse_context_tokens(value: str | None) -> int | None:
    text = (value or "").strip().upper().replace(",", "")
    if not text or text in {"--", "N/A"}:
        return None
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([KMB]?)", text)
    if not match:
        return None
    number = float(match.group(1))
    suffix = match.group(2)
    multiplier = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}.get(suffix, 1)
    return int(number * multiplier)


def _format_source_timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _best_metric(rows: list[dict[str, Any]], metric_key: str) -> Any:
    for row in rows:
        metrics = row.get("metrics") or {}
        value = metrics.get(metric_key)
        if value not in (None, "", [], {}):
            return value
    return None


def _source_metric(
    *,
    source_id: str,
    source_label: str,
    source_url: str,
    detail_url: str | None,
    model_name: str,
    provider: str,
    rank: int | None,
    performance_raw: float | None,
    value_raw: float | None,
    metrics: dict[str, Any],
) -> dict[str, Any]:
    return {
        "source_id": source_id,
        "source_label": source_label,
        "source_url": source_url,
        "detail_url": detail_url or source_url,
        "model_name": model_name,
        "provider": provider,
        "rank": rank,
        "performance_raw": performance_raw,
        "value_raw": value_raw,
        "metrics": {k: v for k, v in metrics.items() if v not in (None, "", [], {})},
        "updated_at": _format_source_timestamp(),
    }


def parse_terminal_bench_entries(html: str) -> list[dict[str, Any]]:
    markers = ['\\"rows\\":[', '\\"entries\\":[', '"rows":[', '"entries":[']
    text = html or ""
    start = -1
    marker = ""
    for candidate in markers:
        start = text.find(candidate)
        if start >= 0:
            marker = candidate
            break
    if start < 0:
        raise ValueError("Terminal-Bench entries payload not found")
    idx = start + len(marker) - 1
    depth = 0
    end = -1
    while idx < len(text):
        char = text[idx]
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                end = idx + 1
                break
        idx += 1
    if end < 0:
        raise ValueError("Terminal-Bench entries payload was incomplete")
    encoded = text[start + len(marker) - 1:end]
    decoded = bytes(encoded, "utf-8").decode("unicode_escape")
    entries = json.loads(decoded)
    if not isinstance(entries, list):
        raise ValueError("Terminal-Bench entries payload was not a list")
    return entries


def _entry_model_label(entry: dict[str, Any]) -> str:
    model = entry.get("model")
    if isinstance(model, list) and model:
        return str(model[0]).strip()
    model_names = entry.get("modelNames")
    if isinstance(model_names, list) and model_names:
        return str(model_names[0]).strip()
    metadata = entry.get("metadata")
    if isinstance(metadata, dict):
        model_display = metadata.get("model_display")
        if isinstance(model_display, dict) and model_display.get("label"):
            return str(model_display.get("label")).strip()
    return ""


def _entry_accuracy_percent(entry: dict[str, Any]) -> float:
    metrics = entry.get("metrics")
    if isinstance(metrics, dict) and metrics.get("accuracy") is not None:
        return float(metrics.get("accuracy") or 0.0)
    raw = entry.get("accuracy")
    if raw is None:
        return 0.0
    value = float(raw or 0.0)
    return value * 100.0 if value <= 1.0 else value


def _dedupe_repeated_tail(value: str) -> str:
    words = value.split()
    if len(words) % 2 == 0 and words[: len(words) // 2] == words[len(words) // 2 :]:
        return " ".join(words[: len(words) // 2])
    return value


def aggregate_terminal_bench_models(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for entry in entries:
        model_name = _entry_model_label(entry)
        key = normalize_model_key(model_name)
        if not key:
            continue
        accuracy = _entry_accuracy_percent(entry)
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        model_org = metadata.get("model_org") if isinstance(metadata.get("model_org"), dict) else {}
        provider = ((entry.get("modelProviders") or [""])[0] if isinstance(entry.get("modelProviders"), list) else "") or str(model_org.get("label") or "")
        organization = ((entry.get("modelOrganization") or [""])[0] if isinstance(entry.get("modelOrganization"), list) else "") or str(model_org.get("label") or "")
        row = grouped.setdefault(
            key,
            {
                "key": key,
                "model_name": model_name,
                "provider": provider,
                "organization": organization,
                "best_accuracy": 0.0,
                "average_accuracy": 0.0,
                "latest_date": "",
                "submission_count": 0,
                "verified_submission_count": 0,
            },
        )
        row["submission_count"] += 1
        row["average_accuracy"] += accuracy
        row["best_accuracy"] = max(row["best_accuracy"], accuracy)
        row["latest_date"] = max(row["latest_date"], str(entry.get("date") or metadata.get("date") or ""))
        if bool(entry.get("verified")):
            row["verified_submission_count"] += 1

    rows = []
    for row in sorted(grouped.values(), key=lambda item: (item["best_accuracy"], item["submission_count"]), reverse=True):
        submission_count = max(int(row["submission_count"]), 1)
        rows.append(
            {
                **row,
                "best_accuracy": round(float(row["best_accuracy"]), 1),
                "average_accuracy": round(float(row["average_accuracy"]) / submission_count, 1),
                "submission_count": submission_count,
                "verified_submission_count": int(row["verified_submission_count"] or 0),
            }
        )
    return rows


def _parse_table_rows(html: str) -> list[list[dict[str, Any]]]:
    parser = _HTMLTableParser()
    parser.feed(html)
    if not parser.tables:
        return []
    return max(parser.tables, key=len)


def _fetch_terminal_bench_rows() -> list[dict[str, Any]]:
    entries = parse_terminal_bench_entries(_http_get(TERMINAL_BENCH_URL))
    rows = []
    for index, row in enumerate(aggregate_terminal_bench_models(entries), start=1):
        performance = round(float(row["best_accuracy"]), 1)
        rows.append(
            _source_metric(
                source_id="terminal_bench",
                source_label="Terminal-Bench 2.1",
                source_url=TERMINAL_BENCH_URL,
                detail_url=TERMINAL_BENCH_URL,
                model_name=str(row["model_name"] or row["key"]),
                provider=str(row.get("provider") or ""),
                rank=index,
                performance_raw=performance,
                value_raw=(performance / max(int(row["submission_count"]), 1)) if performance else None,
                metrics={
                    "best_accuracy": performance,
                    "average_accuracy": row["average_accuracy"],
                    "submission_count": int(row["submission_count"]),
                    "verified_submission_count": int(row["verified_submission_count"] or 0),
                    "latest_date": row.get("latest_date") or "",
                },
            )
        )
    return rows


_AA_CREATOR_PREFIXES = (
    "Anthropic",
    "OpenAI",
    "Google",
    "DeepSeek",
    "Meta",
    "Mistral",
    "xAI",
    "Alibaba",
    "Qwen",
    "NVIDIA",
    "Cohere",
    "MiniMax",
    "Moonshot",
    "Zhipu",
    "GLM",
    "Amazon",
    "Microsoft",
    "Perplexity",
    "Xiaomi",
    "ByteDance",
)


def _split_leading_provider(value: str) -> tuple[str, str]:
    text = (value or "").strip()
    for prov in sorted(_AA_CREATOR_PREFIXES, key=len, reverse=True):
        prefix = f"{prov} "
        if text.lower().startswith(prefix.lower()):
            return text[len(prefix):].strip(), prov
    return text, ""


def _fetch_artificial_analysis_rows() -> list[dict[str, Any]]:
    rows = _parse_table_rows(_http_get(ARTIFICIAL_ANALYSIS_URL))
    if len(rows) < 3:
        return []
    subheaders = [cell["text"].strip().lower() for cell in rows[1]]
    data_rows = rows[2:]

    def _find_col(*needles: str) -> int | None:
        for idx, hdr in enumerate(subheaders):
            for needle in needles:
                if needle in hdr:
                    return idx
        return None

    col_model = _find_col("model") if _find_col("model") is not None else 0
    col_intel = _find_col("intelligence")
    col_cost_task = _find_col("cost per task")
    col_blended = _find_col("blended", "price", "usd/1m")
    if col_blended == col_cost_task:
        col_blended = None
    col_time_task = _find_col("time per task")
    col_speed = _find_col("tokens/s", "output speed", "tok/s")
    col_latency = _find_col("first answer", "first chunk", "latency", "ttft")
    col_ctx = _find_col("context")
    col_creator = _find_col("creator", "provider")

    parsed = []
    for index, row in enumerate(data_rows, start=1):
        if len(row) < 5 or col_model >= len(row):
            continue
        raw_model = row[col_model]["text"]
        if not raw_model:
            continue
        provider = ""
        if col_creator is not None and col_creator < len(row):
            provider = " ".join(dict.fromkeys((row[col_creator]["text"] or "").split()))
        model_name, lead_prov = _split_leading_provider(raw_model)
        if not provider and lead_prov:
            provider = lead_prov
        elif not model_name:
            model_name = raw_model

        def _cell_text(col_idx: int | None) -> str:
            if col_idx is None or col_idx >= len(row):
                return ""
            return row[col_idx]["text"] or ""

        intelligence = _parse_float(_cell_text(col_intel))
        blended_price = _parse_money(_cell_text(col_blended))
        cost_per_task = _parse_money(_cell_text(col_cost_task))
        speed_tps = _parse_float(_cell_text(col_speed))
        time_per_task_min = _parse_float(_cell_text(col_time_task))
        latency_s = _parse_float(_cell_text(col_latency))
        ctx_label = _cell_text(col_ctx)
        detail_url = None
        if row[-1].get("hrefs"):
            detail_url = urljoin(ARTIFICIAL_ANALYSIS_URL, row[-1]["hrefs"][0])

        cost_denom = blended_price if (blended_price and blended_price > 0) else (cost_per_task if (cost_per_task and cost_per_task > 0) else None)
        parsed.append(
            _source_metric(
                source_id="artificial_analysis",
                source_label="Artificial Analysis",
                source_url=ARTIFICIAL_ANALYSIS_URL,
                detail_url=detail_url,
                model_name=model_name,
                provider=provider,
                rank=index,
                performance_raw=intelligence,
                value_raw=(intelligence / cost_denom) if intelligence and cost_denom else None,
                metrics={
                    "context_window": _parse_context_tokens(ctx_label),
                    "context_window_label": ctx_label,
                    "creator": provider,
                    "intelligence_index": intelligence,
                    "blended_price_per_1m": blended_price,
                    "cost_per_task_usd": cost_per_task,
                    "output_speed_tps": speed_tps,
                    "time_per_task_min": time_per_task_min,
                    "latency_first_chunk_s": latency_s,
                },
            )
        )
    return parsed


def _extract_kilo_points(html: str) -> list[dict[str, Any]]:
    marker = '\\"points\\":['
    start = html.find(marker)
    if start < 0:
        return []
    bracket = html.find("[", start + len(marker) - 1)
    if bracket < 0:
        return []
    depth = 0
    end = -1
    for idx in range(bracket, len(html)):
        ch = html[idx]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                end = idx + 1
                break
    if end < 0:
        return []
    encoded = html[bracket:end]
    try:
        decoded = bytes(encoded, "utf-8").decode("unicode_escape")
        points = json.loads(decoded)
    except Exception:
        return []
    return points if isinstance(points, list) else []


def _kilo_rows_from_points(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for point in points:
        if not isinstance(point, dict):
            continue
        raw_name = str(point.get("name") or "").strip()
        provider = ""
        model_name = raw_name
        if ": " in raw_name:
            provider, model_name = raw_name.split(": ", 1)
        model_name = re.sub(r"\s*\(\$+[^)]*\)\s*$", "", model_name).strip()
        provider = provider.strip() or str(point.get("provider") or "").strip().title()
        evaluation = point.get("eval") if isinstance(point.get("eval"), dict) else {}
        completion = point.get("completionPercentage")
        completion = round(float(completion), 1) if isinstance(completion, (int, float)) else _parse_percent(str(completion or ""))
        cost_per_attempt = evaluation.get("averageAttemptCostUsd")
        cost_per_attempt = round(float(cost_per_attempt), 2) if isinstance(cost_per_attempt, (int, float)) else None
        input_price = point.get("inputPricePerMillion")
        output_price = point.get("outputPricePerMillion")
        parsed.append(
            _source_metric(
                source_id="kilo",
                source_label="Kilo",
                source_url=KILO_URL,
                detail_url=urljoin(KILO_URL, f"/models/{point.get('slug')}") if point.get("slug") else KILO_URL,
                model_name=model_name,
                provider=provider,
                rank=int(point.get("rank") or 0) or None,
                performance_raw=completion,
                value_raw=(completion / cost_per_attempt) if completion and cost_per_attempt else None,
                metrics={
                    "completion_percent": completion,
                    "cost_per_attempt_usd": cost_per_attempt,
                    "input_price_per_1m": input_price if isinstance(input_price, (int, float)) else None,
                    "output_price_per_1m": output_price if isinstance(output_price, (int, float)) else None,
                    "latest_date": str(point.get("updatedAt") or ""),
                },
            )
        )
    return parsed


def _fetch_kilo_rows() -> list[dict[str, Any]]:
    html = _http_get(KILO_URL)
    embedded = _extract_kilo_points(html)
    if embedded:
        rows = _kilo_rows_from_points(embedded)
        if rows:
            return rows
    parser = _HTMLTableParser()
    parser.feed(html)
    target_table: list[list[dict[str, Any]]] = []
    for table in parser.tables:
        if table and [cell["text"] for cell in table[0]] == ["Rank", "Model", "Completion", "Cost per attempt"]:
            target_table = table
            break
    if len(target_table) < 2:
        return []
    parsed = []
    for row in target_table[1:]:
        if len(row) < 4:
            continue
        rank = int(_parse_float(row[0]["text"]) or 0) or None
        raw_model = row[1]["text"]
        provider = ""
        model_name = raw_model
        if ":" in raw_model:
            left, right = raw_model.split(":", 1)
            cleaned_prov = re.sub(r"\s+logo\b", "", left, flags=re.I).strip()
            provider = " ".join(dict.fromkeys(cleaned_prov.split()))
            model_name = _dedupe_repeated_tail(right.strip())
        detail_url = row[1]["hrefs"][0] if row[1].get("hrefs") else None
        completion = _parse_percent(row[2]["text"])
        cost_per_attempt = _parse_money(row[3]["text"])
        parsed.append(
            _source_metric(
                source_id="kilo",
                source_label="Kilo",
                source_url=KILO_URL,
                detail_url=urljoin(KILO_URL, detail_url) if detail_url else KILO_URL,
                model_name=model_name,
                provider=provider,
                rank=rank,
                performance_raw=completion,
                value_raw=(completion / cost_per_attempt) if completion and cost_per_attempt else None,
                metrics={
                    "completion_percent": completion,
                    "cost_per_attempt_usd": cost_per_attempt,
                },
            )
        )
    return parsed


_KNOWN_PROVIDERS = [
    "Anthropic",
    "OpenAI",
    "Google",
    "Google DeepMind",
    "DeepSeek",
    "Meta",
    "Mistral",
    "xAI",
    "Moonshot",
    "MiniMax",
    "Alibaba",
    "Qwen",
    "NVIDIA",
    "Cohere",
]


def _split_model_provider(value: str) -> tuple[str, str]:
    text = re.sub(r"\s*\(\$\$*\)\s*", " ", (value or "")).strip()
    text = re.sub(r"\s+", " ", text)
    for provider in sorted(_KNOWN_PROVIDERS, key=len, reverse=True):
        suffix = f" {provider}"
        if text.endswith(suffix):
            return text[: -len(suffix)].strip(), provider
    return text, ""


def _fetch_onyx_rows() -> list[dict[str, Any]]:
    rows = _parse_table_rows(_http_get(ONYX_URL))
    if len(rows) < 2:
        return []
    headers = [cell["text"] for cell in rows[0]]
    data_rows = rows[1:]
    parsed = []
    total_rows = len(data_rows)
    benchmark_columns = {
        "MMLU-Pro",
        "GPQA Diamond",
        "IFEval",
        "Chatbot Arena",
        "SWE-bench Verified",
        "HumanEval",
        "LiveCodeBench",
    }
    for index, row in enumerate(data_rows, start=1):
        if len(row) != len(headers):
            continue
        row_map = {headers[i]: row[i] for i in range(len(headers))}
        model_name, provider = _split_model_provider(row_map["Model"]["text"])
        rank_score = 100.0 if total_rows <= 1 else round(100.0 * (1.0 - ((index - 1) / (total_rows - 1))), 1)
        input_price = _parse_money(row_map.get("Input $/1M", {}).get("text"))
        output_price = _parse_money(row_map.get("Output $/1M", {}).get("text"))
        benchmark_metrics = {
            key: _parse_float(row_map.get(key, {}).get("text"))
            for key in benchmark_columns
        }
        parsed.append(
            _source_metric(
                source_id="onyx",
                source_label="Onyx",
                source_url=ONYX_URL,
                detail_url=ONYX_URL,
                model_name=model_name,
                provider=provider,
                rank=index,
                performance_raw=rank_score,
                value_raw=(rank_score / (input_price + output_price)) if rank_score and input_price and output_price else None,
                metrics={
                    "params": row_map.get("Params", {}).get("text") or "",
                    "context_window": _parse_context_tokens(row_map.get("Context", {}).get("text")),
                    "context_window_label": row_map.get("Context", {}).get("text") or "",
                    "input_price_per_1m": input_price,
                    "output_price_per_1m": output_price,
                    **{k: v for k, v in benchmark_metrics.items() if v is not None},
                },
            )
        )
    return parsed


def _normalize_scores(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    performance_values = [float(row["performance_raw"]) for row in rows if row.get("performance_raw") is not None]
    value_values = [float(row["value_raw"]) for row in rows if row.get("value_raw") is not None and math.isfinite(float(row["value_raw"]))]
    max_perf = max(performance_values) if performance_values else None
    max_value = max(value_values) if value_values else None
    for row in rows:
        performance_raw = row.get("performance_raw")
        value_raw = row.get("value_raw")
        row["performance_score"] = round((float(performance_raw) / max_perf) * 100.0, 1) if max_perf and performance_raw is not None else None
        row["value_score"] = round((float(value_raw) / max_value) * 100.0, 1) if max_value and value_raw is not None and math.isfinite(float(value_raw)) else None
    return rows


def _merge_rows(source_rows: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for rows in source_rows.values():
        for row in rows:
            key = normalize_model_key(row.get("model_name"))
            if not key:
                continue
            merged = grouped.setdefault(
                key,
                {
                    "id": key,
                    "model_name": row.get("model_name") or key,
                    "provider": row.get("provider") or "",
                    "sources": [],
                },
            )
            if not merged.get("provider") and row.get("provider"):
                merged["provider"] = row["provider"]
            if len(str(row.get("model_name") or "")) > len(str(merged.get("model_name") or "")):
                merged["model_name"] = row.get("model_name") or merged["model_name"]
            merged["sources"].append(row)
    merged_rows = []
    for merged in grouped.values():
        source_items = merged["sources"]
        performance_scores = [float(item["performance_score"]) for item in source_items if item.get("performance_score") is not None]
        value_scores = [float(item["value_score"]) for item in source_items if item.get("value_score") is not None]
        inp_price = _best_metric(source_items, "input_price_per_1m")
        out_price = _best_metric(source_items, "output_price_per_1m")
        blended_price = _best_metric(source_items, "blended_price_per_1m")
        if blended_price is None and isinstance(inp_price, (int, float)) and isinstance(out_price, (int, float)):
            blended_price = round((3.0 * float(inp_price) + float(out_price)) / 4.0, 4)
        elif blended_price is None and isinstance(inp_price, (int, float)):
            blended_price = round(float(inp_price), 4)
        cost_per_attempt = _best_metric(source_items, "cost_per_attempt_usd")
        cost_per_task = _best_metric(source_items, "cost_per_task_usd")
        metrics = {
            "context_window": max([v for v in (_best_metric(source_items, "context_window"),) if isinstance(v, int)], default=None),
            "context_window_label": _best_metric(source_items, "context_window_label"),
            "blended_price_per_1m": blended_price,
            "input_price_per_1m": inp_price,
            "output_price_per_1m": out_price,
            "output_speed_tps": _best_metric(source_items, "output_speed_tps"),
            "latency_first_chunk_s": _best_metric(source_items, "latency_first_chunk_s"),
            "end_to_end_response_s": _best_metric(source_items, "end_to_end_response_s"),
            "time_per_task_min": _best_metric(source_items, "time_per_task_min"),
            "cost_per_attempt_usd": cost_per_attempt if cost_per_attempt is not None else cost_per_task,
            "cost_per_task_usd": cost_per_task,
            "completion_percent": _best_metric(source_items, "completion_percent"),
            "intelligence_index": _best_metric(source_items, "intelligence_index"),
            "swe_bench_verified": _best_metric(source_items, "SWE-bench Verified"),
            "chatbot_arena": _best_metric(source_items, "Chatbot Arena"),
            "gpqa_diamond": _best_metric(source_items, "GPQA Diamond"),
            "livecodebench": _best_metric(source_items, "LiveCodeBench"),
            "mmlu_pro": _best_metric(source_items, "MMLU-Pro"),
            "ifeval": _best_metric(source_items, "IFEval"),
            "humaneval": _best_metric(source_items, "HumanEval"),
        }
        last_dates = [
            str(item.get("metrics", {}).get("latest_date") or "")
            for item in source_items
            if item.get("metrics", {}).get("latest_date")
        ]
        merged_rows.append(
            {
                "id": merged["id"],
                "label": merged["model_name"],
                "model_name": merged["model_name"],
                "provider": merged.get("provider") or "",
                "performance_score": round(sum(performance_scores) / len(performance_scores), 1) if performance_scores else None,
                "value_score": round(sum(value_scores) / len(value_scores), 1) if value_scores else None,
                "source_count": len(source_items),
                "last_benchmark_date": max(last_dates) if last_dates else "",
                "metrics": {k: v for k, v in metrics.items() if v not in (None, "", [], {})},
                "sources": [
                    {
                        "id": item["source_id"],
                        "label": item["source_label"],
                        "url": item["source_url"],
                        "detail_url": item.get("detail_url") or item["source_url"],
                        "rank": item.get("rank"),
                        "performance_score": item.get("performance_score"),
                        "value_score": item.get("value_score"),
                        "metrics": item.get("metrics") or {},
                        "updated_at": item.get("updated_at") or "",
                    }
                    for item in source_items
                ],
            }
        )
    merged_rows.sort(
        key=lambda row: (
            float(row.get("performance_score") or 0.0),
            float(row.get("value_score") or 0.0),
            int(row.get("source_count") or 0),
        ),
        reverse=True,
    )
    return merged_rows


def _fetch_swebench_rows() -> list[dict[str, Any]]:
    import html as _html

    page = _http_get(SWEBENCH_URL)
    match = re.search(r'<script[^>]*id="leaderboard-data"[^>]*>(.*?)</script>', page, re.S)
    if not match:
        return []
    data = json.loads(_html.unescape(match.group(1)))
    if not isinstance(data, list):
        return []
    verified = next((c for c in data if isinstance(c, dict) and str(c.get("name", "")).lower() == "verified"), None)
    if not verified:
        return []
    best: dict[str, dict[str, Any]] = {}
    for entry in verified.get("results") or []:
        if not isinstance(entry, dict):
            continue
        resolved = entry.get("resolved")
        if not isinstance(resolved, (int, float)):
            continue
        display = str(entry.get("model_display") or entry.get("name") or "").strip()
        if not display:
            continue
        key = normalize_model_key(display)
        if not key:
            continue
        current = best.get(key)
        if current is None or float(resolved) > float(current.get("resolved") or 0):
            best[key] = {
                "model_name": display,
                "provider": str(entry.get("model_org") or "").strip(),
                "resolved": float(resolved),
                "date": str(entry.get("date") or ""),
            }
    ordered = sorted(best.values(), key=lambda item: float(item["resolved"]), reverse=True)
    rows = []
    for index, item in enumerate(ordered, start=1):
        rows.append(
            _source_metric(
                source_id="swebench",
                source_label="SWE-bench Verified",
                source_url=SWEBENCH_URL,
                detail_url=SWEBENCH_URL,
                model_name=item["model_name"],
                provider=item["provider"],
                rank=index,
                performance_raw=item["resolved"],
                value_raw=item["resolved"],
                metrics={
                    "SWE-bench Verified": item["resolved"],
                    "latest_date": item["date"],
                },
            )
        )
    return rows


def _fetch_all_sources() -> dict[str, Any]:
    source_results: dict[str, list[dict[str, Any]]] = {}
    source_status: dict[str, dict[str, Any]] = {}
    sources = {
        "terminal_bench": ("Terminal-Bench 2.1", TERMINAL_BENCH_URL, _fetch_terminal_bench_rows),
        "artificial_analysis": ("Artificial Analysis", ARTIFICIAL_ANALYSIS_URL, _fetch_artificial_analysis_rows),
        "kilo": ("Kilo", KILO_URL, _fetch_kilo_rows),
        "onyx": ("Onyx", ONYX_URL, _fetch_onyx_rows),
        "swebench": ("SWE-bench Verified", SWEBENCH_URL, _fetch_swebench_rows),
    }
    for source_id, (label, url, fetcher) in sources.items():
        try:
            rows = _normalize_scores(fetcher())
            source_results[source_id] = rows
            source_status[source_id] = {"label": label, "url": url, "row_count": len(rows), "status": "ok"}
        except Exception as exc:
            logger.warning("Failed to fetch benchmark source %s: %s", source_id, exc)
            source_results[source_id] = []
            source_status[source_id] = {"label": label, "url": url, "row_count": 0, "status": "error", "error": str(exc)}
    source_status["openwebui"] = {"label": "Open WebUI", "url": OPENWEBUI_URL, "row_count": 0, "status": "reference_only"}
    source_status["open_llm_leaderboard"] = {"label": "Open LLM Leaderboard", "url": OPEN_LLM_LEADERBOARD_URL, "row_count": 0, "status": "reference_only"}
    return {
        "version": 2,
        "timestamp": time.time(),
        "last_updated": _format_source_timestamp(),
        "leaderboard": _merge_rows(source_results),
        "sources": source_status,
    }


def _read_benchmark_cache() -> dict[str, Any] | None:
    try:
        with open(BENCHMARK_CACHE_PATH, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.debug("Failed to read benchmark cache: %s", exc)
        return None
    if not isinstance(payload, dict):
        return None
    if not isinstance(payload.get("leaderboard"), list):
        return None
    return payload


def _write_benchmark_cache(payload: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(BENCHMARK_CACHE_PATH), exist_ok=True)
    temp_path = f"{BENCHMARK_CACHE_PATH}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(temp_path, BENCHMARK_CACHE_PATH)


def is_benchmark_cache_stale(payload: dict[str, Any] | None = None) -> bool:
    cache = payload if isinstance(payload, dict) else _read_benchmark_cache()
    if not cache:
        return True
    timestamp = cache.get("timestamp")
    if not isinstance(timestamp, (int, float)):
        return True
    return (time.time() - float(timestamp)) >= BENCHMARK_CACHE_TTL_SECONDS


def refresh_benchmark_cache() -> None:
    global _refresh_running
    with _refresh_lock:
        if _refresh_running:
            return
        _refresh_running = True
    try:
        payload = _fetch_all_sources()
        _write_benchmark_cache(payload)
    finally:
        with _refresh_lock:
            _refresh_running = False


def trigger_benchmark_refresh(force: bool = False) -> bool:
    cache = _read_benchmark_cache()
    if not force and cache and not is_benchmark_cache_stale(cache):
        return False
    with _refresh_lock:
        global _refresh_running
        if _refresh_running:
            return False
        _refresh_running = True

    def _run() -> None:
        global _refresh_running
        try:
            payload = _fetch_all_sources()
            _write_benchmark_cache(payload)
        except Exception as exc:
            logger.warning("Benchmark refresh failed: %s", exc)
        finally:
            with _refresh_lock:
                _refresh_running = False

    threading.Thread(target=_run, daemon=True, name="llm-benchmark-refresh").start()
    return True


def load_benchmark_index(force_refresh: bool = False, allow_sync_fill: bool = True) -> dict[str, Any]:
    if force_refresh:
        refresh_benchmark_cache()
    cache = _read_benchmark_cache()
    if cache:
        return cache
    if not allow_sync_fill:
        return {
            "version": 2,
            "timestamp": 0,
            "last_updated": "",
            "leaderboard": [],
            "sources": {},
        }
    payload = _fetch_all_sources()
    try:
        _write_benchmark_cache(payload)
    except Exception as exc:
        logger.debug("Failed to write benchmark cache: %s", exc)
    return payload


def load_terminal_bench_leaderboard(force_refresh: bool = False) -> list[dict[str, Any]]:
    data = load_benchmark_index(force_refresh=force_refresh)
    return [row for row in (data.get("leaderboard") or []) if any(source.get("id") == "terminal_bench" for source in row.get("sources") or [])]


def _infer_use_case(llm_type: str, model_name: str, provider: str) -> str:
    llm_type = (llm_type or "").strip().lower()
    label = f"{model_name} {provider}".lower()
    if llm_type in {"coding", "workflow", "computer_use"}:
        if "codex" in label or "coder" in label or "code" in label:
            return "Best for coding agents, implementation, and tool-driven workflows."
        if "opus" in label or "sonnet" in label:
            return "Best for longer planning-heavy coding work with tools."
        if "flash" in label or "mini" in label or "fast" in label:
            return "Best for lower-cost workflow runs and fast coding iterations."
        return "Best for coding, workflow automation, and terminal-style agent tasks."
    if llm_type == "video":
        return "Best for video generation and prompt iteration."
    if llm_type == "image":
        return "Best for image generation and visual prompt refinement."
    if llm_type == "vision":
        return "Best for multimodal reasoning and image-aware review."
    return "Best for general conversation, tool use, and agent workflows."


def _value_score(row: dict[str, Any]) -> float | None:
    raw = row.get("value_score")
    return round(float(raw), 1) if raw is not None else None


def _profile_from_row(row: dict[str, Any], *, llm_type: str, requested_provider: str = "") -> dict[str, Any]:
    model_name = str(row.get("model_name") or row.get("label") or row.get("id") or "").strip()
    provider = str(row.get("provider") or requested_provider or "").strip().lower()
    metrics = row.get("metrics") or {}
    return {
        "id": str(row.get("id") or normalize_model_key(model_name)),
        "label": model_name,
        "provider": provider,
        "organization": "",
        "performance_score": round(float(row.get("performance_score")), 1) if row.get("performance_score") is not None else None,
        "value_score": _value_score(row),
        "summary": _infer_use_case(llm_type, model_name, provider),
        "best_use_case": _infer_use_case(llm_type, model_name, provider),
        "latest_date": row.get("last_benchmark_date") or "",
        "submission_count": int(row.get("source_count") or 0),
        "verified_submission_count": 0,
        "agents": [],
        "benchmark": {
            "source": "multi-source",
            "sources": [source.get("id") for source in (row.get("sources") or [])],
        },
        "metrics": metrics,
        "sources": row.get("sources") or [],
    }


def _fallback_profile(model: str, provider: str, llm_type: str) -> dict[str, Any]:
    label = (model or "Selected model").strip()
    provider_value = (provider or "").strip().lower()
    return {
        "id": normalize_model_key(label) or label.lower(),
        "label": label,
        "provider": provider_value,
        "organization": "",
        "performance_score": None,
        "value_score": None,
        "summary": _infer_use_case(llm_type, label, provider_value),
        "best_use_case": _infer_use_case(llm_type, label, provider_value),
        "latest_date": "",
        "submission_count": 0,
        "verified_submission_count": 0,
        "agents": [],
        "benchmark": {"source": "multi-source", "sources": []},
        "metrics": {},
        "sources": [],
    }


def find_benchmark_row(model: str, provider: str = "", force_refresh: bool = False, allow_sync_fill: bool = False) -> dict[str, Any] | None:
    data = load_benchmark_index(force_refresh=force_refresh, allow_sync_fill=allow_sync_fill)
    rows = data.get("leaderboard") or []
    target = normalize_model_key(model)
    provider_key = (provider or "").strip().lower()
    if not target:
        return None
    for row in rows:
        row_key = str(row.get("id") or "")
        row_provider = str(row.get("provider") or "").strip().lower()
        if row_key == target and (not provider_key or not row_provider or row_provider == provider_key):
            return row
    for row in rows:
        row_key = str(row.get("id") or "")
        if target and (target in row_key or row_key in target):
            return row
    return None


METRIC_GLOSSARY: dict[str, dict[str, str]] = {
    "performance_score": {
        "label": "Quality",
        "short": "Composite 0-100 independent benchmark score",
        "detail": "Weighted blend of Artificial Analysis Intelligence Index, Kilo coding completion, Onyx, and Terminal-Bench leaderboards.",
    },
    "value_score": {
        "label": "Value",
        "short": "Quality per dollar (higher = better efficiency)",
        "detail": "Rewards high independent quality scores at lower blended token or per-task cost.",
    },
    "completion_percent": {
        "label": "Kilo %",
        "short": "Real coding task completion rate (Kilo Leaderboard)",
        "detail": "Percentage of real-world multi-file coding tasks completed end-to-end on the Kilo Leaderboard.",
    },
    "swe_bench_verified": {
        "label": "SWE-bench",
        "short": "Real GitHub issue resolution rate (%)",
        "detail": "Percentage of verified real-world software engineering pull requests solved autonomously.",
    },
    "chatbot_arena": {
        "label": "Arena Elo",
        "short": "Human preference Elo rating (Chatbot Arena)",
        "detail": "Blind head-to-head human preference rating for general instruction, writing, and conversation.",
    },
    "gpqa_diamond": {
        "label": "GPQA",
        "short": "Graduate-level science & reasoning accuracy (%)",
        "detail": "Hard multi-step reasoning benchmark testing PhD-level problem solving without easy lookup.",
    },
    "livecodebench": {
        "label": "LiveCode",
        "short": "Contamination-free coding benchmark (%)",
        "detail": "Fresh algorithmic and code-generation tasks published after model training cutoffs.",
    },
    "mmlu_pro": {
        "label": "MMLU-Pro",
        "short": "Broad knowledge & reasoning accuracy (%)",
        "detail": "10-choice multi-domain exam covering STEM, law, business, and general knowledge.",
    },
    "ifeval": {
        "label": "IFEval",
        "short": "Strict instruction-following accuracy (%)",
        "detail": "Measures how faithfully a model obeys formatting, length, and constraint instructions.",
    },
    "intelligence_index": {
        "label": "AA Index",
        "short": "Artificial Analysis Intelligence Index",
        "detail": "Independent reasoning, coding, and math composite published by Artificial Analysis.",
    },
    "blended_price_per_1m": {
        "label": "Blended $/1M",
        "short": "3:1 input/output blended USD per 1M tokens",
        "detail": "Standard 3:1 input-to-output weighted price per million tokens for apples-to-apples cost comparison.",
    },
    "cost_per_attempt_usd": {
        "label": "Cost / Task",
        "short": "Average USD cost per full benchmark task",
        "detail": "Total dollar cost across all reasoning and tool tokens needed to finish one complex task.",
    },
    "output_speed_tps": {
        "label": "Speed (t/s)",
        "short": "Median output tokens per second",
        "detail": "Higher tokens/second means faster interactive replies and shorter tool-call waits.",
    },
    "latency_first_chunk_s": {
        "label": "First Token (s)",
        "short": "Seconds until first answer token (lower = faster)",
        "detail": "Time-to-first-answer-token on Artificial Analysis; lower feels snappier for chat and Computer Use.",
    },
    "time_per_task_min": {
        "label": "Task Time (m)",
        "short": "Minutes to complete a full benchmark task (lower = faster)",
        "detail": "End-to-end wall-clock minutes on Artificial Analysis benchmark tasks, including thinking time.",
    },
    "context_window": {
        "label": "Context",
        "short": "Maximum prompt + output token window",
        "detail": "Larger context windows hold more files, conversation history, and tool output before compacting.",
    },
}

_PROVIDER_DISPLAY_NAMES: dict[str, str] = {
    "openrouter": "OpenRouter",
    "kilocode": "Kilo",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Google Gemini",
    "groq": "Groq",
    "nvidia": "NVIDIA",
    "ollama": "Ollama (Local)",
    "deepseek": "DeepSeek",
}


def _extract_catalog_price_per_1m(row: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    """Extract (input_per_1m, output_per_1m, blended_per_1m) from a cached catalog model dict."""
    pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}

    def _to_per_1m(val: Any) -> float | None:
        if val is None or val == "":
            return None
        try:
            num = float(val)
        except (TypeError, ValueError):
            return None
        if num < 0:
            return None
        # OpenRouter/Kilo raw API pricing is per-token (e.g. 0.0000015 -> $1.50/1M)
        if 0 < num < 0.01:
            return round(num * 1_000_000.0, 4)
        return round(num, 4)

    inp = _to_per_1m(pricing.get("input_per_1m") if pricing.get("input_per_1m") is not None else pricing.get("prompt"))
    out = _to_per_1m(pricing.get("output_per_1m") if pricing.get("output_per_1m") is not None else pricing.get("completion"))
    blended = _to_per_1m(pricing.get("blended_per_1m"))
    if blended is None and inp is not None and out is not None:
        blended = round((3.0 * inp + out) / 4.0, 4)
    elif blended is None and inp is not None:
        blended = inp
    return inp, out, blended


def build_cross_provider_pricing(model_query: str) -> list[dict[str, Any]]:
    """Compare cached catalog pricing for the same model across all providers (e.g. OpenRouter vs Kilo vs direct)."""
    target_key = normalize_model_key(model_query)
    if not target_key:
        return []
    try:
        from distr.core.services.model_catalog_cache import MODEL_CATALOG_CACHE_DIR
    except Exception:
        return []
    cache_dir = MODEL_CATALOG_CACHE_DIR
    if not os.path.isdir(cache_dir):
        return []

    quotes: list[dict[str, Any]] = []
    seen_providers: set[str] = set()
    for fname in sorted(os.listdir(cache_dir)):
        if not fname.endswith(".json"):
            continue
        provider_slug = fname[:-5].lower()
        if provider_slug in {"pixazo_image", "pixazo_video", "kie_image", "kie_video"}:
            continue
        fpath = os.path.join(cache_dir, fname)
        try:
            with open(fpath, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except Exception:
            continue
        rows = payload.get("models") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
        best_match = None
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("id") or row.get("name") or "").strip()
            rkey = normalize_model_key(mid)
            if not rkey:
                continue
            if rkey == target_key:
                best_match = row
                break
            if best_match is None and (target_key in rkey or rkey in target_key):
                best_match = row
        if not best_match or provider_slug in seen_providers:
            continue
        seen_providers.add(provider_slug)
        inp, out, blended = _extract_catalog_price_per_1m(best_match)
        is_free = (provider_slug == "ollama") or (blended == 0.0) or (":free" in str(best_match.get("id") or "").lower())
        if is_free:
            inp = 0.0 if inp is None else inp
            out = 0.0 if out is None else out
            blended = 0.0 if blended is None else blended
        quotes.append({
            "provider": provider_slug,
            "provider_label": _PROVIDER_DISPLAY_NAMES.get(provider_slug, provider_slug.title()),
            "model_id": str(best_match.get("id") or best_match.get("name") or ""),
            "input_per_1m": inp,
            "output_per_1m": out,
            "blended_per_1m": blended,
            "is_free": bool(is_free),
        })

    paid_blended = [q["blended_per_1m"] for q in quotes if isinstance(q.get("blended_per_1m"), (int, float)) and q["blended_per_1m"] > 0]
    cheapest_paid = min(paid_blended) if paid_blended else None
    for q in quotes:
        b = q.get("blended_per_1m")
        if q.get("is_free"):
            q["delta_label"] = "Free"
            q["markup_pct"] = -100.0
        elif isinstance(b, (int, float)) and cheapest_paid and cheapest_paid > 0:
            pct = round(((b - cheapest_paid) / cheapest_paid) * 100.0, 1)
            q["markup_pct"] = pct
            q["delta_label"] = "Cheapest paid" if abs(pct) < 0.5 else f"+{pct:.0f}% vs cheapest"
        else:
            q["markup_pct"] = None
            q["delta_label"] = "Price unlisted"

    quotes.sort(key=lambda q: (0 if q.get("is_free") else 1, q.get("blended_per_1m") if isinstance(q.get("blended_per_1m"), (int, float)) else 999999.0))
    return quotes


def _is_vision_capable_name(label: str) -> bool:
    low = (label or "").lower()
    if any(tok in low for tok in ("claude", "gpt-4o", "gpt-5", "gpt-6", "gemini", "qwen3-vl", "qwen2.5-vl", "llama 4", "llama-4", "pixtral", "grok-4", "grok 4", "astra", "fable")):
        return True
    return False


def build_use_case_recommendations(leaderboard: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build real, metric-backed model recommendations per Decisions AI use case."""
    rows = leaderboard or []

    def _fmt_pick(row: dict[str, Any], badge: str, metric_note: str) -> dict[str, Any]:
        return {
            "id": row.get("id") or "",
            "label": row.get("label") or row.get("model_name") or "",
            "provider": row.get("provider") or "",
            "badge": badge,
            "metric": metric_note,
            "comparable": True,
        }

    # 1. Conversational & General Instruction (Arena Elo + Quality + IFEval)
    conv_pool = sorted(
        [r for r in rows if (r.get("metrics") or {}).get("chatbot_arena") or r.get("performance_score")],
        key=lambda r: (
            1 if (r.get("metrics") or {}).get("chatbot_arena") else 0,
            float((r.get("metrics") or {}).get("chatbot_arena") or 0),
            float(r.get("performance_score") or 0),
        ),
        reverse=True,
    )
    conv_picks = []
    for idx, r in enumerate(conv_pool[:3]):
        m = r.get("metrics") or {}
        parts = []
        if m.get("chatbot_arena"):
            parts.append(f"Arena {int(round(float(m['chatbot_arena'])))} Elo")
        if r.get("performance_score") is not None:
            parts.append(f"Quality {r['performance_score']}")
        if m.get("blended_price_per_1m") is not None:
            parts.append(f"${float(m['blended_price_per_1m']):.2f}/1M")
        conv_picks.append(_fmt_pick(r, ["Top overall", "Runner-up", "Strong alternative"][idx], " · ".join(parts) or "Top ranked"))

    # 2. Coding & Development Agents (Kilo % + SWE-bench + LiveCodeBench)
    code_pool = sorted(
        [r for r in rows if (r.get("metrics") or {}).get("completion_percent") or (r.get("metrics") or {}).get("swe_bench_verified")],
        key=lambda r: (
            float((r.get("metrics") or {}).get("completion_percent") or 0) * 1.15
            + float((r.get("metrics") or {}).get("swe_bench_verified") or 0)
            + float((r.get("metrics") or {}).get("livecodebench") or 0) * 0.3
        ),
        reverse=True,
    )
    code_picks = []
    for idx, r in enumerate(code_pool[:3]):
        m = r.get("metrics") or {}
        parts = []
        if m.get("completion_percent") is not None:
            parts.append(f"Kilo {float(m['completion_percent']):.1f}%")
        if m.get("swe_bench_verified") is not None:
            parts.append(f"SWE-bench {float(m['swe_bench_verified']):.1f}%")
        if m.get("cost_per_attempt_usd") is not None:
            parts.append(f"${float(m['cost_per_attempt_usd']):.2f}/task")
        code_picks.append(_fmt_pick(r, ["Top coder", "High reliability", "Strong coder"][idx], " · ".join(parts) or "Top coding benchmark"))

    # 3. Computer Use (Vision-capable + high quality + responsive)
    cu_pool = sorted(
        [r for r in rows if _is_vision_capable_name(str(r.get("label") or "")) and (r.get("performance_score") or 0) > 0],
        key=lambda r: (
            float(r.get("performance_score") or 0)
            + (12.0 if "claude" in str(r.get("label") or "").lower() else 0.0)
            + (6.0 if "sonnet" in str(r.get("label") or "").lower() else 0.0)
            - (min(float((r.get("metrics") or {}).get("latency_first_chunk_s") or 10.0), 120.0) * 0.15)
        ),
        reverse=True,
    )
    cu_picks = []
    for idx, r in enumerate(cu_pool[:3]):
        m = r.get("metrics") or {}
        parts = []
        if r.get("performance_score") is not None:
            parts.append(f"Quality {r['performance_score']}")
        if m.get("latency_first_chunk_s") is not None:
            parts.append(f"{float(m['latency_first_chunk_s']):.1f}s first token")
        if m.get("blended_price_per_1m") is not None:
            parts.append(f"${float(m['blended_price_per_1m']):.2f}/1M")
        cu_picks.append(_fmt_pick(r, ["Recommended", "Fast vision UI", "High accuracy"][idx], " · ".join(parts) or "Vision-capable"))

    # 4. Vision & Multimodal Review (Vision-capable + GPQA + Quality)
    vis_pool = sorted(
        [r for r in rows if _is_vision_capable_name(str(r.get("label") or ""))],
        key=lambda r: (
            float((r.get("metrics") or {}).get("gpqa_diamond") or 0) * 0.6
            + float(r.get("performance_score") or 0)
        ),
        reverse=True,
    )
    vis_picks = []
    for idx, r in enumerate(vis_pool[:3]):
        m = r.get("metrics") or {}
        parts = []
        if r.get("performance_score") is not None:
            parts.append(f"Quality {r['performance_score']}")
        if m.get("gpqa_diamond") is not None:
            parts.append(f"GPQA {float(m['gpqa_diamond']):.1f}%")
        if m.get("context_window_label"):
            parts.append(f"{m['context_window_label']} ctx")
        vis_picks.append(_fmt_pick(r, ["Best reasoning", "Large context", "Balanced"][idx], " · ".join(parts) or "Multimodal"))

    # 5. Fast & Low-Cost Workhorse (High Value + Low Cost/Latency)
    budget_pool = sorted(
        [
            r for r in rows
            if (r.get("value_score") or 0) > 0
            or ((r.get("metrics") or {}).get("blended_price_per_1m") is not None and float((r.get("metrics") or {}).get("blended_price_per_1m")) <= 2.5)
        ],
        key=lambda r: (
            float(r.get("value_score") or 0) * 1.2
            + float(r.get("performance_score") or 0) * 0.4
            - (min(float((r.get("metrics") or {}).get("latency_first_chunk_s") or 5.0), 60.0) * 0.25)
        ),
        reverse=True,
    )
    budget_picks = []
    for idx, r in enumerate(budget_pool[:3]):
        m = r.get("metrics") or {}
        parts = []
        if r.get("value_score") is not None:
            parts.append(f"Value {r['value_score']}")
        if m.get("blended_price_per_1m") is not None:
            parts.append(f"${float(m['blended_price_per_1m']):.2f}/1M")
        elif m.get("cost_per_attempt_usd") is not None:
            parts.append(f"${float(m['cost_per_attempt_usd']):.2f}/task")
        if m.get("latency_first_chunk_s") is not None:
            parts.append(f"{float(m['latency_first_chunk_s']):.1f}s TTFT")
        budget_picks.append(_fmt_pick(r, ["Best value", "Fast workhorse", "Low cost"][idx], " · ".join(parts) or "High value"))

    return [
        {
            "id": "conversational",
            "title": "Conversational & General Instruction",
            "subtitle": "Ranked by human preference (Chatbot Arena Elo), instruction following, and overall quality.",
            "picks": conv_picks,
        },
        {
            "id": "coding",
            "title": "Coding & Development Agents",
            "subtitle": "Ranked by Kilo multi-file task completion, SWE-bench Verified, and LiveCodeBench.",
            "picks": code_picks,
        },
        {
            "id": "computer_use",
            "title": "Computer Use (Screen & UI Control)",
            "subtitle": "Vision-capable models for screenshot fallback; Decisions AI uses the macOS accessibility tree first at zero cost.",
            "picks": cu_picks,
        },
        {
            "id": "vision",
            "title": "Vision & Multimodal Review",
            "subtitle": "Best for inspecting screenshots, PDFs, diagrams, and UI layouts.",
            "picks": vis_picks,
        },
        {
            "id": "budget",
            "title": "Fast & Low-Cost Workhorse",
            "subtitle": "Best quality-per-dollar and low first-token wait for high-volume tasks and background agents.",
            "picks": budget_picks,
        },
        {
            "id": "stt",
            "title": "Speech-to-Text (STT)",
            "subtitle": "Real transcription engines built into Decisions AI (Settings -> LLMs -> Speech to Text).",
            "picks": [
                {"id": "parakeet-v3-onnx", "label": "Parakeet v3 (Local ONNX)", "provider": "local", "badge": "Recommended", "metric": "Free · Private · Streaming local ONNX", "comparable": False},
                {"id": "faster-whisper", "label": "Faster-Whisper (Local)", "provider": "local", "badge": "Multilingual", "metric": "Free · Offline 90+ languages", "comparable": False},
                {"id": "whisper-cloud", "label": "Groq / OpenAI Whisper", "provider": "groq", "badge": "Cloud fallback", "metric": "Fast cloud API · Requires vendor key", "comparable": False},
            ],
        },
        {
            "id": "tts",
            "title": "Text-to-Speech (TTS)",
            "subtitle": "Voice synthesis engines built into Decisions AI (Settings -> General & Audio).",
            "picks": [
                {"id": "kokoro-local", "label": "Kokoro (Local Neural TTS)", "provider": "local", "badge": "Recommended", "metric": "Free · Private · Instant local playback", "comparable": False},
                {"id": "elevenlabs", "label": "ElevenLabs (Cloud)", "provider": "elevenlabs", "badge": "Best voices", "metric": "Expressive & cloned voices · Per-char billing", "comparable": False},
                {"id": "openai-tts", "label": "OpenAI TTS (Cloud)", "provider": "openai", "badge": "Simple cloud", "metric": "Consistent neural voices · Low API cost", "comparable": False},
            ],
        },
        {
            "id": "media",
            "title": "Image & Video Generation",
            "subtitle": "Dynamic media providers wired directly into Decisions AI's Image & Video tools.",
            "picks": [
                {"id": "kie-media", "label": "Kie.ai (44 Image + 39 Video)", "provider": "kie", "badge": "Widest catalog", "metric": "Seedance, Kling, Veo, Flux, Nano Banana via 1 key", "comparable": False},
                {"id": "openai-image", "label": "OpenAI (gpt-image-1)", "provider": "openai", "badge": "Text in images", "metric": "Strong typography & prompt adherence", "comparable": False},
                {"id": "pixazo-media", "label": "Pixazo & OpenRouter", "provider": "pixazo", "badge": "Curated / Multi", "metric": "Pixazo Flux/Kling/Veo or OpenRouter image models", "comparable": False},
            ],
        },
    ]


_MEDIA_LEADERBOARD_CATALOG: dict[str, list[dict[str, Any]]] = {
    "video": [
        {"id": "kie:veo-3-1:veo3_fast", "label": "Veo 3.1 Fast (Kie.ai)", "provider": "Kie.ai", "quality": 92, "reliability": 94, "cost_usd": 0.30, "latency_s": 42, "tier": "Best Value Aggregator", "best_for": "Best overall quality-to-price 8s 720p video with first/last frame control."},
        {"id": "kie:kling-4.0/flash-reference-to-video:720p", "label": "Kling 4.0 Flash Ref-to-Video (Kie.ai)", "provider": "Kie.ai", "quality": 90, "reliability": 91, "cost_usd": 0.565, "latency_s": 55, "tier": "Best Value Aggregator", "best_for": "Multi-reference storyboard & pre-vis conditioned 10s video."},
        {"id": "kie:veo-3-1:veo3_lite", "label": "Veo 3.1 Lite (Kie.ai)", "provider": "Kie.ai", "quality": 85, "reliability": 93, "cost_usd": 0.15, "latency_s": 28, "tier": "Best Value Aggregator", "best_for": "Fastest, lowest-cost 8s video drafts on the Pareto frontier."},
        {"id": "pixazo:seedance-2-5-flash/text-to-video", "label": "Seedance 2.5 Flash (Pixazo)", "provider": "Pixazo", "quality": 84, "reliability": 90, "cost_usd": 0.282, "latency_s": 24, "tier": "Best Value Aggregator", "best_for": "Fast 4s-8s clips and first/last-frame interpolation via Pixazo."},
        {"id": "kie:kling-2.6/text-to-video", "label": "Kling 2.6 (Kie.ai)", "provider": "Kie.ai", "quality": 87, "reliability": 92, "cost_usd": 0.315, "latency_s": 48, "tier": "Best Value Aggregator", "best_for": "Smooth 5s-10s motion and custom avatar animations."},
        {"id": "kie:wan/2-7-videoedit:720p", "label": "Wan 2.7 VideoEdit 720p (Kie.ai)", "provider": "Kie.ai", "quality": 88, "reliability": 89, "cost_usd": 0.80, "latency_s": 65, "tier": "Best Value Aggregator", "best_for": "Frame-locked Blender pre-vis restyling with character reference."},
        {"id": "fal:veo-3-fast", "label": "Veo 3 Fast (fal.ai)", "provider": "fal.ai", "quality": 91, "reliability": 92, "cost_usd": 0.40, "latency_s": 36, "tier": "Aggregator", "best_for": "Fast Veo 3 video with native audio via fal.ai."},
        {"id": "kling:kling-v2-6", "label": "Kling v2.6 (Direct)", "provider": "Kling AI", "quality": 87, "reliability": 90, "cost_usd": 0.45, "latency_s": 50, "tier": "Direct Cloud", "best_for": "Direct Kling account access for motion control and avatar clips."},
        {"id": "higgsfield:dop-turbo", "label": "Higgsfield DoP Turbo (Direct)", "provider": "Higgsfield", "quality": 93, "reliability": 88, "cost_usd": 1.25, "latency_s": 70, "tier": "Premium / High Cost", "best_for": "Cinematic camera-controlled shots (expensive; prefer Kie.ai/Pixazo for drafts)."},
    ],
    "image": [
        {"id": "kie:nano-banana-pro", "label": "Nano Banana Pro (Kie.ai)", "provider": "Kie.ai", "quality": 94, "reliability": 95, "cost_usd": 0.04, "latency_s": 6, "tier": "Best Value Aggregator", "best_for": "Top-tier storyboard keyframes, avatars, and reference-consistent edits."},
        {"id": "pixazo:gpt-image-2", "label": "GPT Image 2 (Pixazo)", "provider": "Pixazo", "quality": 93, "reliability": 94, "cost_usd": 0.05, "latency_s": 8, "tier": "Best Value Aggregator", "best_for": "Sharp typography, UI mockups, and instruction-following imagery."},
        {"id": "pixazo:flux-pro", "label": "Flux Pro (Pixazo)", "provider": "Pixazo", "quality": 90, "reliability": 93, "cost_usd": 0.04, "latency_s": 5, "tier": "Best Value Aggregator", "best_for": "Photorealistic hero assets and marketing visuals."},
        {"id": "pixazo:nano-banana-2", "label": "Nano Banana 2 (Pixazo)", "provider": "Pixazo", "quality": 91, "reliability": 92, "cost_usd": 0.035, "latency_s": 5.5, "tier": "Best Value Aggregator", "best_for": "Fast, cost-effective concept art and character sheets."},
        {"id": "pixazo:sdxl-turbo", "label": "SDXL Turbo (Pixazo)", "provider": "Pixazo", "quality": 78, "reliability": 90, "cost_usd": 0.008, "latency_s": 1.8, "tier": "Best Value Aggregator", "best_for": "Ultra-fast low-cost visual iterations and placeholders."},
        {"id": "pixazo:sdxl-base", "label": "SDXL Base 1.0 Free (Pixazo)", "provider": "Pixazo", "quality": 76, "reliability": 88, "cost_usd": 0.001, "latency_s": 3.5, "tier": "Free Tier", "best_for": "Zero-cost image drafts via Pixazo free tier."},
        {"id": "openai:gpt-image-1", "label": "OpenAI GPT Image / Astra", "provider": "OpenAI", "quality": 95, "reliability": 95, "cost_usd": 0.08, "latency_s": 10, "tier": "Direct Cloud", "best_for": "Direct OpenAI image and custom avatar generation."},
        {"id": "gemini:imagen-3", "label": "Google Imagen 3", "provider": "Google Gemini", "quality": 90, "reliability": 92, "cost_usd": 0.04, "latency_s": 6.5, "tier": "Direct Cloud", "best_for": "Clean editorial photography and product imagery."},
    ],
    "music": [
        {"id": "kie:suno-v4-5", "label": "Suno v4.5 Music (Kie.ai)", "provider": "Kie.ai", "quality": 94, "reliability": 93, "cost_usd": 0.06, "latency_s": 18, "tier": "Best Value Aggregator", "best_for": "Best value full songs and instrumental soundtracks on the Pareto frontier."},
        {"id": "pixazo:music-gen", "label": "Pixazo Music Generation", "provider": "Pixazo", "quality": 86, "reliability": 91, "cost_usd": 0.04, "latency_s": 14, "tier": "Best Value Aggregator", "best_for": "Low-cost background music beds and loops for Cutroom and apps."},
        {"id": "gemini:lyria-002", "label": "Google Lyria 2 (Music)", "provider": "Google Gemini", "quality": 90, "reliability": 92, "cost_usd": 0.06, "latency_s": 12, "tier": "Direct Cloud", "best_for": "Clean 30s instrumental scores via your Google Gemini key."},
        {"id": "suno:chirp-v4-5", "label": "Suno Direct API (Premium)", "provider": "Suno", "quality": 94, "reliability": 92, "cost_usd": 0.15, "latency_s": 20, "tier": "Premium / High Cost", "best_for": "Direct Suno BYOK access (more expensive than running Suno via Kie.ai)."},
        {"id": "kie:elevenlabs-sfx", "label": "ElevenLabs SFX v2 (Kie.ai)", "provider": "Kie.ai", "quality": 92, "reliability": 95, "cost_usd": 0.015, "latency_s": 4, "tier": "Best Value Aggregator", "best_for": "Best value foley, risers, UI clicks, and cinematic sound effects."},
        {"id": "elevenlabs:sound-effects-v2", "label": "ElevenLabs SFX v2 (Direct)", "provider": "ElevenLabs", "quality": 92, "reliability": 96, "cost_usd": 0.03, "latency_s": 3.5, "tier": "Direct Cloud", "best_for": "Direct ElevenLabs /v1/sound-generation endpoint."},
        {"id": "fal:stable-audio", "label": "Stable Audio SFX (fal.ai)", "provider": "fal.ai", "quality": 85, "reliability": 91, "cost_usd": 0.02, "latency_s": 5, "tier": "Aggregator", "best_for": "Fast ambient soundscapes and short instrumental stems."},
        {"id": "assemblyai:assemblyai-tts-1-1", "label": "AssemblyAI TTS-1.1 (Voiceover)", "provider": "AssemblyAI", "quality": 91, "reliability": 96, "cost_usd": 0.002, "latency_s": 0.06, "tier": "Direct Cloud", "best_for": "60ms first-audio voiceovers in 25 languages with voice cloning."},
        {"id": "local:ffmpeg-sfx", "label": "Local FFmpeg Procedural SFX (Free)", "provider": "Local", "quality": 65, "reliability": 99, "cost_usd": 0.001, "latency_s": 0.3, "tier": "Free Local", "best_for": "Zero-cost offline UI clicks, chimes, and ambient beds."},
        {"id": "local:kokoro-tts", "label": "Local Kokoro Voiceover (Free)", "provider": "Local", "quality": 82, "reliability": 98, "cost_usd": 0.001, "latency_s": 0.8, "tier": "Free Local", "best_for": "Zero-cost offline narration and voiceovers."},
    ],
}


def _build_media_leaderboard_rows(category: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    specs = _MEDIA_LEADERBOARD_CATALOG.get(category) or []
    rows: list[dict[str, Any]] = []
    for item in specs:
        cost = float(item["cost_usd"])
        quality = float(item["quality"])
        # Value score balances quality against log cost so cheap high-quality aggregators rank high
        val_score = round(min(99.0, max(10.0, quality - (math.log10(max(cost, 0.001) * 100.0) * 8.0))), 1)
        rows.append({
            "id": item["id"],
            "model_id": item["id"],
            "label": item["label"],
            "model_label": item["label"],
            "provider": item["provider"],
            "provider_label": item["provider"],
            "performance_score": quality,
            "value_score": val_score,
            "submission_count": 1,
            "best_use_case": item["best_for"],
            "summary": item["best_for"],
            "sources": [{"id": "supply_chain", "label": item["tier"]}],
            "metrics": {
                "intelligence_index": quality,
                "completion_percent": float(item["reliability"]),
                "swe_bench_verified": None,
                "chatbot_arena": None,
                "gpqa_diamond": None,
                "blended_price_per_1m": cost,
                "cost_per_attempt_usd": cost,
                "latency_first_chunk_s": float(item["latency_s"]),
                "output_speed_tps": round(100.0 / max(0.05, float(item["latency_s"])), 1),
                "context_window": None,
            },
        })
    best_overall = sorted(rows, key=lambda r: r["performance_score"], reverse=True)[:3]
    best_value = sorted(rows, key=lambda r: r["value_score"], reverse=True)[:3]
    fastest = sorted(rows, key=lambda r: r["metrics"]["latency_first_chunk_s"])[:3]
    cat_title = {"video": "Video Generation", "image": "Image Generation", "music": "Music, SFX & Voiceover"}.get(category, category.title())
    use_cases = [
        {"id": f"{category}_top", "title": f"Top Quality {cat_title}", "subtitle": "Highest visual/audio fidelity across providers.", "models": best_overall},
        {"id": f"{category}_value", "title": f"Best Value {cat_title}", "subtitle": "Strongest quality per dollar (aggregators & free tiers).", "models": best_value},
        {"id": f"{category}_fast", "title": f"Fastest {cat_title}", "subtitle": "Shortest generation turnaround for rapid iteration.", "models": fastest},
    ]
    return rows, use_cases


def build_llm_benchmark_payload(
    *,
    llm_type: str,
    provider: str,
    model: str,
    compare_model: str = "",
    compare_provider: str = "",
    sort: str = "performance",
    limit: int = 60,
    category: str = "",
) -> dict[str, Any]:
    cat_norm = str(category or "").strip().lower()
    if not cat_norm:
        lt = str(llm_type or "").strip().lower()
        if lt in {"video", "image", "music", "sound", "tool_calling", "coding"}:
            cat_norm = "music" if lt == "sound" else lt
        else:
            cat_norm = "all"
    elif cat_norm == "sound":
        cat_norm = "music"

    if cat_norm in {"video", "image", "music"}:
        media_rows, media_use_cases = _build_media_leaderboard_rows(cat_norm)
        sort_norm = str(sort or "performance").strip().lower()
        if sort_norm == "value":
            media_rows.sort(key=lambda r: (r["value_score"], r["performance_score"]), reverse=True)
        elif sort_norm == "price":
            media_rows.sort(key=lambda r: float((r.get("metrics") or {}).get("cost_per_attempt_usd") or 999999.0))
        elif sort_norm == "latency":
            media_rows.sort(key=lambda r: float((r.get("metrics") or {}).get("latency_first_chunk_s") or 999999.0))
        elif sort_norm == "completion":
            media_rows.sort(key=lambda r: float((r.get("metrics") or {}).get("completion_percent") or 0.0), reverse=True)
        else:
            media_rows.sort(key=lambda r: (r["performance_score"], r["value_score"]), reverse=True)
        selected = next((r for r in media_rows if model and (r["id"] == model or model.lower() in r["label"].lower())), media_rows[0] if media_rows else _fallback_profile(model, provider, llm_type))
        comparison = next((r for r in media_rows if compare_model and (r["id"] == compare_model or compare_model.lower() in r["label"].lower())), media_rows[1] if len(media_rows) > 1 else selected)
        return {
            "type": llm_type,
            "category": cat_norm,
            "is_media_category": True,
            "sort": sort_norm,
            "selected_model": selected,
            "comparison_model": comparison,
            "leaderboard": media_rows[: max(int(limit or 60), 1)],
            "use_cases": media_use_cases,
            "glossary": METRIC_GLOSSARY,
            "source": {"id": "decisions_media_supply_chain", "label": "DecisionsAI Media Supply Chain Benchmarks", "url": ""},
            "sources": {},
            "last_updated": time.strftime("%Y-%m-%d"),
            "refreshing": False,
            "cache_missing": False,
            "cache_stale": False,
        }
    cache = _read_benchmark_cache()
    cache_missing = not cache or not isinstance(cache.get("leaderboard"), list)
    stale = is_benchmark_cache_stale(cache)
    refresh_started = False
    if cache_missing or stale:
        refresh_started = trigger_benchmark_refresh(force=True)
    if cache and isinstance(cache.get("leaderboard"), list):
        data = cache
    elif cache_missing:
        data = {
            "leaderboard": [],
            "sources": {},
            "last_updated": "",
        }
    else:
        data = load_benchmark_index(allow_sync_fill=False)
    rows = data.get("leaderboard") or []
    selected_row = find_benchmark_row(model, provider, allow_sync_fill=False) if model else None
    selected = _profile_from_row(selected_row, llm_type=llm_type, requested_provider=provider) if selected_row else _fallback_profile(model, provider, llm_type)
    comparison_row = find_benchmark_row(compare_model, compare_provider, allow_sync_fill=False) if compare_model else (rows[1] if len(rows) > 1 else None)
    comparison = _profile_from_row(comparison_row, llm_type=llm_type, requested_provider=compare_provider) if comparison_row else _fallback_profile(compare_model or "Comparison model", compare_provider, llm_type)

    sort_norm = str(sort or "performance").strip().lower()
    valid_sorts = {"performance", "value", "price", "speed", "latency", "completion", "swe_bench", "arena", "gpqa", "context"}
    if sort_norm not in valid_sorts:
        sort_norm = "performance"

    leaderboard = [_profile_from_row(row, llm_type=llm_type) for row in rows]
    if cat_norm == "tool_calling":
        tool_rows = [
            r for r in leaderboard
            if ((r.get("metrics") or {}).get("completion_percent") is not None)
            or ((r.get("metrics") or {}).get("swe_bench_verified") is not None)
            or float(r.get("performance_score") or 0.0) >= 65.0
        ]
        if tool_rows:
            leaderboard = tool_rows
        if sort_norm == "performance":
            leaderboard.sort(
                key=lambda r: (
                    float((r.get("metrics") or {}).get("completion_percent") or 0.0),
                    float((r.get("metrics") or {}).get("swe_bench_verified") or 0.0),
                    float(r.get("performance_score") or 0.0),
                ),
                reverse=True,
            )
    elif cat_norm == "coding":
        code_rows = [
            r for r in leaderboard
            if ((r.get("metrics") or {}).get("swe_bench_verified") is not None)
            or ((r.get("metrics") or {}).get("completion_percent") is not None)
        ]
        if code_rows:
            leaderboard = code_rows
    use_cases = build_use_case_recommendations(leaderboard)

    if sort_norm == "value":
        leaderboard.sort(key=lambda r: (float(r.get("value_score") or 0.0), float(r.get("performance_score") or 0.0)), reverse=True)
    elif sort_norm == "price":
        def _price_key(r: dict[str, Any]) -> tuple[int, float]:
            m = r.get("metrics") or {}
            p = m.get("blended_price_per_1m")
            if not isinstance(p, (int, float)):
                p = m.get("cost_per_attempt_usd")
            return (0, float(p)) if isinstance(p, (int, float)) else (1, 999999.0)
        leaderboard.sort(key=_price_key)
    elif sort_norm == "speed":
        leaderboard.sort(key=lambda r: float((r.get("metrics") or {}).get("output_speed_tps") or 0.0), reverse=True)
    elif sort_norm == "latency":
        def _lat_key(r: dict[str, Any]) -> tuple[int, float]:
            v = (r.get("metrics") or {}).get("latency_first_chunk_s")
            return (0, float(v)) if isinstance(v, (int, float)) and v > 0 else (1, 999999.0)
        leaderboard.sort(key=_lat_key)
    elif sort_norm == "completion":
        leaderboard.sort(key=lambda r: float((r.get("metrics") or {}).get("completion_percent") or 0.0), reverse=True)
    elif sort_norm == "swe_bench":
        leaderboard.sort(key=lambda r: float((r.get("metrics") or {}).get("swe_bench_verified") or 0.0), reverse=True)
    elif sort_norm == "arena":
        leaderboard.sort(key=lambda r: float((r.get("metrics") or {}).get("chatbot_arena") or 0.0), reverse=True)
    elif sort_norm == "gpqa":
        leaderboard.sort(key=lambda r: float((r.get("metrics") or {}).get("gpqa_diamond") or 0.0), reverse=True)
    elif sort_norm == "context":
        leaderboard.sort(key=lambda r: int((r.get("metrics") or {}).get("context_window") or 0), reverse=True)
    else:
        leaderboard.sort(
            key=lambda r: (
                float(r.get("performance_score") or 0.0),
                float(r.get("value_score") or 0.0),
                int(r.get("submission_count") or 0),
            ),
            reverse=True,
        )

    selected["provider_prices"] = build_cross_provider_pricing(model or selected.get("label") or "")
    comparison["provider_prices"] = build_cross_provider_pricing(compare_model or comparison.get("label") or "")

    return {
        "type": llm_type,
        "category": cat_norm,
        "is_media_category": False,
        "sort": sort_norm,
        "selected_model": selected,
        "comparison_model": comparison,
        "leaderboard": leaderboard[: max(int(limit or 60), 1)],
        "use_cases": use_cases,
        "glossary": METRIC_GLOSSARY,
        "source": {
            "id": "multi_source",
            "label": "Multi-source independent benchmark cache",
            "url": TERMINAL_BENCH_URL,
        },
        "sources": data.get("sources") or {},
        "last_updated": data.get("last_updated"),
        "refreshing": bool(refresh_started or _refresh_running),
        "cache_missing": bool(cache_missing),
        "cache_stale": bool(stale),
    }
