"""Local on-premise Ollama LLM integration, response extraction, and health checks."""

from __future__ import annotations

import ipaddress
import logging
import re
from functools import lru_cache
from typing import Any
from urllib.parse import urlparse

import httpx
from django.conf import settings
from langchain_ollama import ChatOllama

from .errors import (
    LocalLLMConfigurationError,
    LocalLLMError,
    LocalLLMResponseError,
    classify_llm_exception,
)

logger = logging.getLogger(__name__)

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_UNCLOSED_THINK_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)
_LOCAL_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_LOCAL_SUFFIXES = (".local", ".lan", ".internal", ".localhost")


def validate_local_ollama_url(url: str) -> str:
    """
    Validate that OLLAMA_URL is well-formed and, unless ALLOW_EXTERNAL_AI is True,
    points only to a local/private/on-premise host.
    """
    cleaned = (url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise LocalLLMConfigurationError(
            f"Invalid OLLAMA_URL '{url}': must include http:// or https:// and a host."
        )

    if getattr(settings, "ALLOW_EXTERNAL_AI", False):
        return cleaned

    host = parsed.hostname.lower()
    if host in _LOCAL_HOSTNAMES or host.endswith(_LOCAL_SUFFIXES):
        return cleaned

    # Single-label hostnames (e.g. Docker Compose service name "ollama")
    if "." not in host and ":" not in host:
        return cleaned

    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return cleaned
    except ValueError:
        pass

    raise LocalLLMConfigurationError(
        f"External AI host '{host}' is blocked because ALLOW_EXTERNAL_AI is False."
    )


def resolve_reasoning_flag(model: str) -> bool | None:
    """
    Return the Ollama `think` flag only for models known to support reasoning.
    Non-thinking models receive None so Ollama does not reject the parameter.
    """
    think_setting = getattr(settings, "OLLAMA_THINK", False)
    if think_setting is None:
        return None
    thinking_models = getattr(settings, "OLLAMA_THINKING_MODELS", ["qwen3", "deepseek-r1"])
    base_name = (model or "").split(":")[0].strip().lower()
    if base_name in {m.lower() for m in thinking_models}:
        return bool(think_setting)
    return None


def strip_think(text: str) -> str:
    """Remove Qwen3-style <think>...</think> reasoning blocks and dangling <think> tails."""
    if not text:
        return ""
    cleaned = _THINK_RE.sub("", text)
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    return cleaned.strip()


def extract_response_text(reply: Any) -> str:
    """Extract plain text from a LangChain AIMessage, dict, list of blocks, or string."""
    if reply is None:
        return ""
    content = getattr(reply, "content", reply)
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        return "\n".join(parts)
    return str(content)


def build_chat_ollama() -> ChatOllama:
    """Build a configured local ChatOllama client."""
    base_url = validate_local_ollama_url(getattr(settings, "OLLAMA_URL", "http://127.0.0.1:11434"))
    model = getattr(settings, "OLLAMA_MODEL", "qwen3:4b")
    timeout = float(getattr(settings, "OLLAMA_TIMEOUT", 120))
    temperature = float(getattr(settings, "OLLAMA_TEMPERATURE", 0.2))
    keep_alive = getattr(settings, "OLLAMA_KEEP_ALIVE", "30m")
    num_ctx = getattr(settings, "OLLAMA_NUM_CTX", None)
    reasoning = resolve_reasoning_flag(model)

    kwargs: dict[str, Any] = {
        "model": model,
        "base_url": base_url,
        "temperature": temperature,
        "keep_alive": keep_alive,
        "client_kwargs": {"timeout": timeout},
    }
    if reasoning is not None:
        kwargs["reasoning"] = reasoning
    if num_ctx is not None:
        kwargs["num_ctx"] = int(num_ctx)

    return ChatOllama(**kwargs)


@lru_cache(maxsize=1)
def get_llm() -> ChatOllama:
    """Cached singleton ChatOllama instance for the active local configuration."""
    return build_chat_ollama()


def reset_llm_cache() -> None:
    """Clear the cached ChatOllama instance (useful after settings changes or in tests)."""
    get_llm.cache_clear()


def invoke_llm(
    messages: Any,
    llm: Any = None,
    *,
    allow_empty: bool = False,
) -> str:
    """
    Invoke the local LLM and return clean generated text.
    Translates transport, timeout, model-missing, and empty-output failures into
    typed LocalLLMError subclasses.
    """
    client = llm if llm is not None else get_llm()
    model_name = getattr(client, "model", getattr(settings, "OLLAMA_MODEL", ""))
    try:
        reply = client.invoke(messages)
    except LocalLLMError:
        raise
    except Exception as exc:
        logger.warning("Local LLM invocation failed (model=%s): %s", model_name, exc)
        raise classify_llm_exception(exc, model_name=str(model_name)) from exc

    raw_text = extract_response_text(reply)
    cleaned = strip_think(raw_text)
    if not cleaned and not allow_empty:
        raise LocalLLMResponseError(
            "Local AI model returned an empty response.",
            details=f"model={model_name!r}",
        )
    return cleaned


def _model_is_installed(target: str, installed_names: list[str]) -> bool:
    """Check whether `target` (e.g. 'nomic-embed-text' or 'qwen3:4b') matches an installed tag."""
    if not target:
        return False
    target_low = target.strip().lower()
    installed_low = {name.strip().lower() for name in installed_names if name}
    if target_low in installed_low:
        return True
    if ":" not in target_low and f"{target_low}:latest" in installed_low:
        return True
    return False


def check_ollama_health() -> dict[str, Any]:
    """Probe the local Ollama server, configured models, and ChromaDB readiness."""
    raw_url = getattr(settings, "OLLAMA_URL", "http://127.0.0.1:11434")
    chat_model = getattr(settings, "OLLAMA_MODEL", "qwen3:4b")
    embed_model = getattr(settings, "OLLAMA_EMBED_MODEL", "nomic-embed-text")
    timeout = float(getattr(settings, "OLLAMA_HEALTH_TIMEOUT", 3.0))

    payload: dict[str, Any] = {
        "status": "unavailable",
        "ollama_reachable": False,
        "ollama_url": raw_url,
        "model": chat_model,
        "model_available": False,
        "embed_model": embed_model,
        "embed_model_available": False,
        "available_models": [],
        "vector_db_ready": False,
        "vector_db_chunks": None,
        "external_api": False,
        "error": None,
    }

    try:
        base_url = validate_local_ollama_url(raw_url)
        payload["ollama_url"] = base_url
    except LocalLLMConfigurationError as exc:
        payload["status"] = "misconfigured"
        payload["error"] = exc.message
        return payload

    try:
        resp = httpx.get(f"{base_url}/api/tags", timeout=timeout)
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        models = [
            str(m.get("name", ""))
            for m in data.get("models", [])
            if isinstance(m, dict) and m.get("name")
        ]
        payload["ollama_reachable"] = True
        payload["available_models"] = models
        payload["model_available"] = _model_is_installed(chat_model, models)
        payload["embed_model_available"] = _model_is_installed(embed_model, models)
    except Exception as exc:
        classified = classify_llm_exception(exc, model_name=chat_model)
        payload["error"] = classified.message
        return payload

    try:
        from .rag import get_vectorstore

        vs = get_vectorstore()
        collection = getattr(vs, "_collection", None)
        if collection is not None and hasattr(collection, "count"):
            payload["vector_db_chunks"] = int(collection.count())
        payload["vector_db_ready"] = True
    except Exception as exc:
        logger.warning("Vector DB health check failed: %s", exc)
        payload["vector_db_ready"] = False

    if payload["model_available"] and payload["embed_model_available"] and payload["vector_db_ready"]:
        payload["status"] = "ok"
    else:
        payload["status"] = "degraded"
        missing = []
        if not payload["model_available"]:
            missing.append(f"chat model '{chat_model}'")
        if not payload["embed_model_available"]:
            missing.append(f"embedding model '{embed_model}'")
        if not payload["vector_db_ready"]:
            missing.append("vector store")
        if missing:
            payload["error"] = "Missing or unready: " + ", ".join(missing)

    return payload
