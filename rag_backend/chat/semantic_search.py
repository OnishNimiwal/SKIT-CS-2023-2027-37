"""
semantic_search.py
==================
High-efficiency semantic similarity search for the MRPL AI Workbench.

Optimizations & Ranking Pipeline:
  1. Thread-safe TTL + LRU search cache (skips redundant Ollama + ChromaDB work)
  2. Single-pass tokenisation reused across BM25 and precomputed MMR TF vectors
  3. Exact-phrase & filename relevance boost alongside cosine + BM25 hybrid score
  4. Fast O(k * N) Maximal Marginal Relevance (MMR) using precomputed sparse norms
  5. Batch-fetched adjacent-chunk context expansion via a single Chroma `.get()`
  6. Cross-format result grouping & bounded LLM-ready context assembly
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter, defaultdict
from typing import Any, TypedDict

from django.conf import settings

from .errors import LocalLLMError, RetrievalError, classify_llm_exception
from .rag import get_vectorstore
from .search_cache import get_search_cache, make_cache_key

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"\b[a-zA-Z0-9_\-]+\b")
_WS_RE = re.compile(r"\s+")


# ─────────────────────────────────────────────────────────────────────────────
# Type definitions
# ─────────────────────────────────────────────────────────────────────────────

class SemanticChunk(TypedDict):
    text: str
    source: str
    doc_id: str
    chunk_index: int
    format: str
    format_color: str
    vector_score: float    # raw cosine similarity (0–1)
    bm25_score: float      # TF-IDF keyword boost (0–1)
    final_score: float     # weighted combination
    context: str           # expanded text with adjacent chunks (may == text)


FORMAT_COLORS: dict[str, str] = {
    "PDF":               "#ef4444",
    "Word Document":     "#3b82f6",
    "Text":              "#64748b",
    "Markdown":          "#8b5cf6",
    "Excel Spreadsheet": "#22c55e",
    "CSV":               "#10b981",
    "TSV":               "#14b8a6",
    "PowerPoint":        "#f97316",
    "Image (OCR)":       "#f59e0b",
    "Audio Transcript":  "#6366f1",
    "Unknown":           "#94a3b8",
}

_STOPWORDS = frozenset(
    "a an the and or not is are was were be been being have has had do does "
    "did will would could should may might shall can i we you he she it they "
    "in on at to for of with by from up about into through during before after "
    "above below between what who how when where why which this that these those "
    "then than so but if as".split()
)


# ─────────────────────────────────────────────────────────────────────────────
# Query pre-processing & vectorization helpers
# ─────────────────────────────────────────────────────────────────────────────

def _tokenise(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(text) if len(t) >= 2]


def _extract_keywords(query: str) -> list[str]:
    """Return meaningful tokens from the query (stopwords removed)."""
    return [t for t in _tokenise(query) if t not in _STOPWORDS]


def _tf_vector(tokens: list[str]) -> tuple[Counter[str], float]:
    """Build sparse TF counter and L2 magnitude once per document."""
    tf = Counter(tokens)
    norm = math.sqrt(sum(v * v for v in tf.values()))
    return tf, norm


def _cosine_tf(
    vec_a: tuple[Counter[str], float],
    vec_b: tuple[Counter[str], float],
) -> float:
    """Fast sparse cosine similarity on precomputed (Counter, L2 norm) pairs."""
    tf_a, mag_a = vec_a
    tf_b, mag_b = vec_b
    if mag_a == 0.0 or mag_b == 0.0:
        return 0.0
    # Iterate over the smaller Counter for speed
    if len(tf_a) > len(tf_b):
        tf_a, tf_b = tf_b, tf_a
    dot = sum(cnt * tf_b.get(term, 0) for term, cnt in tf_a.items() if term in tf_b)
    return dot / (mag_a * mag_b)


# ─────────────────────────────────────────────────────────────────────────────
# BM25-lite & exact-phrase scorers
# ─────────────────────────────────────────────────────────────────────────────

def _bm25_from_tf(
    query_terms: list[str],
    tf_map: Counter[str],
    doc_len: int,
    avg_doc_len: float = 300.0,
    k1: float = 1.5,
    b: float = 0.75,
) -> float:
    """Compute normalized BM25 score from precomputed term-frequency Counter."""
    if not query_terms or doc_len == 0:
        return 0.0

    score = 0.0
    denom_base = k1 * (1 - b + b * doc_len / max(avg_doc_len, 1.0))
    for term in query_terms:
        tf = tf_map.get(term, 0)
        if tf > 0:
            score += (tf * (k1 + 1)) / (tf + denom_base)

    max_possible = (k1 + 1) * len(query_terms)
    return min(score / max_possible, 1.0)


def _bm25_score(
    query_terms: list[str],
    doc_text: str,
    avg_doc_len: float = 300.0,
    k1: float = 1.5,
    b: float = 0.75,
) -> float:
    """Approximate BM25 score for a single document against query terms."""
    tokens = _tokenise(doc_text)
    return _bm25_from_tf(query_terms, Counter(tokens), len(tokens), avg_doc_len, k1, b)


def _phrase_boost(norm_query: str, norm_text: str, source: str = "") -> float:
    """
    Small tie-breaking boost (up to +0.08) when the chunk contains the exact
    multi-word query phrase or matches keywords in the source filename.
    """
    boost = 0.0
    if " " in norm_query and len(norm_query) >= 5 and norm_query in norm_text:
        boost += 0.05
    if source and norm_query:
        src_lower = source.lower()
        q_words = [w for w in norm_query.split() if len(w) >= 3 and w not in _STOPWORDS]
        if q_words and any(w in src_lower for w in q_words):
            boost += 0.03
    return boost


# ─────────────────────────────────────────────────────────────────────────────
# MMR (Maximal Marginal Relevance)
# ─────────────────────────────────────────────────────────────────────────────

def _cosine_text(a: str, b: str) -> float:
    """Lightweight text cosine similarity using TF bags."""
    return _cosine_tf(_tf_vector(_tokenise(a)), _tf_vector(_tokenise(b)))


def _mmr_select(
    candidates: list[dict[str, Any]],
    top_k: int,
    lambda_: float = 0.6,
) -> list[dict[str, Any]]:
    """
    Select `top_k` items using MMR to balance relevance and diversity.
    Uses precomputed `_tf_vec` when available, avoiding redundant tokenisation.
    """
    if not candidates or top_k <= 0:
        return []

    # Precompute sparse TF vectors once if caller didn't attach them
    vecs: list[tuple[Counter[str], float]] = [
        c.get("_tf_vec") or _tf_vector(_tokenise(c["text"]))
        for c in candidates
    ]

    remaining_idx = list(range(len(candidates)))
    selected_idx: list[int] = []
    # Track max similarity of each candidate to any already-selected chunk incrementally!
    # This reduces MMR similarity checks from O(k^2 * N) to O(k * N).
    max_sim_to_selected = [0.0] * len(candidates)

    while remaining_idx and len(selected_idx) < top_k:
        if not selected_idx:
            best_pos = max(
                range(len(remaining_idx)),
                key=lambda pos: candidates[remaining_idx[pos]]["final_score"],
            )
        else:
            last_vec = vecs[selected_idx[-1]]
            for idx in remaining_idx:
                sim = _cosine_tf(vecs[idx], last_vec)
                if sim > max_sim_to_selected[idx]:
                    max_sim_to_selected[idx] = sim

            best_pos = max(
                range(len(remaining_idx)),
                key=lambda pos: (
                    lambda_ * candidates[remaining_idx[pos]]["final_score"]
                    - (1.0 - lambda_) * max_sim_to_selected[remaining_idx[pos]]
                ),
            )

        chosen_idx = remaining_idx.pop(best_pos)
        selected_idx.append(chosen_idx)

    return [candidates[i] for i in selected_idx]


# ─────────────────────────────────────────────────────────────────────────────
# Context expansion (batch adjacent-chunk merger)
# ─────────────────────────────────────────────────────────────────────────────

def _expand_context(
    chunk: dict[str, Any],
    all_raw: list[Any],
    window: int = 1,
    chunk_lookup: dict[tuple[str, str, int], str] | None = None,
) -> str:
    """Merge the target chunk with its immediate neighbours for richer context."""
    target_idx = int(chunk["chunk_index"])
    target_doc = str(chunk["doc_id"])
    target_src = str(chunk["source"])

    neighbours: dict[int, str] = {}
    if chunk_lookup is not None:
        for idx in range(target_idx - window, target_idx + window + 1):
            content = chunk_lookup.get((target_doc, target_src, idx))
            if content is not None:
                neighbours[idx] = content
    else:
        for doc, _score in all_raw:
            m = doc.metadata
            if str(m.get("doc_id", "")) == target_doc and str(m.get("source", "")) == target_src:
                idx = m.get("chunk_index", -1)
                if abs(idx - target_idx) <= window:
                    neighbours[idx] = doc.page_content

    ordered = [neighbours[i] for i in sorted(neighbours)]
    return "\n".join(ordered) if ordered else chunk["text"]


def _batch_expand_contexts(
    selected: list[dict[str, Any]],
    all_raw: list[Any],
    vs: Any,
    window: int = 1,
) -> None:
    """
    Expand adjacent chunks for all selected results using at most ONE batch `.get()`
    call to ChromaDB for neighbours absent from `all_raw`.
    """
    if not selected or window <= 0:
        return

    chunk_lookup: dict[tuple[str, str, int], str] = {}
    for doc, _score in all_raw:
        m = doc.metadata
        key = (str(m.get("doc_id", "")), str(m.get("source", "")), int(m.get("chunk_index", -1)))
        chunk_lookup[key] = doc.page_content

    missing_ids: list[str] = []
    missing_targets: dict[str, tuple[str, str, int]] = {}

    for c in selected:
        doc_id = str(c["doc_id"])
        src = str(c["source"])
        center = int(c["chunk_index"])
        if not doc_id:
            continue
        for idx in range(max(0, center - window), center + window + 1):
            if (doc_id, src, idx) not in chunk_lookup:
                cid = f"{doc_id}__chunk{idx}"
                if cid not in missing_targets:
                    missing_targets[cid] = (doc_id, src, idx)
                    missing_ids.append(cid)

    if missing_ids and vs is not None and hasattr(vs, "get"):
        try:
            fetched = vs.get(ids=missing_ids)
            for doc_text, meta in zip(
                fetched.get("documents") or [],
                fetched.get("metadatas") or [],
            ):
                if doc_text and meta:
                    key = (
                        str(meta.get("doc_id", "")),
                        str(meta.get("source", "")),
                        int(meta.get("chunk_index", -1)),
                    )
                    chunk_lookup[key] = doc_text
        except Exception as exc:
            logger.debug("Batch neighbour lookup skipped: %s", exc)

    for c in selected:
        c["context"] = _expand_context(c, all_raw, window=window, chunk_lookup=chunk_lookup)


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

def semantic_search(
    query: str,
    doc_ids: list[str] | None = None,
    formats: list[str] | None = None,
    top_k: int | None = None,
    min_score: float | None = None,
    fetch_k: int | None = None,
    mmr_lambda: float = 0.65,
    bm25_weight: float = 0.25,
    expand_context: bool = True,
    context_window: int = 1,
    use_cache: bool = True,
    raise_on_error: bool = False,
) -> list[SemanticChunk]:
    """
    Retrieve semantically relevant chunks from ChromaDB with enhanced ranking.
    """
    query = (query or "").strip()
    if not query:
        return []

    cfg_top_k = getattr(settings, "RAG_TOP_K", 6)
    cfg_min_score = getattr(settings, "RAG_MIN_SCORE", 0.20)
    cfg_fetch_k = getattr(settings, "RAG_FETCH_K", cfg_top_k * 4)

    top_k = top_k if top_k is not None else cfg_top_k
    min_score = min_score if min_score is not None else cfg_min_score
    fetch_k = max(fetch_k if fetch_k is not None else cfg_fetch_k, top_k * 4)

    # ── TTL Cache lookup (keyed by store instance so mocked stores stay isolated) ──
    try:
        vs = get_vectorstore()
    except LocalLLMError:
        if raise_on_error:
            raise
        return []
    except Exception as exc:
        logger.error("Vectorstore initialization failed: %s", exc)
        if raise_on_error:
            raise RetrievalError("Vector store is unavailable.", details=str(exc)) from exc
        return []
    cache = get_search_cache() if use_cache else None
    cache_key = ""
    if cache is not None:
        cache_key = make_cache_key(
            store_id=id(vs),
            query=query,
            doc_ids=doc_ids,
            formats=formats,
            top_k=top_k,
            min_score=min_score,
            fetch_k=fetch_k,
            mmr_lambda=mmr_lambda,
            bm25_weight=bm25_weight,
            expand_context=expand_context,
            context_window=context_window,
        )
        cached = cache.get(cache_key)
        if cached is not None:
            logger.debug("semantic_search cache hit for query=%r", query[:50])
            return cached

    keywords = _extract_keywords(query)
    norm_query = _WS_RE.sub(" ", query).strip().lower()

    # ── ChromaDB filter ──────────────────────────────────────────────────────
    conditions: list[dict[str, Any]] = []
    if doc_ids:
        str_ids = [str(d) for d in doc_ids]
        conditions.append(
            {"doc_id": {"$in": str_ids}} if len(str_ids) > 1
            else {"doc_id": str_ids[0]}
        )
    if formats:
        conditions.append(
            {"format": {"$in": formats}} if len(formats) > 1
            else {"format": formats[0]}
        )
    where = (
        {"$and": conditions} if len(conditions) > 1
        else conditions[0] if len(conditions) == 1
        else None
    )

    # ── Vector similarity search ─────────────────────────────────────────────
    kwargs: dict[str, Any] = {"k": fetch_k}
    if where:
        kwargs["filter"] = where

    try:
        raw = vs.similarity_search_with_relevance_scores(query, **kwargs)
    except LocalLLMError:
        if raise_on_error:
            raise
        return []
    except Exception as exc:
        logger.error("ChromaDB search failed: %s", exc)
        if raise_on_error:
            classified = classify_llm_exception(
                exc, model_name=getattr(settings, "OLLAMA_EMBED_MODEL", "")
            )
            # Only classify as LocalLLMError when the failure came from Ollama/network/timeout/model;
            # otherwise treat as a vector-store RetrievalError.
            msg_low = str(exc).lower()
            is_llm_transport = any(
                tok in msg_low
                for tok in ("connection", "refused", "timeout", "timed out", "not found", "ollama", "11434")
            ) or type(exc).__module__.startswith(("httpx", "ollama", "requests"))
            if is_llm_transport:
                raise classified from exc
            raise RetrievalError("Document retrieval failed.", details=str(exc)) from exc
        return []

    if not raw:
        return []

    # ── Single-pass scoring + TF vector precomputation ───────────────────────
    seen_text: set[str] = set()
    candidates: list[dict[str, Any]] = []

    for doc, v_score in raw:
        if v_score < min_score:
            continue
        norm_key = _WS_RE.sub(" ", doc.page_content).strip().lower()
        if norm_key in seen_text:
            continue
        seen_text.add(norm_key)

        tokens = _tokenise(doc.page_content)
        tf_vec = _tf_vector(tokens)
        b_score = _bm25_from_tf(keywords, tf_vec[0], len(tokens)) if keywords else 0.0

        meta = doc.metadata
        source = meta.get("source", "")
        fmt = meta.get("format", "Unknown")

        raw_final = (1.0 - bm25_weight) * float(v_score) + bm25_weight * b_score
        boost = _phrase_boost(norm_query, norm_key, source)
        final = min(1.0, raw_final + boost)

        candidates.append({
            "text": doc.page_content,
            "source": source,
            "doc_id": str(meta.get("doc_id", "")),
            "chunk_index": int(meta.get("chunk_index", 0)),
            "format": fmt,
            "format_color": FORMAT_COLORS.get(fmt, FORMAT_COLORS["Unknown"]),
            "vector_score": round(float(v_score), 4),
            "bm25_score": round(float(b_score), 4),
            "final_score": round(float(final), 4),
            "context": doc.page_content,
            "_tf_vec": tf_vec,
        })

    if not candidates:
        return []

    candidates.sort(key=lambda c: c["final_score"], reverse=True)

    # ── MMR diversification ──────────────────────────────────────────────────
    diverse = _mmr_select(
        candidates,
        top_k=min(top_k * 2, len(candidates)),
        lambda_=mmr_lambda,
    )

    # ── Batch context expansion ──────────────────────────────────────────────
    if expand_context:
        _batch_expand_contexts(diverse, raw, vs, window=context_window)

    diverse.sort(key=lambda c: c["final_score"], reverse=True)

    # Strip internal `_tf_vec` before returning public SemanticChunk objects
    result: list[SemanticChunk] = []
    for item in diverse[:top_k]:
        item.pop("_tf_vec", None)
        result.append(item)  # type: ignore[arg-type]

    if cache is not None:
        cache.set(cache_key, result)

    logger.info(
        "semantic_search: query=%r -> %d/%d candidates -> %d results (formats: %s)",
        query[:60], len(candidates), fetch_k, len(result),
        ", ".join(sorted({c["format"] for c in result})),
    )
    return result


def group_by_format(chunks: list[SemanticChunk]) -> dict[str, list[SemanticChunk]]:
    """Group result chunks by their source format for display."""
    groups: dict[str, list[SemanticChunk]] = defaultdict(list)
    for c in chunks:
        groups[c["format"]].append(c)
    return dict(groups)


def build_context_string(
    chunks: list[SemanticChunk],
    max_chars: int | None = None,
    use_expanded: bool = True,
) -> str:
    """
    Build a plain-text context block to feed into an LLM prompt.
    Uses expanded context if available, truncates to max_chars.
    """
    limit = max_chars or getattr(settings, "RAG_MAX_CONTEXT_CHARS", 6000)
    parts: list[str] = []
    total = 0

    for i, c in enumerate(chunks, 1):
        body = c["context"] if use_expanded else c["text"]
        header = f"[Source {i}: {c['source']} | {c['format']} | score={c['final_score']}]\n"
        block = header + body + "\n"
        if total + len(block) > limit:
            remaining = limit - total
            if remaining > len(header) + 40:
                parts.append(header + body[: remaining - len(header)] + "…\n")
            break
        parts.append(block)
        total += len(block)

    return "\n".join(parts)
