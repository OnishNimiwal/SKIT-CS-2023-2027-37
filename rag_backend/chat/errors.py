"""Structured error types and exception classification for rag_backend."""

from __future__ import annotations

import httpx
import ollama
import requests


class RAGError(Exception):
    """Base error for the RAG backend with HTTP mapping metadata."""

    code: str = "rag_error"
    http_status: int = 500
    default_message: str = "An unexpected RAG processing error occurred."

    def __init__(
        self,
        message: str | None = None,
        *,
        details: str | None = None,
        code: str | None = None,
        http_status: int | None = None,
    ) -> None:
        self.message = message or self.default_message
        self.details = details or ""
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        super().__init__(self.message)


class RAGValidationError(RAGError):
    """Raised when user input or request parameters are invalid."""

    code = "invalid_request"
    http_status = 400
    default_message = "Invalid request parameters."


class LocalLLMError(RAGError):
    """Base error for local Ollama LLM and embedding failures."""

    code = "llm_error"
    http_status = 503
    default_message = "Local AI server is unavailable."


class LocalLLMConfigurationError(LocalLLMError):
    """Raised when local LLM configuration violates privacy or validity rules."""

    code = "llm_configuration_error"
    http_status = 500
    default_message = "Local AI server configuration is invalid."


class LocalLLMUnavailableError(LocalLLMError):
    """Raised when the local Ollama server cannot be reached."""

    code = "llm_unavailable"
    http_status = 503
    default_message = "Local AI server is unavailable."


class LocalLLMTimeoutError(LocalLLMError):
    """Raised when a local Ollama request exceeds the configured timeout."""

    code = "llm_timeout"
    http_status = 504
    default_message = "Local AI server timed out while generating a response."


class LocalLLMModelNotFoundError(LocalLLMError):
    """Raised when the requested Ollama model is not installed locally."""

    code = "llm_model_not_found"
    http_status = 503
    default_message = "Configured local AI model is not available on the Ollama server."


class LocalLLMResponseError(LocalLLMError):
    """Raised when Ollama returns an empty, malformed, or server-error response."""

    code = "llm_bad_response"
    http_status = 502
    default_message = "Local AI server returned an invalid or empty response."


class RetrievalError(RAGError):
    """Raised when vector store retrieval fails unexpectedly."""

    code = "retrieval_unavailable"
    http_status = 503
    default_message = "Document retrieval service is unavailable."


def _iter_exception_chain(exc: BaseException):
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def classify_llm_exception(exc: BaseException, model_name: str = "") -> LocalLLMError:
    """Map transport, timeout, and Ollama SDK exceptions to typed LocalLLMError."""
    if isinstance(exc, LocalLLMError):
        return exc

    for err in _iter_exception_chain(exc):
        if isinstance(err, LocalLLMError):
            return err

        if isinstance(err, (httpx.TimeoutException, requests.exceptions.Timeout, TimeoutError)):
            return LocalLLMTimeoutError(
                details=str(err),
            )

        if isinstance(
            err,
            (
                httpx.ConnectError,
                httpx.NetworkError,
                requests.exceptions.ConnectionError,
                ConnectionError,
                OSError,
            ),
        ):
            # OSError covers socket / connection refused errors; check message if not TimeoutError
            if isinstance(err, OSError) and not isinstance(err, ConnectionError):
                msg_low = str(err).lower()
                if not any(
                    tok in msg_low
                    for tok in ("connection", "refused", "unreachable", "name or service", "nodename", "getaddrinfo")
                ):
                    continue
            return LocalLLMUnavailableError(details=str(err))

        if isinstance(err, ollama.ResponseError):
            status_code = getattr(err, "status_code", None)
            err_text = str(err)
            if status_code == 404 or "not found" in err_text.lower():
                hint = f" Model '{model_name}' was not found." if model_name else ""
                return LocalLLMModelNotFoundError(
                    f"Configured local AI model is not available on the Ollama server.{hint}".strip(),
                    details=err_text,
                )
            if status_code is not None and status_code >= 500:
                return LocalLLMResponseError(
                    "Local AI server encountered an internal error.",
                    details=err_text,
                )
            return LocalLLMResponseError(
                "Local AI server rejected the request.",
                details=err_text,
            )

        if isinstance(err, httpx.HTTPStatusError):
            status_code = err.response.status_code if err.response is not None else None
            if status_code == 404:
                hint = f" Model '{model_name}' was not found." if model_name else ""
                return LocalLLMModelNotFoundError(
                    f"Configured local AI model is not available on the Ollama server.{hint}".strip(),
                    details=str(err),
                )
            return LocalLLMResponseError(details=str(err))

    # Fallback inspection by message text for wrapped SDK errors
    msg_low = str(exc).lower()
    if "timed out" in msg_low or "timeout" in msg_low:
        return LocalLLMTimeoutError(details=str(exc))
    if "model" in msg_low and "not found" in msg_low:
        hint = f" Model '{model_name}' was not found." if model_name else ""
        return LocalLLMModelNotFoundError(
            f"Configured local AI model is not available on the Ollama server.{hint}".strip(),
            details=str(exc),
        )
    if any(tok in msg_low for tok in ("connection refused", "connecterror", "failed to connect", "unreachable")):
        return LocalLLMUnavailableError(details=str(exc))

    return LocalLLMUnavailableError(details=str(exc))
