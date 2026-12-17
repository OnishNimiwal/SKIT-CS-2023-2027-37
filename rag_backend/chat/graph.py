# """LangGraph query-processing flow:

# START -> condense -> retrieve -> (generate | not_found) -> END
# """

# import re
# from functools import lru_cache

# from django.conf import settings
# from langchain_core.messages import AIMessage, SystemMessage
# from langchain_ollama import ChatOllama
# from langgraph.checkpoint.memory import MemorySaver
# from langgraph.graph import END, START, MessagesState, StateGraph

# from .context import fit_chunks_to_budget, trim_history
# from .prompts import NOT_FOUND, build_condense_prompt, build_system_prompt
# from .retrieval import retrieve_chunks

# _THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


# def strip_think(text: str) -> str:
#     """Remove Qwen3-style <think>...</think> reasoning blocks."""
#     return _THINK_RE.sub("", text).strip()


# class RAGState(MessagesState):
#     doc_ids: list[str]
#     question: str
#     chunks: list[dict]
#     sources: list[str]
#     citations: list[dict]


# @lru_cache(maxsize=1)
# def get_llm() -> ChatOllama:
#     return ChatOllama(
#         model=settings.OLLAMA_MODEL,
#         base_url=settings.OLLAMA_URL,   # local Ollama only
#         temperature=0.2,
#         client_kwargs={"timeout": 120},
#     )


# def condense_node(state: RAGState):
#     """Rewrite follow-up questions into standalone ones."""
#     msgs = state["messages"]
#     question = msgs[-1].content
#     if len(msgs) < 3:  # first turn, nothing to resolve
#         return {"question": question}
#     history = trim_history(msgs[:-1], max_messages=6, max_chars=2000)
#     rewritten = strip_think(
#         get_llm().invoke(build_condense_prompt(history, question)).content
#     )
#     return {"question": rewritten or question}


# def retrieve_node(state: RAGState):
#     """Retrieve relevant chunks and fit them to the context budget."""
#     try:
#         chunks = retrieve_chunks(state["question"], state.get("doc_ids") or None)
#     except Exception:
#         chunks = []  # chat still responds if the vector DB is empty/unavailable
#     chunks = fit_chunks_to_budget(chunks)
#     return {
#         "chunks": chunks,
#         "sources": sorted({c["source"] for c in chunks}),
#         "citations": [
#             {
#                 "index": i,
#                 "source": c["source"],
#                 "chunk": c["chunk"],
#                 "score": c["score"],
#                 "snippet": c["text"][:200],
#             }
#             for i, c in enumerate(chunks, start=1)
#         ],
#     }


# def route(state: RAGState) -> str:
#     return "generate" if state["chunks"] else "not_found"


# def generate_node(state: RAGState):
#     """Build the prompt from retrieved chunks and recent history, then answer."""
#     history = trim_history(state["messages"])
#     system = SystemMessage(build_system_prompt(state["chunks"]))
#     reply = get_llm().invoke([system, *history])
#     return {"messages": [AIMessage(strip_think(reply.content))]}


# def not_found_node(state: RAGState):
#     return {"messages": [AIMessage(NOT_FOUND)], "sources": [], "citations": []}


# @lru_cache(maxsize=1)
# def get_graph():
#     b = StateGraph(RAGState)
#     b.add_node("condense", condense_node)
#     b.add_node("retrieve", retrieve_node)
#     b.add_node("generate", generate_node)
#     b.add_node("not_found", not_found_node)

#     b.add_edge(START, "condense")
#     b.add_edge("condense", "retrieve")
#     b.add_conditional_edges(
#         "retrieve", route, {"generate": "generate", "not_found": "not_found"}
#     )
#     b.add_edge("generate", END)
#     b.add_edge("not_found", END)

#     # In-memory checkpointer: works offline, per process.
#     return b.compile(checkpointer=MemorySaver())



