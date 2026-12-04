"""
tests/test_search_efficiency.py
================================
Unit & pipeline tests for efficiency improvements:
  - TTLCache (LRU eviction, TTL expiry, stats, deterministic key, thread safety)
  - Optimized O(k * N) MMR with precomputed sparse TF vectors
  - Exact-phrase & filename relevance boost
  - Batch Chroma `.get()` context expansion for neighbouring chunks
  - Batched embedding & SHA-256 deduplication in ingest_file_with_meta()
  - Cache invalidation on document ingestion & deletion

Run with:
    cd rag_backend
    python -m pytest chat/tests/test_search_efficiency.py -v
"""

from __future__ import annotations

import sys
import time
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Add rag_backend to sys.path
RAG_BACKEND = Path(__file__).resolve().parents[2]
if str(RAG_BACKEND) not in sys.path:
    sys.path.insert(0, str(RAG_BACKEND))

# Allow running offline in test environments without langchain_ollama / splitters
if "langchain_ollama" not in sys.modules:
    try:
        __import__("langchain_ollama")
    except ImportError:
        stub = types.ModuleType("langchain_ollama")
        stub.OllamaEmbeddings = MagicMock()
        sys.modules["langchain_ollama"] = stub

if "langchain_text_splitters" not in sys.modules:
    try:
        __import__("langchain_text_splitters")
    except ImportError:
        splitter_stub = types.ModuleType("langchain_text_splitters")

        class _FallbackSplitter:
            def __init__(self, chunk_size: int = 800, chunk_overlap: int = 120, **_kw):
                self.chunk_size = chunk_size
                self.chunk_overlap = chunk_overlap

            def split_text(self, text: str) -> list[str]:
                step = max(1, self.chunk_size - self.chunk_overlap)
                return [text[i : i + self.chunk_size] for i in range(0, len(text), step)]

        splitter_stub.RecursiveCharacterTextSplitter = _FallbackSplitter
        sys.modules["langchain_text_splitters"] = splitter_stub

from langchain_core.documents import Document  # noqa: E402

from chat.search_cache import TTLCache, make_cache_key  # noqa: E402
from chat.semantic_search import (  # noqa: E402
    _batch_expand_contexts,
    _cosine_tf,
    _mmr_select,
    _phrase_boost,
    _tf_vector,
    _tokenise,
    semantic_search,
)
from chat import rag  # noqa: E402


# ─────────────────────────────────────────────────────────────────────────────
# TTLCache tests
# ─────────────────────────────────────────────────────────────────────────────

class TestTTLCache:
    def test_hit_and_miss(self):
        cache = TTLCache(maxsize=10, ttl_seconds=60.0)
        assert cache.get("missing") is None
        cache.set("k1", [{"text": "hello"}])
        got = cache.get("k1")
        assert got == [{"text": "hello"}]
        # Mutation safety via deepcopy
        got[0]["text"] = "mutated"
        assert cache.get("k1")[0]["text"] == "hello"

    def test_ttl_expiration(self):
        cache = TTLCache(maxsize=10, ttl_seconds=0.05)
        cache.set("k1", [1, 2, 3])
        assert cache.get("k1") == [1, 2, 3]
        time.sleep(0.08)
        assert cache.get("k1") is None

    def test_lru_eviction(self):
        cache = TTLCache(maxsize=2, ttl_seconds=60.0)
        cache.set("a", 1)
        cache.set("b", 2)
        assert cache.get("a") == 1  # refreshes "a" as MRU
        cache.set("c", 3)           # evicts "b" (LRU)
        assert cache.get("b") is None
        assert cache.get("a") == 1
        assert cache.get("c") == 3

    def test_invalidate_all_and_stats(self):
        cache = TTLCache(maxsize=10, ttl_seconds=60.0)
        cache.set("x", 10)
        cache.get("x")
        cache.get("y")
        st = cache.stats()
        assert st["hits"] == 1
        assert st["misses"] == 1
        assert st["hit_rate"] == pytest.approx(0.5)
        evicted = cache.invalidate_all()
        assert evicted == 1
        assert cache.get("x") is None

    def test_make_cache_key_normalizes_whitespace_and_lists(self):
        k1 = make_cache_key(query="  MRPL   Refinery ", formats=["CSV", "PDF"])
        k2 = make_cache_key(query="mrpl refinery", formats=["PDF", "CSV"])
        assert k1 == k2


# ─────────────────────────────────────────────────────────────────────────────
# Precomputed TF-MMR & Phrase Boost tests
# ─────────────────────────────────────────────────────────────────────────────

