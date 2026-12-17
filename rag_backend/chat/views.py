# from rest_framework.views import APIView
# from rest_framework.response import Response
# from rest_framework import status

# from .serializers import ChatSerializer
# from .services import ask_ollama


# class ChatAPIView(APIView):
#     def post(self, request):
#         serializer = ChatSerializer(data=request.data)
#         serializer.is_valid(raise_exception=True)
#         data = serializer.validated_data
#         try:
#             out = ask_ollama(data["message"], data["thread_id"], data["document_ids"])
#             return Response({
#                 "success": True,
#                 "response": out["answer"],
#                 "sources": out["sources"],
#                 "citations": out["citations"],
#                 "model": "local-ollama",
#                 "external_api": False,
#                 "thread_id": data["thread_id"],
#             })
#         except Exception:
#             return Response({
#                 "success": False,
#                 "error": "Local AI server is unavailable.",
#             }, status=status.HTTP_503_SERVICE_UNAVAILABLE)


import logging

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .errors import RAGError
from .llm import check_ollama_health
from .serializers import ChatSerializer
from .services import ask_ollama

logger = logging.getLogger(__name__)


class ChatAPIView(APIView):
    def post(self, request):
        serializer = ChatSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            out = ask_ollama(data["message"], data["thread_id"], data["document_ids"])
            return Response({
                "success": True,
                "response": out["answer"],
                "status": out["status"],
                "sources": out["sources"],
                "citations": out["citations"],
                "workflow": out["workflow"],
                "model": "local-ollama",
                "model_name": out.get("model", ""),
                "latency_ms": out.get("latency_ms"),
                "external_api": False,
                "thread_id": data["thread_id"],
            })
        except RAGError as exc:
            logger.warning("ChatAPIView RAGError (%s): %s", exc.code, exc.message)
            payload = {
                "success": False,
                "error": exc.message,
                "code": exc.code,
                "external_api": False,
            }
            if exc.details:
                payload["details"] = exc.details
            return Response(payload, status=exc.http_status)
        except Exception as exc:
            logger.exception("ChatAPIView unexpected error: %s", exc)
            return Response({
                "success": False,
                "error": "Local AI server is unavailable.",
                "code": "llm_unavailable",
                "external_api": False,
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)


class LLMHealthView(APIView):
    """GET /api/chat/health/ — reports local Ollama, model, and vector store readiness."""

    def get(self, request):
        health = check_ollama_health()
        http_status = (
            status.HTTP_200_OK
            if health["status"] in ("ok", "degraded")
            else status.HTTP_503_SERVICE_UNAVAILABLE
        )
        return Response(health, status=http_status)