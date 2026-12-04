"""Updated documents/urls.py — adds /search/ and /search/stats/ endpoints."""

from django.urls import path
from .views import DocumentListCreateView, DocumentDetailView
from .search_views import SearchStatsView, UnifiedSearchView

urlpatterns = [
    # List all documents / upload new document
    path("",      DocumentListCreateView.as_view(), name="document-list-create"),

    # Retrieve or delete a single document
    path("<int:pk>/", DocumentDetailView.as_view(), name="document-detail"),

    # ── Cross-format semantic search & corpus stats ─────────────────────────
    # GET  /api/documents/search/?q=query&formats=PDF,CSV&top_k=10
    # POST /api/documents/search/  {"query": "...", "formats": "PDF,CSV"}
    path("search/", UnifiedSearchView.as_view(), name="document-unified-search"),
    path("search/stats/", SearchStatsView.as_view(), name="document-search-stats"),
]
