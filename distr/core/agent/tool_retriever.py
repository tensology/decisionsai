"""
Semantic Tool Retriever — tool selection via embedding similarity.

Primary backend: ``sentence-transformers`` (all-MiniLM-L6-v2, 384-dim).
Fallback backend: ``sklearn`` TF-IDF (no torch dependency).

Three-layer selection:
  1. Semantic pre-retrieval — top-K tools by cosine similarity
  2. Always-on core set — 6 high-utility tools always included
  3. RequestToolTool fallback — meta-tool for on-demand injection

A model-tier gate short-circuits retrieval for micro models (≤1.5B params),
giving them only the 6 always-on tools.

Kill switch: set DECISIONS_TOOL_RETRIEVAL_ENABLED=false to bypass retrieval
and return all tools (checked at retrieval time, no restart needed).
"""

import logging
import os

# Before sentence_transformers (pulls tokenizers): avoids "forked after parallelism" stderr spam.
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

from distr.core.agent.tool_telemetry import log_retrieval_summary
from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import re
import threading
import time
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

# Log the sbert-to-TF-IDF fallback once, not on every index build.
_SBERT_FALLBACK_LOGGED = False

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ALWAYS_ON_NAMES: set[str] = {
    "smart_open",
    "execute_code",
    "oracle_control",
    "mode_control",
    "system_info",
    "memory_search",
    "memory_read",
    "build_tool",
    "update_steps",
    "dispatch_workstreams",
}

_MICRO_ALLOWLIST: list[str] = ["smollm", "tinyllama", "phi-1", "phi-1.5"]

# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_retriever_instance: Optional["ToolRetriever"] = None
_retriever_lock = threading.Lock()
_build_started = threading.Event()  # guards against duplicate build_index_async calls


def get_tool_retriever() -> "ToolRetriever":
    """Return the module-level singleton ToolRetriever."""
    global _retriever_instance
    if _retriever_instance is None:
        with _retriever_lock:
            if _retriever_instance is None:
                _retriever_instance = ToolRetriever()
    return _retriever_instance


def build_index_async(tools: list) -> None:
    """Trigger background index build in a daemon thread.

    Idempotent — if a build is already in progress or complete, this is a no-op.
    """
    if _build_started.is_set():
        return
    _build_started.set()

    def _build() -> None:
        retriever = get_tool_retriever()
        try:
            retriever.build_index(tools)
        except OSError:
            logger.info(
                "Downloading tool embedding model (~80MB), semantic tool "
                "retrieval will activate once complete."
            )
            try:
                retriever.build_index(tools)
            except Exception:
                logger.warning(
                    "Failed to download/build tool embedding index; "
                    "semantic tool retrieval falling back to all tools."
                )
        except Exception as e:
            logger.warning("build_index_async failed: %s", e)

    thread = threading.Thread(target=_build, daemon=True)
    thread.start()


def schedule_tool_index_rebuild(tools: list) -> None:
    """Rebuild the semantic tool index after tools change post-startup (e.g. MCP).

    Unlike :func:`build_index_async`, this always runs a fresh :meth:`ToolRetriever.build_index`
    in a background thread so newly registered tools participate in retrieval.
    """

    def _run() -> None:
        try:
            get_tool_retriever().build_index(tools)
        except Exception:
            logger.warning("schedule_tool_index_rebuild failed", exc_info=True)

    threading.Thread(target=_run, daemon=True).start()


# ---------------------------------------------------------------------------
# K resolution
# ---------------------------------------------------------------------------

_DEFAULT_K = 15
_SMALL_MODEL_K = 4  # small models get a tight tool set — fewer choices = less hallucination


def _resolve_k() -> int:
    """Resolve the retrieval budget *K*.

    Priority: env var → settings DB → default 10.
    """
    env_val = os.environ.get("DECISIONS_TOOL_RETRIEVAL_K")
    if env_val is not None and env_val.isdigit():
        return int(env_val)
    try:
        from distr.core.settings import load_settings_from_db
        settings = load_settings_from_db()
        db_val = settings.get("tool_retrieval_k")
        if db_val is not None:
            return int(db_val)
    except Exception:
        pass
    return _DEFAULT_K


# ---------------------------------------------------------------------------
# ToolRetriever
# ---------------------------------------------------------------------------


