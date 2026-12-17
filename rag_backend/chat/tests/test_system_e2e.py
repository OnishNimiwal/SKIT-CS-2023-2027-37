"""System-level end-to-end tests for rag_backend.

Exercises the full stack with ZERO mocked LangGraph/ChatOllama/Chroma functions:
  - Real Django HTTP endpoints (DRF APITestCase + LiveServerTestCase)
  - Real SQLite database (Document persistence & corpus stats)
  - Real ChromaDB vector store in an isolated temporary directory
  - Real OllamaEmbeddings + ChatOllama HTTP clients talking to an in-process
    local HTTP server implementing Ollama's /api/tags, /api/embed, and /api/chat
"""

from __future__ import annotations

import gc
import hashlib
import json
import math
import re
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import LiveServerTestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from chat.llm import reset_llm_cache
from chat.rag import reset_vectorstore_cache
from chat.search_cache import invalidate_search_cache
from documents.models import Document

_TOKEN_RE = re.compile(r"[a-z0-9]+")


_STOPWORDS = frozenset(
    "a an the and or is are was were be been how what when where who which why "
    "does do did can could will would about from for with into of on in at to per".split()
)


def _deterministic_embedding(text: str, dim: int = 256) -> list[float]:
    """
    Lightweight semantic-friendly local embedding for system tests:
    hashes meaningful words and 4-char subwords into a non-negative, unit-normalized
    256-d vector so overlapping concepts yield cosine similarity >= 0.45 while
    unrelated topics stay near 0.0.
    """
    vec = [0.0] * dim
    tokens = [
        t for t in _TOKEN_RE.findall((text or "").lower())
        if len(t) >= 3 and t not in _STOPWORDS
    ]
    if not tokens:
        vec[0] = 1.0
        return vec
    features: list[str] = []
    for tok in tokens:
        features.append(tok)
        for i in range(max(0, len(tok) - 3)):
            features.append(tok[i : i + 4])
    for feat in features:
        digest = hashlib.sha256(feat.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:2], "little") % dim
        vec[idx] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class FakeOllamaServer:
    """In-process local HTTP server implementing Ollama's /api/tags, /api/embed, and /api/chat."""

    def __init__(self) -> None:
        self.models: list[str] = ["qwen3:4b", "nomic-embed-text:latest"]
        self.chat_mode: str = "normal"  # normal | think | empty | think_only | error_404 | error_500 | slow
        self.slow_seconds: float = 0.8
        self.requests_log: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def start(self) -> str:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                return json.loads(raw.decode("utf-8"))

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/api/tags":
                    parent.requests_log.append({"method": "GET", "path": self.path})
                    self._send_json(
                        200,
                        {"models": [{"name": m, "model": m} for m in parent.models]},
                    )
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                body = self._read_json()
                parent.requests_log.append({"method": "POST", "path": self.path, "body": body})

                if self.path == "/api/embed":
                    model = body.get("model", "")
                    if not any(m.split(":")[0] == model.split(":")[0] for m in parent.models):
                        self._send_json(404, {"error": f"model '{model}' not found"})
                        return
                    inp = body.get("input", "")
                    texts = inp if isinstance(inp, list) else [str(inp)]
                    embeddings = [_deterministic_embedding(t) for t in texts]
                    self._send_json(200, {"model": model, "embeddings": embeddings})
                    return

                if self.path == "/api/chat":
                    if parent.chat_mode == "slow":
                        time.sleep(parent.slow_seconds)
                    if parent.chat_mode == "error_404":
                        self._send_json(404, {"error": f"model '{body.get('model')}' not found"})
                        return
                    if parent.chat_mode == "error_500":
                        self._send_json(500, {"error": "ollama internal error"})
                        return

                    reply_text = parent._build_chat_reply(body)
                    model = body.get("model", "qwen3:4b")
                    stream = body.get("stream", True)

                    if not stream:
                        self._send_json(
                            200,
                            {
                                "model": model,
                                "message": {"role": "assistant", "content": reply_text},
                                "done": True,
                                "done_reason": "stop",
                            },
                        )
                        return

                    chunks = [
                        {
                            "model": model,
                            "message": {"role": "assistant", "content": reply_text},
                            "done": False,
                        },
                        {
                            "model": model,
                            "message": {"role": "assistant", "content": ""},
                            "done": True,
                            "done_reason": "stop",
                            "prompt_eval_count": 20,
                            "eval_count": 12,
                        },
                    ]
                    payload = "\n".join(json.dumps(c) for c in chunks) + "\n"
                    encoded = payload.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                    return

                self._send_json(404, {"error": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def _build_chat_reply(self, body: dict[str, Any]) -> str:
        if self.chat_mode == "empty":
            return ""
        if self.chat_mode == "think_only":
            return "<think>considering context without final answer</think>"

        messages = body.get("messages", [])
        last_content = messages[-1].get("content", "") if messages else ""
        system_content = messages[0].get("content", "") if messages else ""

        if "Standalone question:" in last_content:
            return "What is the equipment warranty duration?"
        if "Search query:" in last_content:
            q_part = last_content.split("Question:", 1)[-1].split("Search query:", 1)[0]
            kws = [t for t in _TOKEN_RE.findall(q_part.lower()) if len(t) >= 3 and t not in _STOPWORDS]
            return " ".join(kws[:8]) or "refinery warranty"

        # Grounded response generation inspecting the retrieved context injected into system prompt
        if "warranty" in system_content.lower():
            answer = "The equipment warranty lasts 24 months from commissioning [1]."
        elif "300,000" in system_content or "mangalore" in system_content.lower():
            answer = "The Mangalore refinery processes 300,000 barrels of crude oil per day [1]."
        elif "safety" in system_content.lower() or "budget" in system_content.lower():
            answer = "The Safety department budget is 8000000 with a headcount of 30 [1]."
        else:
            answer = "Based on the provided passages, details are documented [1]."

        if self.chat_mode == "think":
            return f"<think>Verified passage [1].</think>\n{answer}"
        return answer

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None


def _clear_chroma_handles() -> None:
    """Release ChromaDB SQLite file handles on Windows before temp dir cleanup."""
    try:
        from chromadb.api.shared_system_client import SharedSystemClient

        SharedSystemClient.clear_system_cache()
    except Exception:
        pass
    gc.collect()


class SystemE2EBaseMixin:
    """Shared setup for isolated temporary MEDIA_ROOT, VECTOR_DB_DIR, and FakeOllamaServer."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.ollama_server = FakeOllamaServer()
        cls.ollama_url = cls.ollama_server.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.ollama_server.stop()
        reset_llm_cache()
        reset_vectorstore_cache()
        invalidate_search_cache()
        _clear_chroma_handles()
        super().tearDownClass()

    def setUp(self) -> None:
        super().setUp()
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="rag_sys_e2e_", ignore_cleanup_errors=True)
        self.media_dir = Path(self.tmp_dir.name) / "media"
        self.vector_dir = Path(self.tmp_dir.name) / "vector_db"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.vector_dir.mkdir(parents=True, exist_ok=True)

        self.ollama_server.models = ["qwen3:4b", "nomic-embed-text:latest"]
        self.ollama_server.chat_mode = "normal"
        self.ollama_server.requests_log.clear()
        reset_llm_cache()
        reset_vectorstore_cache()
        invalidate_search_cache()

        self._settings_override = override_settings(
            OLLAMA_URL=self.ollama_url,
            OLLAMA_MODEL="qwen3:4b",
            OLLAMA_EMBED_MODEL="nomic-embed-text",
            ALLOW_EXTERNAL_AI=False,
            OLLAMA_TIMEOUT=5.0,
            OLLAMA_HEALTH_TIMEOUT=2.0,
            RAG_MIN_SCORE=0.3,
            RAG_GOOD_SCORE=0.4,
            RAG_MAX_RETRIES=1,
            MEDIA_ROOT=self.media_dir,
            VECTOR_DB_DIR=self.vector_dir,
        )
        self._settings_override.enable()

    def tearDown(self) -> None:
        self._settings_override.disable()
        reset_llm_cache()
        reset_vectorstore_cache()
        invalidate_search_cache()
        _clear_chroma_handles()
        self.tmp_dir.cleanup()
        super().tearDown()


class SystemEndToEndAPITests(SystemE2EBaseMixin, APITestCase):
    """Full end-to-end API tests across documents, search, health, and RAG chat."""

    def _upload(self, filename: str, content: bytes, content_type: str = "text/plain"):
        upload = SimpleUploadedFile(filename, content, content_type=content_type)
        return self.client.post(reverse("document-list-create"), {"file": upload}, format="multipart")

    def test_health_endpoint_ok_degraded_and_unavailable(self):
        health_url = reverse("chat-health")

        # Healthy state
        resp_ok = self.client.get(health_url)
        self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_ok.data["status"], "ok")
        self.assertTrue(resp_ok.data["ollama_reachable"])
        self.assertTrue(resp_ok.data["model_available"])
        self.assertTrue(resp_ok.data["embed_model_available"])
        self.assertTrue(resp_ok.data["vector_db_ready"])
        self.assertFalse(resp_ok.data["external_api"])

        # Degraded state (chat model missing)
        self.ollama_server.models = ["nomic-embed-text:latest"]
        resp_deg = self.client.get(health_url)
        self.assertEqual(resp_deg.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_deg.data["status"], "degraded")
        self.assertFalse(resp_deg.data["model_available"])

        # Unavailable state (unreachable local port)
        with override_settings(OLLAMA_URL="http://127.0.0.1:1"):
            resp_down = self.client.get(health_url)
        self.assertEqual(resp_down.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(resp_down.data["status"], "unavailable")
        self.assertFalse(resp_down.data["ollama_reachable"])

    def test_full_ingest_search_chat_multiturn_and_delete_lifecycle(self):
        # 1. Upload multiple document formats (TXT + CSV)
        r1 = self._upload(
            "warranty_policy.txt",
            b"Equipment warranty lasts 24 months from commissioning date.",
        )
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        doc1_id = r1.data["id"]
        self.assertEqual(r1.data["embedding_status"], "done")
        self.assertGreaterEqual(r1.data["chunks"], 1)

        r2 = self._upload(
            "department_budget.csv",
            b"Department,Budget,Headcount\nSafety,8000000,30\nRefinery,50000000,120\n",
            content_type="text/csv",
        )
        self.assertEqual(r2.status_code, status.HTTP_201_CREATED)
        doc2_id = r2.data["id"]

        # 2. Verify corpus stats endpoint reflects real DB records
        stats_resp = self.client.get(reverse("document-search-stats"))
        self.assertEqual(stats_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(stats_resp.data["total_documents"], 2)
        self.assertGreaterEqual(stats_resp.data["total_chunks"], 2)

        # 3. Verify semantic search finds the uploaded TXT chunk
        search_resp = self.client.get(
            reverse("document-unified-search"),
            {"q": "warranty commissioning months", "formats": "Text"},
        )
        self.assertEqual(search_resp.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(search_resp.data["total"], 1)
        self.assertEqual(search_resp.data["results"][0]["source"], "warranty_policy.txt")

        # 4. RAG chat turn 1 (with <think> block stripped in response generation)
        self.ollama_server.chat_mode = "think"
        chat_url = reverse("chat")
        thread_id = "sys-e2e-thread-1"
        chat1 = self.client.post(
            chat_url,
            {
                "message": "How long does the equipment warranty last?",
                "thread_id": thread_id,
                "document_ids": [str(doc1_id)],
            },
            format="json",
        )
        self.assertEqual(chat1.status_code, status.HTTP_200_OK)
        self.assertTrue(chat1.data["success"])
        self.assertEqual(chat1.data["status"], "answered")
        self.assertNotIn("<think>", chat1.data["response"])
        self.assertIn("24 months", chat1.data["response"])
        self.assertEqual(chat1.data["sources"], ["warranty_policy.txt"])
        self.assertEqual(len(chat1.data["citations"]), 1)
        self.assertEqual(chat1.data["model"], "local-ollama")
        self.assertEqual(chat1.data["model_name"], "qwen3:4b")
        self.assertFalse(chat1.data["external_api"])
        self.assertEqual(
            chat1.data["workflow"],
            ["validate", "classify", "condense", "retrieve", "grade", "generate", "finalize"],
        )

        # 5. Follow-up turn on the same thread triggers real condense LLM call
        self.ollama_server.chat_mode = "normal"
        chat2 = self.client.post(
            chat_url,
            {"message": "What about coverage details?", "thread_id": thread_id},
            format="json",
        )
        self.assertEqual(chat2.status_code, status.HTTP_200_OK)
        self.assertEqual(chat2.data["status"], "answered")
        chat_calls = [r for r in self.ollama_server.requests_log if r["path"] == "/api/chat"]
        self.assertTrue(
            any("Standalone question:" in str(c["body"].get("messages", [])) for c in chat_calls)
        )

        # 6. Smalltalk and validation guards work end-to-end without calling Ollama
        pre_count = len(self.ollama_server.requests_log)
        st_resp = self.client.post(chat_url, {"message": "Hello!"}, format="json")
        self.assertEqual(st_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(st_resp.data["status"], "smalltalk")
        self.assertEqual(len(self.ollama_server.requests_log), pre_count)

        # 7. Delete documents and confirm clean removal from DB
        del1 = self.client.delete(reverse("document-detail", kwargs={"pk": doc1_id}))
        del2 = self.client.delete(reverse("document-detail", kwargs={"pk": doc2_id}))
        self.assertEqual(del1.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(del2.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(Document.objects.count(), 0)

    def test_not_found_flow_rewrites_query_when_no_matching_docs(self):
        # Empty vector store, but Ollama is healthy: should rewrite and return not_found (200)
        resp = self.client.post(
            reverse("chat"),
            {"message": "quantum chromodynamics lattice spacing", "thread_id": "sys-not-found"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data["success"])
        self.assertEqual(resp.data["status"], "not_found")
        self.assertEqual(resp.data["sources"], [])
        self.assertEqual(resp.data["citations"], [])
        self.assertIn("rewrite", resp.data["workflow"])
        self.assertEqual(resp.data["workflow"][-1], "not_found")

    def test_system_error_handling_for_ollama_outages_timeouts_and_bad_responses(self):
        # Seed one document first so retrieval matches and reaches generate_node
        up = self._upload(
            "safety.txt",
            b"Mandatory PPE protocols apply to all refinery safety personnel.",
        )
        self.assertEqual(up.status_code, status.HTTP_201_CREATED)
        doc_id = str(up.data["id"])
        chat_url = reverse("chat")

        # 1. Empty / think-only LLM output -> 502 llm_bad_response
        self.ollama_server.chat_mode = "think_only"
        r_empty = self.client.post(
            chat_url,
            {"message": "What are the safety PPE protocols?", "thread_id": "err-empty", "document_ids": [doc_id]},
            format="json",
        )
        self.assertEqual(r_empty.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertFalse(r_empty.data["success"])
        self.assertEqual(r_empty.data["code"], "llm_bad_response")

        # 2. Missing chat model (404 from Ollama /api/chat) -> 503 llm_model_not_found
        self.ollama_server.chat_mode = "error_404"
        r_404 = self.client.post(
            chat_url,
            {"message": "What are the safety PPE protocols?", "thread_id": "err-404", "document_ids": [doc_id]},
            format="json",
        )
        self.assertEqual(r_404.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(r_404.data["code"], "llm_model_not_found")

        # 3. Ollama timeout -> 504 llm_timeout
        self.ollama_server.chat_mode = "slow"
        self.ollama_server.slow_seconds = 0.6
        reset_llm_cache()
        with override_settings(OLLAMA_TIMEOUT=0.15):
            r_to = self.client.post(
                chat_url,
                {"message": "What are the safety PPE protocols?", "thread_id": "err-to", "document_ids": [doc_id]},
                format="json",
            )
        self.assertEqual(r_to.status_code, status.HTTP_504_GATEWAY_TIMEOUT)
        self.assertEqual(r_to.data["code"], "llm_timeout")

        # 4. Ollama completely unreachable during chat -> 503 llm_unavailable (NOT fake not_found!)
        reset_llm_cache()
        reset_vectorstore_cache()
        invalidate_search_cache()
        with override_settings(OLLAMA_URL="http://127.0.0.1:1"):
            r_down = self.client.post(
                chat_url,
                {"message": "What are the safety PPE protocols?", "thread_id": "err-down"},
                format="json",
            )
        self.assertEqual(r_down.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(r_down.data["code"], "llm_unavailable")

        # 5. Ollama unreachable during document upload -> 503 and DB status="failed"
        with override_settings(OLLAMA_URL="http://127.0.0.1:1"):
            r_up_fail = self._upload("fail_doc.txt", b"Should fail embedding when Ollama is down.")
        self.assertEqual(r_up_fail.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(r_up_fail.data["code"], "llm_unavailable")
        failed_doc = Document.objects.get(title="fail_doc")
        self.assertEqual(failed_doc.embedding_status, Document.EmbeddingStatus.FAILED)

        # 6. Ollama unreachable during semantic search -> 503 llm_unavailable
        reset_vectorstore_cache()
        invalidate_search_cache()
        with override_settings(OLLAMA_URL="http://127.0.0.1:1"):
            r_search_fail = self.client.get(reverse("document-unified-search"), {"q": "safety"})
        self.assertEqual(r_search_fail.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(r_search_fail.data["code"], "llm_unavailable")

        # 7. External AI URL rejected when ALLOW_EXTERNAL_AI=False -> 500 llm_configuration_error
        reset_llm_cache()
        reset_vectorstore_cache()
        with override_settings(OLLAMA_URL="https://api.openai.com", ALLOW_EXTERNAL_AI=False):
            r_ext = self.client.post(
                chat_url,
                {"message": "What are the safety PPE protocols?", "thread_id": "err-ext"},
                format="json",
            )
        self.assertEqual(r_ext.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(r_ext.data["code"], "llm_configuration_error")


class LiveHTTPServerSystemTests(SystemE2EBaseMixin, LiveServerTestCase):
    """Real TCP HTTP system test against the live Django server."""

    def test_live_http_upload_search_and_chat(self):
        # 1. Health check over real TCP
        health = httpx.get(f"{self.live_server_url}/api/chat/health/", timeout=5.0)
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")

        # 2. Upload document over real HTTP multipart
        up = httpx.post(
            f"{self.live_server_url}/api/documents/",
            files={"file": ("refinery_ops.txt", b"Mangalore refinery processes 300,000 barrels of crude oil per day.", "text/plain")},
            timeout=10.0,
        )
        self.assertEqual(up.status_code, 201)
        doc_id = up.json()["id"]

        # 3. Search over real HTTP
        search = httpx.get(
            f"{self.live_server_url}/api/documents/search/",
            params={"q": "Mangalore refinery barrels"},
            timeout=10.0,
        )
        self.assertEqual(search.status_code, 200)
        self.assertGreaterEqual(search.json()["total"], 1)

        # 4. RAG chat over real HTTP
        chat = httpx.post(
            f"{self.live_server_url}/api/chat/",
            json={"message": "How many barrels does the Mangalore refinery process?", "thread_id": "live-http-1", "document_ids": [str(doc_id)]},
            timeout=10.0,
        )
        self.assertEqual(chat.status_code, 200)
        body = chat.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["status"], "answered")
        self.assertIn("300,000 barrels", body["response"])
        self.assertEqual(body["sources"], ["refinery_ops.txt"])
        self.assertFalse(body["external_api"])
