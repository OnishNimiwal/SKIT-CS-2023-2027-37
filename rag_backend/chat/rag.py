"""RAG building blocks — extended for efficient multimodal ingestion.

Supports:
    PDF, DOCX, TXT, MD, XLSX, CSV, PPTX, Images (OCR), Audio (Whisper)

Optimizations:
    - Batched vector embedding/upserts (prevents Ollama timeouts on large docs)
    - Streaming SHA-256 deduplication (skips re-embedding unchanged files)
    - Idempotent re-ingestion (clears stale orphan chunks for the doc_id)
    - Single-pass extraction + metadata return (`ingest_file_with_meta`)
"""

from __future__ import annotations

import hashlib
import logging
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.conf import settings
from langchain_core.documents import Document

from .errors import LocalLLMError, classify_llm_exception
from .llm import validate_local_ollama_url
from .multimodal_extractor import extract_from_file, is_supported
from .search_cache import invalidate_search_cache

if TYPE_CHECKING:
    from langchain_chroma import Chroma
    from langchain_text_splitters import RecursiveCharacterTextSplitter

logger = logging.getLogger(__name__)

DEFAULT_EMBED_BATCH_SIZE = 32


# ─── Vector store & splitter singletons ─────────────────────────────────────

@lru_cache(maxsize=1)
def get_vectorstore() -> Chroma:
    from langchain_chroma import Chroma
    from langchain_ollama import OllamaEmbeddings

    base_url = validate_local_ollama_url(settings.OLLAMA_URL)
    embeddings = OllamaEmbeddings(
        model=settings.OLLAMA_EMBED_MODEL,
        base_url=base_url,
    )
    return Chroma(
        collection_name="documents",
        embedding_function=embeddings,
        persist_directory=str(settings.VECTOR_DB_DIR),
        collection_metadata={"hnsw:space": "cosine"},  # relevance scores 0..1
    )


def reset_vectorstore_cache() -> None:
    """Clear cached Chroma vectorstore (useful after settings changes or in tests)."""
    get_vectorstore.cache_clear()


@lru_cache(maxsize=1)
def _get_splitter() -> RecursiveCharacterTextSplitter:
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    return RecursiveCharacterTextSplitter(
        chunk_size=getattr(settings, "CHUNK_SIZE", 800),
        chunk_overlap=getattr(settings, "CHUNK_OVERLAP", 120),
        separators=["\n\n", "\n", ". ", " ", ""],
    )


def compute_file_hash(path: str | Path, block_size: int = 65_536) -> str:
    """Compute SHA-256 digest using constant memory via streaming reads."""
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while chunk := f.read(block_size):
            h.update(chunk)
    return h.hexdigest()


# ─── Ingestion ───────────────────────────────────────────────────────────────

