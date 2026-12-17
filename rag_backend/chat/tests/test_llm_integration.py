"""Unit tests for local Ollama LLM integration, response cleanup, and error handling."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import ollama
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from langchain_core.messages import AIMessage
from rest_framework import status
from rest_framework.test import APITestCase

from chat.errors import (
    LocalLLMConfigurationError,
    LocalLLMModelNotFoundError,
    LocalLLMResponseError,
    LocalLLMTimeoutError,
    LocalLLMUnavailableError,
    RAGValidationError,
    classify_llm_exception,
)
from chat.graph import condense_node, generate_node, retrieve_node, rewrite_node
from chat.llm import (
    build_chat_ollama,
    extract_response_text,
    invoke_llm,
    reset_llm_cache,
    resolve_reasoning_flag,
    strip_think,
    validate_local_ollama_url,
)


class LocalURLValidationTests(SimpleTestCase):
    @override_settings(ALLOW_EXTERNAL_AI=False)
    def test_allows_local_and_private_urls(self):
        for url in (
            "http://127.0.0.1:11434/",
            "http://localhost:11434",
            "http://192.168.1.25:11434",
            "http://10.0.0.5:11434",
            "http://ollama:11434",
            "http://pc5.local:11434",
        ):
            self.assertEqual(validate_local_ollama_url(url), url.rstrip("/"))

    @override_settings(ALLOW_EXTERNAL_AI=False)
    def test_blocks_external_hosts_when_external_ai_disabled(self):
        for url in (
            "https://api.openai.com",
            "http://example.com:11434",
            "http://8.8.8.8:11434",
            "ftp://127.0.0.1:11434",
            "",
        ):
            with self.assertRaises(LocalLLMConfigurationError):
                validate_local_ollama_url(url)

    @override_settings(ALLOW_EXTERNAL_AI=True)
    def test_allows_external_host_when_explicitly_enabled(self):
        self.assertEqual(
            validate_local_ollama_url("https://llm.example.com/"),
            "https://llm.example.com",
        )


class ReasoningAndClientBuildTests(SimpleTestCase):
    @override_settings(OLLAMA_THINK=False, OLLAMA_THINKING_MODELS=["qwen3", "deepseek-r1"])
    def test_reasoning_flag_only_enabled_for_thinking_models(self):
        self.assertIs(resolve_reasoning_flag("qwen3:4b"), False)
        self.assertIs(resolve_reasoning_flag("deepseek-r1:8b"), False)
        self.assertIsNone(resolve_reasoning_flag("llama3.2:3b"))
        self.assertIsNone(resolve_reasoning_flag("mistral:latest"))

    @override_settings(
        OLLAMA_URL="http://127.0.0.1:11434",
        OLLAMA_MODEL="qwen3:4b",
        OLLAMA_TIMEOUT=45.0,
        OLLAMA_TEMPERATURE=0.1,
        OLLAMA_KEEP_ALIVE="15m",
        OLLAMA_NUM_CTX=4096,
        OLLAMA_THINK=False,
        OLLAMA_THINKING_MODELS=["qwen3"],
        ALLOW_EXTERNAL_AI=False,
    )
    def test_build_chat_ollama_applies_settings(self):
        reset_llm_cache()
        client = build_chat_ollama()
        self.assertEqual(client.model, "qwen3:4b")
        self.assertEqual(client.base_url, "http://127.0.0.1:11434")
        self.assertEqual(client.temperature, 0.1)
        self.assertEqual(client.keep_alive, "15m")
        self.assertEqual(client.num_ctx, 4096)
        self.assertIs(client.reasoning, False)
        self.assertEqual(client.client_kwargs, {"timeout": 45.0})


class ResponseExtractionAndErrorClassificationTests(SimpleTestCase):
    def test_strip_think_handles_closed_and_unclosed_blocks(self):
        self.assertEqual(strip_think("<think>plan</think>\nFinal answer [1]."), "Final answer [1].")
        self.assertEqual(strip_think("Answer before<think>truncated"), "Answer before")
        self.assertEqual(strip_think("<think>only reasoning without end"), "")

    def test_extract_response_text_handles_lists_and_none(self):
        self.assertEqual(extract_response_text(None), "")
        self.assertEqual(extract_response_text(AIMessage("hello")), "hello")
        msg = AIMessage(content=[{"type": "text", "text": "part1"}, "part2"])
        self.assertEqual(extract_response_text(msg), "part1\npart2")

    def test_classify_llm_exception_mappings(self):
        self.assertIsInstance(
            classify_llm_exception(httpx.ConnectError("Connection refused")),
            LocalLLMUnavailableError,
        )
        self.assertIsInstance(
            classify_llm_exception(httpx.ReadTimeout("timed out")),
            LocalLLMTimeoutError,
        )
        self.assertIsInstance(
            classify_llm_exception(
                ollama.ResponseError("model 'qwen3:4b' not found", status_code=404),
                model_name="qwen3:4b",
            ),
            LocalLLMModelNotFoundError,
        )
        self.assertIsInstance(
            classify_llm_exception(ollama.ResponseError("internal failure", status_code=500)),
            LocalLLMResponseError,
        )

    def test_invoke_llm_rejects_empty_output(self):
        fake_llm = MagicMock()
        fake_llm.model = "qwen3:4b"
        fake_llm.invoke.return_value = AIMessage("<think>only thoughts</think>   ")
        with self.assertRaises(LocalLLMResponseError):
            invoke_llm("hello", llm=fake_llm)


class GraphErrorPropagationTests(SimpleTestCase):
    @patch("chat.graph.retrieve_chunks", side_effect=LocalLLMUnavailableError())
    def test_retrieve_node_propagates_llm_unavailable(self, _mock_ret):
        with self.assertRaises(LocalLLMUnavailableError):
            retrieve_node({"question": "warranty", "doc_ids": [], "trace": []})

    @patch("chat.graph.get_llm")
    def test_rewrite_node_propagates_timeout_and_falls_back_on_empty_reply(self, mock_get_llm):
        mock_get_llm.return_value.invoke.side_effect = httpx.ReadTimeout("timeout")
        with self.assertRaises(LocalLLMTimeoutError):
            rewrite_node({"question": "warranty", "attempts": 0, "trace": []})

        mock_get_llm.return_value.invoke.side_effect = None
        mock_get_llm.return_value.invoke.return_value = AIMessage("   ")
        out = rewrite_node({"question": "warranty", "attempts": 0, "trace": []})
        self.assertEqual(out["question"], "warranty")
        self.assertEqual(out["attempts"], 1)

    @patch("chat.graph.get_llm")
    def test_condense_node_propagates_unavailable_and_falls_back_on_empty(self, mock_get_llm):
        msgs = [AIMessage("hi"), AIMessage("hello"), AIMessage("and price?")]
        mock_get_llm.return_value.invoke.side_effect = httpx.ConnectError("refused")
        with self.assertRaises(LocalLLMUnavailableError):
            condense_node({"messages": msgs, "question": "and price?", "trace": []})

        mock_get_llm.return_value.invoke.side_effect = None
        mock_get_llm.return_value.invoke.return_value = AIMessage("<think>x</think>")
        out = condense_node({"messages": msgs, "question": "and price?", "trace": []})
        self.assertEqual(out["question"], "and price?")

    @patch("chat.graph.get_llm")
    def test_generate_node_raises_on_empty_generation(self, mock_get_llm):
        mock_get_llm.return_value.invoke.return_value = AIMessage("")
        with self.assertRaises(LocalLLMResponseError):
            generate_node({
                "messages": [AIMessage("question")],
                "chunks": [{"text": "ctx", "source": "a.txt"}],
                "trace": [],
            })


class ChatAPIErrorMappingTests(APITestCase):
    def setUp(self):
        self.chat_url = reverse("chat")
        self.health_url = reverse("chat-health")

    @patch("chat.views.ask_ollama")
    def test_error_http_statuses_and_codes(self, mock_ask):
        cases = [
            (RAGValidationError("bad input"), status.HTTP_400_BAD_REQUEST, "invalid_request"),
            (LocalLLMTimeoutError(), status.HTTP_504_GATEWAY_TIMEOUT, "llm_timeout"),
            (LocalLLMModelNotFoundError(), status.HTTP_503_SERVICE_UNAVAILABLE, "llm_model_not_found"),
            (LocalLLMUnavailableError(), status.HTTP_503_SERVICE_UNAVAILABLE, "llm_unavailable"),
            (LocalLLMResponseError(), status.HTTP_502_BAD_GATEWAY, "llm_bad_response"),
        ]
        for exc, expected_status, expected_code in cases:
            mock_ask.side_effect = exc
            resp = self.client.post(self.chat_url, {"message": "hello"}, format="json")
            self.assertEqual(resp.status_code, expected_status)
            self.assertFalse(resp.data["success"])
            self.assertEqual(resp.data["code"], expected_code)
            self.assertFalse(resp.data["external_api"])

    @patch("chat.views.check_ollama_health")
    def test_health_endpoint_statuses(self, mock_health):
        mock_health.return_value = {"status": "ok", "ollama_reachable": True}
        resp_ok = self.client.get(self.health_url)
        self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)

        mock_health.return_value = {"status": "degraded", "ollama_reachable": True}
        resp_deg = self.client.get(self.health_url)
        self.assertEqual(resp_deg.status_code, status.HTTP_200_OK)

        mock_health.return_value = {"status": "unavailable", "ollama_reachable": False}
        resp_down = self.client.get(self.health_url)
        self.assertEqual(resp_down.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