def message_text(content) -> str:
    """Return the text of a user message, including multimodal content parts."""
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, (list, tuple)):
        parts = []
        for part in content:
            if isinstance(part, str):
                if part:
                    parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        return "\n".join(parts)
    return str(content)


class ToolRetriever:
    """In-memory embedding index for semantic tool selection with persistent disk cache.

    Tries sentence-transformers first (384-dim dense vectors), loading precomputed
    tool matrices from ``~/.decisions/cache/`` in ~1 ms on warm boots while deferring
    heavy PyTorch encoder initialization until the first standard-tier semantic query.
    Falls back to sklearn TF-IDF (sparse vectors) if torch is unavailable.
    """

    _QUERY_CACHE_MAX = 64

    def __init__(self, cache_dir: Path | str | None = None) -> None:
        self._matrix: np.ndarray | None = None
        self._names: list[str] = []
        self._model = None          # SentenceTransformer or None (lazy-loaded on disk cache hit)
        self._vectorizer = None     # TfidfVectorizer (fallback)
        self._tfidf_matrix = None   # sparse matrix (fallback)
        self._backend: str = ""     # "sbert" or "tfidf"
        self._cache_dir: Path | None = Path(cache_dir) if cache_dir is not None else None
        self._last_build_from_disk_cache: bool = False
        self._query_vec_cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._query_cache_lock: threading.Lock = threading.Lock()
        self._model_load_lock: threading.Lock = threading.Lock()
        self._index_ready: threading.Event = threading.Event()
        self._build_lock: threading.Lock = threading.Lock()

    def is_ready(self) -> bool:
        return self._index_ready.is_set()

    @staticmethod
    def classify_model_tier(model_name: str) -> str:
        """Return ``"micro"``, ``"small"``, or ``"standard"``. Never raises."""
        try:
            lower = model_name.lower()
            for entry in _MICRO_ALLOWLIST:
                if entry in lower:
                    return "micro"
            # Parameter suffix grammar (Requirement 1.4):
            # 1. Find the last ':' or '-' separated token.
            # 2. Strip leading non-numeric prefix characters from that token.
            # 3. Extract the contiguous decimal number followed by 'b' (case-insensitive).
            # 4. Treat the number as billions.
            # Examples: gemma3:4b→4, gemma4:e2b→2, llama3.2:3b→3, qwen3:0.6b→0.6
            param_count: float | None = None
            # Split on ':' or '-' and take the last token
            tokens = re.split(r"[:\-]", lower)
            for token in reversed(tokens):
                token = token.strip()
                if not token:
                    continue
                # Strip leading non-numeric prefix (letters, underscores, etc.)
                stripped = re.sub(r"^[^0-9]+", "", token)
                if not stripped:
                    continue
                # Match a decimal number followed by 'b' (optionally followed by
                # non-alphanumeric chars like '/', ' ', etc.)
                m = re.match(r"^(\d+\.?\d*)b(?:[^a-z0-9]|$)", stripped)
                if m:
                    param_count = float(m.group(1))
                    break
            if param_count is not None:
                if param_count <= 1.5:
                    return "micro"
                if param_count <= 4.0:
                    return "small"
                return "standard"
            return "standard"
        except Exception:
            return "standard"


    def _collect_descriptions(self, tools: list) -> tuple:
        """Build parallel name/description lists from tools."""
        from distr.core.agent.tool_relevance import describe_tool
        from distr.core.agent.tools.loader import TOOL_DESCRIPTIONS
        names, descriptions = [], []
        for tool in tools:
            tool_name = tool.name
            class_name = type(tool).__name__
            # MCP (Laya, Headroom, Composio) and built artifact tools are not in
            # the static map; describe them from their server and own text.
            desc = describe_tool(tool, TOOL_DESCRIPTIONS)
            if desc == class_name:
                logger.warning("Tool %r (class %s) missing description; using class name", tool_name, class_name)
            names.append(tool_name)
            descriptions.append(desc)
        return names, descriptions

    def _resolve_disk_cache_file(self, names: list[str], descriptions: list[str]) -> Path | None:
        """Return content-addressed ``.npz`` cache path when real SBERT disk caching is eligible."""
        if os.environ.get("DECISIONS_TOOL_INDEX_DISK_CACHE", "true").strip().lower() in {"0", "false", "no"}:
            return None
        import sys

        st_mod = sys.modules.get("sentence_transformers")
        if st_mod is not None:
            # Skip disk cache when unit tests inject a mock sentence_transformers module.
            st_cls = getattr(st_mod, "SentenceTransformer", None)
            mod_file = getattr(st_mod, "__file__", None)
            if not isinstance(mod_file, str) or "MagicMock" in repr(st_cls):
                return None

        base_dir = self._cache_dir
        if base_dir is None:
            base_dir = Path.home() / ".decisions" / "cache" / "tool_index"
        payload = json.dumps(list(zip(names, descriptions)), ensure_ascii=True, separators=(",", ":"))
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
        return base_dir / f"sbert_minilm_v1_{digest}.npz"

    def _try_load_sbert_from_disk(self, names: list[str], descriptions: list[str]) -> bool:
        cache_path = self._resolve_disk_cache_file(names, descriptions)
        if cache_path is None or not cache_path.is_file():
            return False
        try:
            with np.load(cache_path, allow_pickle=False) as archive:
                matrix = archive["matrix"]
                stored_names_json = str(archive["names_json"].item())
            stored_names = json.loads(stored_names_json)
            if stored_names != names or matrix.ndim != 2 or matrix.shape[0] != len(names):
                return False
            self._matrix = matrix.astype(np.float32, copy=False)
            self._backend = "sbert"
            self._last_build_from_disk_cache = True
            with self._query_cache_lock:
                self._query_vec_cache.clear()
            return True
        except Exception as exc:
            logger.debug("Tool index disk cache miss/corrupt at %s: %s", cache_path, exc)
            return False

    def _save_sbert_to_disk(self, names: list[str], descriptions: list[str], matrix: np.ndarray) -> None:
        cache_path = self._resolve_disk_cache_file(names, descriptions)
        if cache_path is None:
            return
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_stem = cache_path.parent / f".tmp_{os.getpid()}_{threading.get_ident()}_{cache_path.stem}"
            np.savez(
                str(tmp_stem),
                matrix=matrix.astype(np.float32, copy=False),
                names_json=np.array(json.dumps(names, ensure_ascii=False)),
            )
            written = Path(f"{tmp_stem}.npz")
            os.replace(written, cache_path)
        except Exception as exc:
            logger.debug("Could not persist tool index disk cache: %s", exc)

    def _unload_sbert_model(self) -> None:
        """Unload SentenceTransformer weights when idle; precomputed matrix stays cached."""
        with self._model_load_lock:
            self._model = None

    def _ensure_sbert_model_loaded(self) -> bool:
        if self._model is not None:
            try:
                from distr.core.ml_lifecycle import get_idle_model_reaper

                get_idle_model_reaper().touch(f"tool_retriever_sbert:{id(self)}")
            except Exception:
                pass
            return True
        with self._model_load_lock:
            if self._model is not None:
                return True
            previous = os.environ.get("HF_HUB_OFFLINE")
            os.environ["HF_HUB_OFFLINE"] = "1"
            try:
                from sentence_transformers import SentenceTransformer

                self._model = SentenceTransformer("all-MiniLM-L6-v2")
                try:
                    from distr.core.ml_lifecycle import get_idle_model_reaper

                    get_idle_model_reaper().register(
                        f"tool_retriever_sbert:{id(self)}",
                        self._unload_sbert_model,
                    )
                except Exception:
                    pass
                return True
            except Exception as exc:
                global _SBERT_FALLBACK_LOGGED
                if not _SBERT_FALLBACK_LOGGED:
                    logger.info(
                        "sentence-transformers unavailable from cache (%s); using TF-IDF", exc
                    )
                    _SBERT_FALLBACK_LOGGED = True
                return False
            finally:
                if previous is None:
                    os.environ.pop("HF_HUB_OFFLINE", None)
                else:
                    os.environ["HF_HUB_OFFLINE"] = previous

    def _try_build_sbert(self, names: list, descriptions: list) -> bool:
        """Try loading precomputed SBERT matrix from disk, else encode offline via SentenceTransformer."""
        self._last_build_from_disk_cache = False
        if self._try_load_sbert_from_disk(names, descriptions):
            return True

        if not self._ensure_sbert_model_loaded():
            return False

        try:
            embeddings = self._model.encode(descriptions, convert_to_numpy=True, show_progress_bar=False)
            norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
            norms = np.where(norms == 0, 1.0, norms)
            self._matrix = (embeddings / norms).astype(np.float32)
            self._backend = "sbert"
            with self._query_cache_lock:
                self._query_vec_cache.clear()
            self._save_sbert_to_disk(names, descriptions, self._matrix)
            return True
        except Exception as e:
            global _SBERT_FALLBACK_LOGGED
            if not _SBERT_FALLBACK_LOGGED:
                logger.info(
                    "sentence-transformers unavailable from cache (%s); using TF-IDF", e
                )
                _SBERT_FALLBACK_LOGGED = True
            return False

    def _try_build_tfidf(self, descriptions: list) -> bool:
        """Build index with sklearn TF-IDF. Returns True on success."""
        try:
            from sklearn.feature_extraction.text import TfidfVectorizer
            vectorizer = TfidfVectorizer()
            tfidf_matrix = vectorizer.fit_transform(descriptions)
            self._vectorizer = vectorizer
            self._tfidf_matrix = tfidf_matrix
            # Do not clobber a working sbert backend: TF-IDF is built alongside it
            # as a small-tier fallback, and overwriting made every build report
            # "tfidf" even when sbert was the one in use.
            if self._backend != "sbert":
                self._backend = "tfidf"
            return True
        except Exception as e:
            logger.warning("TF-IDF fallback also failed: %s", e)
            return False

    def build_index(self, tools: list) -> None:
        """Encode tool descriptions. Tries sbert, falls back to TF-IDF.

        Always builds TF-IDF alongside sbert so small-tier models can use
        the lightweight retriever without sbert GPU overhead per request.
        """
        with self._build_lock:
            if not tools:
                logger.warning("build_index called with empty tool list")
                return

            start = time.time()
            names, descriptions = self._collect_descriptions(tools)

            ok = self._try_build_sbert(names, descriptions) or self._try_build_tfidf(descriptions)
            if not ok:
                logger.warning("All embedding backends failed; retrieval disabled")
                return

            # Always build TF-IDF as a lightweight fallback for small-tier models,
            # even when sbert succeeded — it's fast (~10ms) and avoids per-request
            # GPU inference for 2-4B models.
            if self._backend == "sbert" and self._tfidf_matrix is None:
                self._try_build_tfidf(descriptions)

            self._names = names
            self._index_ready.set()

            elapsed_ms = (time.time() - start) * 1000
            cache_note = " [disk-cache]" if self._last_build_from_disk_cache else ""
            logger.info(
                "Tool index built (%s%s): %d tools in %.1f ms",
                self._backend, cache_note, len(names), elapsed_ms,
            )


    def _retrieve_sbert(self, user_message: str, k: int) -> set:
        """Retrieve top-K tool names using sentence-transformer cosine sim (with LRU query cache)."""
        user_message = message_text(user_message)
        cache_key = " ".join(str(user_message or "").strip().split())
        query_vec = None
        with self._query_cache_lock:
            cached = self._query_vec_cache.get(cache_key)
            if cached is not None:
                self._query_vec_cache.move_to_end(cache_key)
                query_vec = cached

        if query_vec is None:
            if not self._ensure_sbert_model_loaded():
                if self._tfidf_matrix is not None:
                    return self._retrieve_tfidf(user_message, k)
                return set()
            raw_vec = self._model.encode([user_message], convert_to_numpy=True, show_progress_bar=False)[0]
            query_norm = np.linalg.norm(raw_vec)
            if query_norm > 0:
                raw_vec = raw_vec / query_norm
            query_vec = raw_vec.astype(np.float32, copy=False)
            with self._query_cache_lock:
                self._query_vec_cache[cache_key] = query_vec
                while len(self._query_vec_cache) > self._QUERY_CACHE_MAX:
                    self._query_vec_cache.popitem(last=False)

        scores = query_vec @ self._matrix.T
        from distr.core.agent.tool_relevance import select_by_relevance

        return set(select_by_relevance(self._names, scores, k, "sbert"))

    def _retrieve_tfidf(self, user_message: str, k: int) -> set:
        """Retrieve top-K tool names using TF-IDF cosine sim."""
        user_message = message_text(user_message)
        query_vec = self._vectorizer.transform([user_message])
        # TfidfVectorizer rows are already L2 normalized. Sparse matrix
        # multiplication is both cheaper and more robust than passing an empty
        # out-of-vocabulary csr_matrix through sklearn's array validation.
        scores = (query_vec @ self._tfidf_matrix.T).toarray()[0]
        from distr.core.agent.tool_relevance import select_by_relevance

        return set(select_by_relevance(self._names, scores, k, "tfidf"))

    def retrieve(
        self,
        user_message: str,
        model_name: str,
        k: int | None = None,
        *,
        sterile_cockpit: bool = False,
        is_voice: bool = False,
    ) -> list[str] | None:
        """Return Active_Tool_Set tool names, or None to fall back to all tools."""
        user_message = message_text(user_message)
        # Kill switch
        if os.environ.get("DECISIONS_TOOL_RETRIEVAL_ENABLED", "true").lower() == "false":
            return None

        if not self.is_ready():
            from distr.core.agent.tools.loader import list_all_cached_tool_instances

            all_tools = list_all_cached_tool_instances()
            logger.warning(
                "ToolRetriever: index not available — returning all %d tools (token cost may be elevated)",
                len(all_tools),
            )
            return None

        # Micro tier — always-on only
        tier = self.classify_model_tier(model_name)
        if tier == "micro":
            result = list(ALWAYS_ON_NAMES)
            logger.debug("Tool retrieval: query=%r tier=%s tools=%s", user_message[:100], tier, result)
            log_retrieval_summary(
                user_message_preview=user_message,
                tier=tier,
                tool_count=len(result),
                tool_names_preview=result,
                backend="micro_always_on",
            )
            return result

        if k is None:
            k = _SMALL_MODEL_K if tier == "small" else _resolve_k()

        # Small tier — use TF-IDF if available (avoids sbert GPU overhead on every request)
        if tier == "small" and self._backend == "sbert" and self._tfidf_matrix is not None:
            retrieved = self._retrieve_tfidf(user_message, k)
        elif self._backend == "sbert":
            retrieved = self._retrieve_sbert(user_message, k)
        elif self._backend == "tfidf":
            retrieved = self._retrieve_tfidf(user_message, k)
        else:
            return None

        # Merge with deterministic hints and always-on, append request_tool.
        # Hints are first so obvious commands like "read my clipboard" survive
        # embedding noise.
        try:
            from distr.core.agent.tool_intents import forced_tool_names_for_text

            from distr.core.agent.tool_relevance import intent_tool_names

            forced = [
                name for name in forced_tool_names_for_text(user_message) + intent_tool_names(user_message)
                if name in self._names
            ]
            # If the user has an active/recent uploaded or generated image context,
            # always keep image_generator available for follow-up tweaks ("fix the roof", "do it").
            if "image_generator" in self._names and "image_generator" not in forced:
                from distr.core.agent.tools.vision.image_generator import has_recent_image_context
                if has_recent_image_context():
                    forced.append("image_generator")
        except Exception:
            forced = []
        merged = retrieved | ALWAYS_ON_NAMES | set(forced)
        result = []
        seen = set()
        for name in forced + [name for name in merged if name != "request_tool"]:
            if name not in seen:
                result.append(name)
                seen.add(name)
        result.append("request_tool")
        try:
            from distr.core.agent.tool_relevance import filter_tool_names_for_request

            result = filter_tool_names_for_request(result, user_message)
        except Exception:
            result = [name for name in result if name != "base_jump_flight"]
        if sterile_cockpit:
            from distr.core.agent.flight_envelope import filter_tool_names_for_sterile_cockpit

            result = filter_tool_names_for_sterile_cockpit(
                result, user_message, is_voice=is_voice
            )

        logger.debug("Tool retrieval (%s): query=%r tier=%s tools=%s",
                      self._backend, user_message[:100], tier, result)
        log_retrieval_summary(
            user_message_preview=user_message,
            tier=tier,
            tool_count=len(result),
            tool_names_preview=result,
            backend=self._backend,
        )
        return result

    def route(self, user_message: str, tools: list, model_name: str = "llama3:8b") -> list:
        """Map :meth:`retrieve` names to tool instances in retrieval order.

        When :meth:`retrieve` returns ``None`` (index off or kill switch), returns
        ``tools`` unchanged so callers still have a full candidate set.
        """
        names = self.retrieve(user_message, model_name)
        if names is None:
            return list(tools)
        by_name = {t.name: t for t in tools}
        out: list = []
        seen: set[str] = set()
        for n in names:
            if n in by_name and n not in seen:
                out.append(by_name[n])
                seen.add(n)
        return out