"""Multi-node LangGraph RAG workflow.

START -> validate --invalid--> reject -------------------------------> END
            |
            ok
            v
         classify --small talk--> smalltalk ---------------------------> END
            |
           rag
            v
         condense -> retrieve -> grade --good (or weak, no retries)--> generate -> finalize -> END
                        ^           |
                        |           +--weak/empty, retries left--> rewrite --+
                        +----------------------------------------------------+
                                    |
                                    +--empty, no retries left--> not_found --> END

Every node appends its name to `trace`, which the API returns as `workflow`.
"""

import logging
from functools import lru_cache

from langchain_core.messages import AIMessage, SystemMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph

from .citations import select_citations
from .context import fit_chunks_to_budget, trim_history
from .errors import LocalLLMError, LocalLLMResponseError, RetrievalError
from .grading import clean_query, decide_next_step, grade_chunks
from .guards import classify_question, smalltalk_reply, validate_question
from .llm import get_llm, invoke_llm, strip_think
from .prompts import (
    NOT_FOUND,
    build_condense_prompt,
    build_rewrite_prompt,
    build_system_prompt,
)
from .retrieval import retrieve_chunks

logger = logging.getLogger(__name__)


class RAGState(MessagesState):
    doc_ids: list[str]
    question: str
    route: str          # "rag" | "smalltalk"
    status: str         # "rejected" | "smalltalk" | "answered" | "not_found"
    verdict: str        # "good" | "weak" | "empty"
    attempts: int       # query rewrites used this turn
    chunks: list[dict]
    sources: list[str]
    citations: list[dict]
    trace: list[str]


def _trace(state: RAGState, name: str) -> list[str]:
    return [*state.get("trace", []), name]


# ---------------------------------------------------------------- nodes

def validate_node(state: RAGState):
    """First node of every turn: check the question and reset per-turn state."""
    question = str(state["messages"][-1].content).strip()
    ok, _ = validate_question(question)
    return {
        "question": question,
        "status": "" if ok else "rejected",
        "route": "",
        "verdict": "",
        "attempts": 0,
        "chunks": [],
        "sources": [],
        "citations": [],
        "trace": ["validate"],
    }


def reject_node(state: RAGState):
    _, message = validate_question(state["question"])
    return {
        "messages": [AIMessage(message)],
        "status": "rejected",
        "trace": _trace(state, "reject"),
    }


def classify_node(state: RAGState):
    return {"route": classify_question(state["question"]), "trace": _trace(state, "classify")}


def smalltalk_node(state: RAGState):
    return {
        "messages": [AIMessage(smalltalk_reply(state["question"]))],
        "status": "smalltalk",
        "trace": _trace(state, "smalltalk"),
    }


def condense_node(state: RAGState):
    """Rewrite follow-up questions into standalone ones."""
    msgs = state["messages"]
    question = state["question"]
    if len(msgs) >= 3:  # there is earlier conversation to resolve against
        history = trim_history(msgs[:-1], max_messages=6, max_chars=2000)
        try:
            rewritten = invoke_llm(build_condense_prompt(history, question), llm=get_llm())
            question = rewritten or question
        except LocalLLMResponseError as exc:
            logger.warning("Condense step returned empty output; keeping original question: %s", exc)
    return {"question": question, "trace": _trace(state, "condense")}


def retrieve_node(state: RAGState):
    """Retrieve relevant chunks and fit them to the context budget."""
    try:
        chunks = retrieve_chunks(
            state["question"],
            state.get("doc_ids") or None,
            raise_on_error=True,
        )
    except (LocalLLMError, RetrievalError):
        raise
    except TypeError as exc:
        if "raise_on_error" in str(exc):
            chunks = retrieve_chunks(state["question"], state.get("doc_ids") or None)
        else:
            logger.warning("Retrieval TypeError; degrading to empty context: %s", exc)
            chunks = []
    except Exception as exc:
        logger.warning("Unexpected retrieval failure; degrading to empty context: %s", exc)
        chunks = []
    chunks = fit_chunks_to_budget(chunks)
    return {
        "chunks": chunks,
        "sources": sorted({c["source"] for c in chunks}),
        "citations": [
            {
                "index": i,
                "source": c["source"],
                "chunk": c["chunk"],
                "score": c["score"],
                "snippet": c["text"][:200],
            }
            for i, c in enumerate(chunks, start=1)
        ],
        "trace": _trace(state, "retrieve"),
    }


