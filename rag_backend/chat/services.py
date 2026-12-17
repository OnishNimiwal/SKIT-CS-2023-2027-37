# from langchain_core.messages import HumanMessage

# from .graph import get_graph


# def ask_ollama(
#     message: str,
#     thread_id: str = "default",
#     doc_ids: list[str] | None = None,
# ) -> dict:
#     """
#     Runs the question through the LangGraph RAG workflow.
#     Strictly uses the local on-premise Ollama instance without external AI fallback.
#     """
#     result = get_graph().invoke(
#         {"messages": [HumanMessage(message)], "doc_ids": doc_ids or []},
#         config={"configurable": {"thread_id": thread_id}},
#     )
#     return {
#         "answer": result["messages"][-1].content,
#         "sources": result.get("sources", []),
#         "citations": result.get("citations", []),
#     }

import time

from django.conf import settings
from langchain_core.messages import HumanMessage

from .errors import RAGError, RAGValidationError, classify_llm_exception
from .graph import get_graph


def ask_ollama(
    message: str,
    thread_id: str = "default",
    doc_ids: list[str] | None = None,
) -> dict:
    """
    Runs the question through the LangGraph RAG workflow.
    Strictly uses the local on-premise Ollama instance without external AI fallback.
    """
    if not isinstance(message, str):
        raise RAGValidationError("Question must be a string.")
    if doc_ids is not None and not isinstance(doc_ids, (list, tuple)):
        raise RAGValidationError("document_ids must be a list of document IDs.")

    normalized_doc_ids = [str(d) for d in (doc_ids or []) if str(d).strip()]
    t0 = time.perf_counter()
    try:
        result = get_graph().invoke(
            {"messages": [HumanMessage(message)], "doc_ids": normalized_doc_ids},
            config={"configurable": {"thread_id": thread_id or "default"}},
        )
    except RAGError:
        raise
    except Exception as exc:
        raise classify_llm_exception(
            exc, model_name=getattr(settings, "OLLAMA_MODEL", "")
        ) from exc

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    messages = result.get("messages") or []
    answer = str(messages[-1].content) if messages else ""

    return {
        "answer": answer,
        "sources": result.get("sources", []),
        "citations": result.get("citations", []),
        "status": result.get("status", ""),
        "workflow": result.get("trace", []),
        "model": getattr(settings, "OLLAMA_MODEL", "qwen3:4b"),
        "latency_ms": latency_ms,
    }