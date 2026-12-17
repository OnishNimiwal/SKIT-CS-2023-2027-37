"""
search_views.py — Unified cross-format semantic search & corpus stats endpoints.

GET  /api/documents/search/?q=...&formats=PDF,CSV&top_k=10
POST /api/documents/search/  {"query": "...", "formats": "PDF,CSV"}
GET  /api/documents/search/stats/

Optional tuning parameters on /search/:
    min_score      (float, 0..1)   — override minimum cosine similarity
    use_mmr        (bool)          — toggle Maximal Marginal Relevance diversity
    use_bm25       (bool)          — toggle BM25 keyword re-scoring
    expand_context (bool)          — toggle adjacent-chunk context expansion
    use_cache      (bool)          — toggle TTL query cache (default true)
"""

from __future__ import annotations

import time
from typing import Any

from django.db.models import Count, Sum
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from chat.errors import RAGError
from chat.multimodal_extractor import get_supported_formats_info
from chat.retrieval import FORMAT_COLORS, get_search_cache, retrieve_chunks
from .models import Document


def _parse_bool(val: Any) -> bool | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in {"1", "true", "yes", "on"}:
        return True
    if s in {"0", "false", "no", "off"}:
        return False
    return None


def _parse_csv_param(val: Any) -> list[str] | None:
    if isinstance(val, (list, tuple)):
        cleaned = [str(x).strip() for x in val if str(x).strip()]
        return cleaned or None
    raw = str(val or "").strip()
    return [item.strip() for item in raw.split(",") if item.strip()] or None


class UnifiedSearchView(APIView):
    """
    Semantic search across ALL indexed documents regardless of format.

    Results are ranked by a combined vector-similarity + BM25 score and
    include format metadata, latency telemetry, and format badge colors.
    """

    def _parse_params(self, request: Request) -> dict[str, Any]:
        data = request.data if request.method == "POST" else request.query_params

        # Accept both "query" and "q" aliases
        query = (data.get("query") or data.get("q") or "").strip()
        formats = _parse_csv_param(data.get("formats"))
        doc_ids = _parse_csv_param(data.get("doc_ids"))

        try:
            top_k = int(data.get("top_k", 10))
            top_k = max(1, min(top_k, 50))
        except (TypeError, ValueError):
            top_k = 10

        min_score: float | None = None
        if data.get("min_score") not in (None, ""):
            try:
                min_score = max(0.0, min(1.0, float(data.get("min_score"))))
            except (TypeError, ValueError):
                min_score = None

        return {
            "query": query,
            "formats": formats,
            "doc_ids": doc_ids,
            "top_k": top_k,
            "min_score": min_score,
            "use_mmr": _parse_bool(data.get("use_mmr")),
            "use_bm25": _parse_bool(data.get("use_bm25")),
            "expand_context": _parse_bool(data.get("expand_context")),
            "use_cache": _parse_bool(data.get("use_cache")),
        }

    def _handle(self, request: Request) -> Response:
        params = self._parse_params(request)
        query = params["query"]

        if not query:
            return Response(
                {"error": "Missing required parameter: 'query' (or 'q')."},
                status=400,
            )

        call_kwargs: dict[str, Any] = {
            "query": query,
            "doc_ids": params["doc_ids"],
            "formats": params["formats"],
            "top_k": params["top_k"],
        }
        for opt in ("min_score", "use_mmr", "use_bm25", "expand_context", "use_cache"):
            if params[opt] is not None:
                call_kwargs[opt] = params[opt]

        t0 = time.perf_counter()
        try:
            chunks = retrieve_chunks(**call_kwargs, raise_on_error=True)
        except TypeError as exc:
            if "raise_on_error" in str(exc):
                chunks = retrieve_chunks(**call_kwargs)
            else:
                return Response({"error": f"Search failed: {exc}"}, status=500)
        except RAGError as exc:
            return Response(
                {"error": exc.message, "code": exc.code, "details": exc.details},
                status=exc.http_status,
            )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        # Enrich results with format colour + backward-compat "score" alias
        enriched = []
        for chunk in chunks:
            fmt = chunk.get("format", "Unknown")
            enriched.append({
                **chunk,
                "format_color": FORMAT_COLORS.get(fmt, FORMAT_COLORS["Unknown"]),
                "score": chunk.get("final_score", chunk.get("score", 0.0)),
            })

        return Response({
            "query": query,
            "total": len(enriched),
            "search_time_ms": elapsed_ms,
            "filters_applied": {
                "formats": params["formats"],
                "doc_ids": params["doc_ids"],
            },
            "results": enriched,
        })

    def get(self, request: Request) -> Response:
        return self._handle(request)

    def post(self, request: Request) -> Response:
        return self._handle(request)


class SearchStatsView(APIView):
    """
    GET /api/documents/search/stats/

    Returns indexed corpus breakdown by format (single aggregated DB query),
    search cache hit-rate telemetry, and supported file extensions.
    """

    def get(self, request: Request) -> Response:
        rows = (
            Document.objects.filter(embedding_status=Document.EmbeddingStatus.DONE)
            .values("source_format")
            .annotate(
                documents=Count("id"),
                chunks=Sum("chunk_count"),
            )
            .order_by("-documents", "source_format")
        )

        formats_breakdown = []
        total_docs = 0
        total_chunks = 0
        for row in rows:
            fmt = row["source_format"] or "Unknown"
            doc_cnt = int(row["documents"] or 0)
            chunk_cnt = int(row["chunks"] or 0)
            total_docs += doc_cnt
            total_chunks += chunk_cnt
            formats_breakdown.append({
                "format": fmt,
                "color": FORMAT_COLORS.get(fmt, FORMAT_COLORS["Unknown"]),
                "documents": doc_cnt,
                "chunks": chunk_cnt,
            })

        return Response({
            "total_documents": total_docs,
            "total_chunks": total_chunks,
            "formats": formats_breakdown,
            "cache": get_search_cache().stats(),
            "supported_extensions": get_supported_formats_info(),
        })
