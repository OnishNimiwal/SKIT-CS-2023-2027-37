"""End-to-end tests of the multi-node workflow (retrieval and the LLM are mocked)."""

import uuid
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from langchain_core.messages import AIMessage

from .services import ask_ollama


def _chunk(text="The warranty lasts 2 years.", source="terms.pdf", chunk=0, score=0.9):
    return {"text": text, "source": source, "doc_id": "1", "chunk": chunk, "score": score}


def _ask(message):
    return ask_ollama(message, thread_id=f"wf-{uuid.uuid4()}")


HAPPY = ["validate", "classify", "condense", "retrieve", "grade", "generate", "finalize"]
RETRY_PREFIX = ["validate", "classify", "condense", "retrieve", "grade", "rewrite", "retrieve", "grade"]


@patch("chat.graph.get_llm")
@patch("chat.graph.retrieve_chunks")
class WorkflowTests(SimpleTestCase):
    def test_happy_path(self, mock_retrieve, mock_get_llm):
        mock_retrieve.return_value = [_chunk()]
        mock_get_llm.return_value.invoke.return_value = AIMessage("It lasts 2 years [1].")

        out = _ask("How long is the warranty?")

        self.assertEqual(out["status"], "answered")
        self.assertEqual(out["workflow"], HAPPY)
        self.assertEqual(out["sources"], ["terms.pdf"])

    def test_small_talk_skips_retrieval_and_llm(self, mock_retrieve, mock_get_llm):
        out = _ask("Thanks!")

        self.assertEqual(out["status"], "smalltalk")
        self.assertEqual(out["workflow"], ["validate", "classify", "smalltalk"])
        self.assertIn("welcome", out["answer"])
        mock_retrieve.assert_not_called()
        mock_get_llm.assert_not_called()

    @override_settings(RAG_MAX_QUESTION_CHARS=10)
    def test_too_long_question_is_rejected(self, mock_retrieve, mock_get_llm):
        out = _ask("x" * 50)

        self.assertEqual(out["status"], "rejected")
        self.assertEqual(out["workflow"], ["validate", "reject"])
        self.assertIn("too long", out["answer"])
        mock_retrieve.assert_not_called()

    def test_empty_retrieval_rewrites_query_and_succeeds(self, mock_retrieve, mock_get_llm):
        mock_retrieve.side_effect = [[], [_chunk()]]
        mock_get_llm.return_value.invoke.side_effect = [
            AIMessage("warranty duration"),
            AIMessage("It lasts 2 years [1]."),
        ]

        out = _ask("How long is the warranty?")

        self.assertEqual(out["status"], "answered")
        self.assertEqual(out["workflow"], RETRY_PREFIX + ["generate", "finalize"])
        self.assertEqual(mock_retrieve.call_args_list[1].args[0], "warranty duration")

    def test_empty_after_retry_returns_not_found(self, mock_retrieve, mock_get_llm):
        mock_retrieve.return_value = []
        mock_get_llm.return_value.invoke.return_value = AIMessage("warranty length")

        out = _ask("How long is the warranty?")

        self.assertEqual(out["status"], "not_found")
        self.assertEqual(out["workflow"], RETRY_PREFIX + ["not_found"])
        self.assertEqual(mock_get_llm.return_value.invoke.call_count, 1)
        self.assertEqual(out["citations"], [])

    def test_weak_context_retries_once_then_still_answers(self, mock_retrieve, mock_get_llm):
        mock_retrieve.return_value = [_chunk(score=0.35)]
        mock_get_llm.return_value.invoke.side_effect = [
            AIMessage("warranty duration"),
            AIMessage("It lasts 2 years [1]."),
        ]

        out = _ask("How long is the warranty?")

        self.assertEqual(out["status"], "answered")
        self.assertEqual(out["workflow"], RETRY_PREFIX + ["generate", "finalize"])

    @override_settings(RAG_MAX_RETRIES=0)
    def test_retries_can_be_disabled(self, mock_retrieve, mock_get_llm):
        mock_retrieve.return_value = []

        out = _ask("How long is the warranty?")

        self.assertEqual(out["status"], "not_found")
        self.assertEqual(
            out["workflow"], ["validate", "classify", "condense", "retrieve", "grade", "not_found"]
        )
        mock_get_llm.assert_not_called()

    def test_only_cited_passages_are_returned(self, mock_retrieve, mock_get_llm):
        mock_retrieve.return_value = [
            _chunk("A text", "a.pdf", 0, 0.9),
            _chunk("B text", "b.pdf", 1, 0.8),
        ]
        mock_get_llm.return_value.invoke.return_value = AIMessage("Only B matters [2].")

        out = _ask("Which file matters?")

        self.assertEqual([c["index"] for c in out["citations"]], [2])
        self.assertEqual(out["sources"], ["b.pdf"])

    def test_all_passages_returned_when_answer_cites_none(self, mock_retrieve, mock_get_llm):
        mock_retrieve.return_value = [
            _chunk("A text", "a.pdf", 0, 0.9),
            _chunk("B text", "b.pdf", 1, 0.8),
        ]
        mock_get_llm.return_value.invoke.return_value = AIMessage("Plain answer.")

        out = _ask("Which file matters?")

        self.assertEqual(len(out["citations"]), 2)
        self.assertEqual(out["sources"], ["a.pdf", "b.pdf"])

    def test_follow_up_is_condensed_in_same_thread(self, mock_retrieve, mock_get_llm):
        mock_retrieve.return_value = [_chunk()]
        mock_get_llm.return_value.invoke.side_effect = [
            AIMessage("It lasts 2 years [1]."),   # turn 1 answer
            AIMessage("What is the warranty price?"),  # turn 2 condense
            AIMessage("It costs nothing [1]."),   # turn 2 answer
        ]
        tid = f"wf-{uuid.uuid4()}"

        ask_ollama("How long is the warranty?", thread_id=tid)
        out = ask_ollama("and the price?", thread_id=tid)

        self.assertEqual(out["workflow"], HAPPY)
        self.assertEqual(mock_retrieve.call_args_list[1].args[0], "What is the warranty price?")