def ingest_file_with_meta(
    path: str,
    doc_id: str,
    batch_size: int = DEFAULT_EMBED_BATCH_SIZE,
    skip_if_unchanged: bool = True,
) -> dict[str, Any]:
    """
    Ingest any supported file into ChromaDB in a single extraction pass.

    Steps:
      1. Validate extension & compute streaming SHA-256 hash.
      2. Skip re-embedding if identical file_hash is already indexed for doc_id.
      3. Extract text once (format-aware).
      4. Split into overlapping chunks & attach rich metadata.
      5. Clear stale chunks for doc_id, then upsert in batches.

    Returns:
        {
            "chunks": int,
            "format": str,
            "ext": str,
            "file_hash": str,
            "extra_meta": dict,
            "skipped": bool,
        }
    """
    p = Path(path)

    if not is_supported(p):
        raise ValueError(f"File type not supported: {p.suffix}")

    file_hash = compute_file_hash(p)
    vs = get_vectorstore()

    # ── Idempotency / deduplication check ────────────────────────────────────
    existing = vs.get(where={"doc_id": str(doc_id)})
    existing_ids = existing.get("ids") or []
    existing_metas = existing.get("metadatas") or []

    if skip_if_unchanged and existing_ids and existing_metas:
        first_meta = existing_metas[0] or {}
        if first_meta.get("file_hash") == file_hash:
            logger.info(
                "Skipping unchanged file %s (doc_id=%s, chunks=%d)",
                p.name, doc_id, len(existing_ids),
            )
            return {
                "chunks": len(existing_ids),
                "format": first_meta.get("format", ""),
                "ext": first_meta.get("ext", p.suffix.lower()),
                "file_hash": file_hash,
                "extra_meta": {},
                "skipped": True,
            }

    # ── Extract (single pass) ────────────────────────────────────────────────
    extracted = extract_from_file(p)
    raw_text: str = extracted["text"]
    fmt: str = extracted["format"]
    ext: str = extracted["ext"]
    extra_meta: dict = extracted["extra_meta"]

    # Remove stale chunks if this doc_id was previously indexed
    if existing_ids:
        vs.delete(ids=existing_ids)
        invalidate_search_cache()

    if not raw_text.strip():
        logger.warning("No text extracted from %s (%s)", p.name, fmt)
        return {
            "chunks": 0,
            "format": fmt,
            "ext": ext,
            "file_hash": file_hash,
            "extra_meta": extra_meta,
            "skipped": False,
        }

    # ── Split ────────────────────────────────────────────────────────────────
    splitter = _get_splitter()
    chunks_text = splitter.split_text(raw_text)

    # ── Flatten shared extra_meta once (avoid repeating per chunk) ───────────
    flat_extra: dict[str, Any] = {}
    for k, v in extra_meta.items():
        if isinstance(v, (str, int, float, bool)):
            flat_extra[k] = v
        elif isinstance(v, (list, tuple)):
            flat_extra[k] = ", ".join(str(x) for x in v)

    # ── Build LangChain Documents ────────────────────────────────────────────
    docs: list[Document] = []
    ids: list[str] = []

    for i, chunk in enumerate(chunks_text):
        meta: dict[str, Any] = {
            "doc_id": str(doc_id),
            "source": p.name,
            "format": fmt,
            "ext": ext,
            "file_hash": file_hash,
            "chunk_index": i,
            **flat_extra,
        }
        docs.append(Document(page_content=chunk, metadata=meta))
        ids.append(f"{doc_id}__chunk{i}")

    # ── Batched upsert into ChromaDB ─────────────────────────────────────────
    step = max(1, batch_size)
    embed_model = getattr(settings, "OLLAMA_EMBED_MODEL", "")
    try:
        for start in range(0, len(docs), step):
            vs.add_documents(
                documents=docs[start : start + step],
                ids=ids[start : start + step],
            )
    except LocalLLMError:
        raise
    except Exception as exc:
        logger.error("Embedding/upsert failed for %s (doc_id=%s): %s", p.name, doc_id, exc)
        raise classify_llm_exception(exc, model_name=embed_model) from exc

    invalidate_search_cache()

    logger.info(
        "Ingested %s: %d chunks (batches of %d) | format=%s | doc_id=%s",
        p.name, len(docs), step, fmt, doc_id,
    )
    return {
        "chunks": len(docs),
        "format": fmt,
        "ext": ext,
        "file_hash": file_hash,
        "extra_meta": extra_meta,
        "skipped": False,
    }


def ingest_file(path: str, doc_id: str) -> int:
    """Ingest any supported file into ChromaDB and return number of chunks stored."""
    return ingest_file_with_meta(path, doc_id)["chunks"]


def delete_document(doc_id: str) -> None:
    """Remove all chunks for a given doc_id from ChromaDB."""
    vs = get_vectorstore()
    existing = vs.get(where={"doc_id": str(doc_id)})
    ids_to_delete = existing.get("ids", [])
    if ids_to_delete:
        vs.delete(ids=ids_to_delete)
        invalidate_search_cache()
        logger.info("Deleted %d chunks for doc_id=%s", len(ids_to_delete), doc_id)
    else:
        logger.warning("No chunks found for doc_id=%s", doc_id)


# ─── Legacy compatibility ────────────────────────────────────────────────────

def extract_text(path: str) -> str:
    """Return raw text from a file. Uses the multimodal extractor."""
    try:
        result = extract_from_file(path)
        return result["text"]
    except Exception as exc:
        logger.error("extract_text failed for %s: %s", path, exc)
        return ""