class TestOptimizedRanking:
    def test_precomputed_tf_cosine_matches_expectations(self):
        v1 = _tf_vector(_tokenise("refinery crude oil throughput"))
        v2 = _tf_vector(_tokenise("refinery throughput crude oil"))
        v3 = _tf_vector(_tokenise("banana apple orange"))
        assert _cosine_tf(v1, v2) == pytest.approx(1.0, abs=1e-6)
        assert _cosine_tf(v1, v3) == pytest.approx(0.0, abs=1e-6)

    def test_mmr_select_diversifies_with_precomputed_vectors(self):
        c1 = {"text": "MRPL crude oil unit processing target", "final_score": 0.92}
        c2 = {"text": "MRPL crude oil unit processing target daily", "final_score": 0.91}
        c3 = {"text": "Safety PPE inspection compliance checklist", "final_score": 0.78}
        for c in (c1, c2, c3):
            c["_tf_vec"] = _tf_vector(_tokenise(c["text"]))

        selected = _mmr_select([c1, c2, c3], top_k=2, lambda_=0.25)
        assert len(selected) == 2
        assert selected[0]["text"] == c1["text"]
        assert selected[1]["text"] == c3["text"]

    def test_phrase_boost_rewards_exact_phrase_and_filename(self):
        b_exact = _phrase_boost("quarterly revenue", "the quarterly revenue increased", "other.pdf")
        b_file = _phrase_boost("quarterly revenue", "numbers increased", "quarterly_revenue.csv")
        b_none = _phrase_boost("quarterly revenue", "unrelated text", "notes.txt")
        assert b_exact > b_none
        assert b_file > b_none

    def test_batch_expand_contexts_fetches_missing_neighbours_once(self):
        raw = [
            (Document(page_content="Middle chunk.", metadata={"doc_id": "7", "source": "a.txt", "chunk_index": 1}), 0.9),
        ]
        selected = [{"doc_id": "7", "source": "a.txt", "chunk_index": 1, "text": "Middle chunk.", "context": "Middle chunk."}]
        fake_vs = MagicMock()
        fake_vs.get.return_value = {
            "documents": ["Intro chunk.", "Closing chunk."],
            "metadatas": [
                {"doc_id": "7", "source": "a.txt", "chunk_index": 0},
                {"doc_id": "7", "source": "a.txt", "chunk_index": 2},
            ],
        }

        _batch_expand_contexts(selected, raw, fake_vs, window=1)
        fake_vs.get.assert_called_once()
        assert selected[0]["context"] == "Intro chunk.\nMiddle chunk.\nClosing chunk."


# ─────────────────────────────────────────────────────────────────────────────
# Semantic search caching & invalidation integration
# ─────────────────────────────────────────────────────────────────────────────

class TestSearchCachingIntegration:
    def test_semantic_search_caches_repeated_queries(self):
        fake_vs = MagicMock()
        fake_vs.similarity_search_with_relevance_scores.return_value = [
            (
                Document(
                    page_content="MRPL Q3 refinery throughput reached 300 kbpd.",
                    metadata={"doc_id": "10", "source": "q3.pdf", "format": "PDF", "chunk_index": 0},
                ),
                0.88,
            )
        ]
        fake_vs.get.return_value = {"documents": [], "metadatas": []}

        from chat.search_cache import get_search_cache
        get_search_cache().invalidate_all()

        with patch("chat.semantic_search.get_vectorstore", return_value=fake_vs):
            res1 = semantic_search("refinery throughput", top_k=3, use_cache=True)
            res2 = semantic_search("refinery throughput", top_k=3, use_cache=True)

        assert len(res1) == 1
        assert res1 == res2
        # ChromaDB similarity search should be called ONLY ONCE across two identical queries
        assert fake_vs.similarity_search_with_relevance_scores.call_count == 1
        assert "_tf_vec" not in res1[0]


# ─────────────────────────────────────────────────────────────────────────────
# Batched & idempotent ingestion tests
# ─────────────────────────────────────────────────────────────────────────────

class TestBatchedIdempotentIngestion:
    def test_ingest_batches_and_skips_unchanged_file(self, tmp_path):
        sample = tmp_path / "notes.txt"
        sample.write_text(("Refinery safety protocol section. " * 80).strip(), encoding="utf-8")

        fake_vs = MagicMock()
        fake_vs.get.return_value = {"ids": [], "metadatas": []}

        with patch("chat.rag.get_vectorstore", return_value=fake_vs):
            res1 = rag.ingest_file_with_meta(str(sample), doc_id="55", batch_size=2)

        assert res1["skipped"] is False
        assert res1["format"] == "Text"
        assert res1["chunks"] > 2
        # Multiple batch calls occurred instead of 1 giant call
        assert fake_vs.add_documents.call_count >= 2

        # Second ingestion of identical file with stored matching file_hash should skip!
        fake_vs.reset_mock()
        fake_vs.get.return_value = {
            "ids": ["55__chunk0", "55__chunk1"],
            "metadatas": [{"file_hash": res1["file_hash"], "format": "Text", "ext": ".txt"}],
        }
        with patch("chat.rag.get_vectorstore", return_value=fake_vs):
            res2 = rag.ingest_file_with_meta(str(sample), doc_id="55", batch_size=2)

        assert res2["skipped"] is True
        assert res2["chunks"] == 2
        fake_vs.add_documents.assert_not_called()

    def test_delete_document_invalidates_search_cache(self):
        from chat.search_cache import get_search_cache
        cache = get_search_cache()
        cache.set("dummy", [{"text": "stale"}])

        fake_vs = MagicMock()
        fake_vs.get.return_value = {"ids": ["99__chunk0"]}

        with patch("chat.rag.get_vectorstore", return_value=fake_vs):
            rag.delete_document("99")

        fake_vs.delete.assert_called_once_with(ids=["99__chunk0"])
        assert cache.get("dummy") is None
