from django.urls import path
from .views import ChatAPIView, LLMHealthView

urlpatterns = [
    path("", ChatAPIView.as_view(), name="chat"),
    path("health/", LLMHealthView.as_view(), name="chat-health"),
]
