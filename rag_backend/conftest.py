"""
conftest.py — pytest bootstrap for rag_backend tests.

Configures a minimal Django environment so tests can run without
a full server setup. Only needed for offline unit tests that import
from chat.* or documents.*

If Django is not installed, unit tests that don't need it still run.
"""

import os
import sys
from pathlib import Path

# ── Add rag_backend to sys.path so "chat.*" imports work ─────────────────────
RAG_BACKEND = Path(__file__).resolve().parent
if str(RAG_BACKEND) not in sys.path:
    sys.path.insert(0, str(RAG_BACKEND))

# ── Bootstrap minimal Django settings ────────────────────────────────────────
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

try:
    import django
    django.setup()
except Exception:
    # Django not installed — API-level tests will be skipped automatically
    pass


def pytest_configure(config):
    """Ensure Django test database is initialized for pytest sessions."""
    try:
        from django.test.utils import setup_databases, setup_test_environment

        setup_test_environment()
        config._django_db_cfg = setup_databases(verbosity=0, interactive=False)
    except Exception:
        config._django_db_cfg = None


def pytest_unconfigure(config):
    """Tear down Django test database created during pytest_configure."""
    old_cfg = getattr(config, "_django_db_cfg", None)
    if old_cfg is not None:
        try:
            from django.test.utils import teardown_databases, teardown_test_environment

            teardown_databases(old_cfg, verbosity=0)
            teardown_test_environment()
        except Exception:
            pass