def grade_node(state: RAGState):
    return {"verdict": grade_chunks(state["chunks"]), "trace": _trace(state, "grade")}


def rewrite_node(state: RAGState):
    """Weak or empty retrieval: rewrite the query as search keywords and try again."""
    question = state["question"]
    try:
        raw = invoke_llm(build_rewrite_prompt(question), llm=get_llm())
        rewritten = clean_query(raw, fallback=question)
    except LocalLLMResponseError as exc:
        logger.warning("Rewrite step returned empty output; keeping query: %s", exc)
        rewritten = question
    return {
        "question": rewritten,
        "attempts": state["attempts"] + 1,
        "trace": _trace(state, "rewrite"),
    }


def generate_node(state: RAGState):
    """Build the prompt from retrieved chunks and recent history, then answer."""
    history = trim_history(state["messages"])
    system = SystemMessage(build_system_prompt(state["chunks"]))
    answer = invoke_llm([system, *history], llm=get_llm())
    return {"messages": [AIMessage(answer)], "trace": _trace(state, "generate")}


def finalize_node(state: RAGState):
    """Keep only the passages the answer actually cites."""
    answer = state["messages"][-1].content
    citations = select_citations(answer, state["citations"])
    return {
        "citations": citations,
        "sources": sorted({c["source"] for c in citations}),
        "status": "answered",
        "trace": _trace(state, "finalize"),
    }


def not_found_node(state: RAGState):
    return {
        "messages": [AIMessage(NOT_FOUND)],
        "sources": [],
        "citations": [],
        "status": "not_found",
        "trace": _trace(state, "not_found"),
    }


# -------------------------------------------------------------- routing

def route_after_validate(state: RAGState) -> str:
    return "reject" if state["status"] == "rejected" else "classify"


def route_after_classify(state: RAGState) -> str:
    return "smalltalk" if state["route"] == "smalltalk" else "condense"


def route_after_grade(state: RAGState) -> str:
    return decide_next_step(state["verdict"], state["attempts"])


@lru_cache(maxsize=1)
def get_graph():
    b = StateGraph(RAGState)
    for name, fn in [
        ("validate", validate_node),
        ("reject", reject_node),
        ("classify", classify_node),
        ("smalltalk", smalltalk_node),
        ("condense", condense_node),
        ("retrieve", retrieve_node),
        ("grade", grade_node),
        ("rewrite", rewrite_node),
        ("generate", generate_node),
        ("finalize", finalize_node),
        ("not_found", not_found_node),
    ]:
        b.add_node(name, fn)

    b.add_edge(START, "validate")
    b.add_conditional_edges(
        "validate", route_after_validate, {"reject": "reject", "classify": "classify"}
    )
    b.add_conditional_edges(
        "classify", route_after_classify, {"smalltalk": "smalltalk", "condense": "condense"}
    )
    b.add_edge("condense", "retrieve")
    b.add_edge("retrieve", "grade")
    b.add_conditional_edges(
        "grade",
        route_after_grade,
        {"generate": "generate", "rewrite": "rewrite", "not_found": "not_found"},
    )
    b.add_edge("rewrite", "retrieve")
    b.add_edge("generate", "finalize")
    for terminal in ("reject", "smalltalk", "finalize", "not_found"):
        b.add_edge(terminal, END)

    # In-memory checkpointer: works offline, per process.
    return b.compile(checkpointer=MemorySaver())