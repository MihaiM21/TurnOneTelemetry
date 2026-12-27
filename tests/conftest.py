"""Shared pytest fixtures.

NOTE: this module sets environment variables BEFORE importing any `src.*`
module. `src.core.config.settings` is a cached, module-level instance, so we
must seed the environment first.
"""
from __future__ import annotations

import os

# ---- Environment seeding (must run before any `src` import) ------------------
# Explicit assignment (not setdefault) so we override values from any local .env
os.environ["MPLBACKEND"] = "Agg"
os.environ["ENVIRONMENT"] = "testing"
os.environ["MONGODB_PASSWORD"] = "test-password"
os.environ["API_SECRET_KEY"] = "test-secret-key-do-not-use-in-prod"
os.environ["ALLOWED_API_KEYS"] = "test-standard-key,another-standard-key,test-premium-key"
os.environ["PREMIUM_API_KEYS"] = "test-premium-key"
os.environ["DOCS_USERNAME"] = "testdocs"
os.environ["DOCS_PASSWORD"] = "testpw"
os.environ["DOCS_AUTH_ALWAYS"] = "false"
os.environ["ENABLE_BACKGROUND_PROCESSOR"] = "false"
os.environ["ENABLE_CIRCUITS_SYNC"] = "false"
os.environ["AUTO_DERIVE_CIRCUITS"] = "false"
# Keep unit tests fully offline and deterministic: never touch a real Redis.
# Otherwise a warm response cache leaks state across tests (e.g. a shared
# livetiming stream key served stale data between fixtures).
os.environ["ENABLE_RESPONSE_CACHE"] = "false"
os.environ["FASTF1_CACHE_DIR"] = "./cache"
os.environ["LOG_LEVEL"] = "WARNING"
os.environ["LOG_FILE"] = "logs/test.log"
os.environ["SENTRY_DSN"] = ""
os.environ["F1_PROXY_BASE_URL"] = ""
os.environ["F1TV_PRIVATE_MODE"] = "false"
os.environ["DATA_SOURCES"] = "archive,feed,openf1"
# No test may reach api.openf1.org by accident; OpenF1 tests enable it with mocked responses.
os.environ["OPENF1_FALLBACK"] = "false"
os.environ["OPENF1_MIN_INTERVAL_S"] = "0"
os.environ["OPENF1_MAX_PER_MINUTE"] = "0"

# ---- Stdlib / third-party ---------------------------------------------------
from typing import Iterator
from unittest.mock import MagicMock

import mongomock
import pytest
from fastapi.testclient import TestClient


# ---- Pre-import patches ------------------------------------------------------
# Patch pymongo.MongoClient so any module that imports it picks up mongomock.
# This must happen before src.repositories.mongo is imported.
import pymongo  # noqa: E402

_real_mongo_client = pymongo.MongoClient


def _mongomock_factory(*args, **kwargs):
    # ServerApi kwarg isn't supported by mongomock; strip it.
    kwargs.pop("server_api", None)
    return mongomock.MongoClient(*args, **kwargs)


pymongo.MongoClient = _mongomock_factory  # type: ignore[assignment]
import pymongo.mongo_client  # noqa: E402
pymongo.mongo_client.MongoClient = _mongomock_factory  # type: ignore[assignment]


# ---- Fixtures ----------------------------------------------------------------
@pytest.fixture
def settings_obj():
    """Return the live settings object (configured from env above)."""
    from src.core.config import settings
    return settings


@pytest.fixture
def stub_processor(monkeypatch):
    """Replace background processor with a stub so /api/health is testable
    without spinning up workers or hitting Mongo."""
    from src.workers import processor as proc_module

    fake = MagicMock()
    fake.running = False
    fake.processed_sessions = set()
    monkeypatch.setattr(proc_module, "_processor", fake)
    return fake


@pytest.fixture
def app(monkeypatch, stub_processor):
    """Construct a fresh FastAPI app for the test.

    Lifespan is suppressed by using TestClient without `with` semantics in the
    `client` fixture (TestClient runs lifespan on enter; we skip it here by
    not entering a context manager when not needed).
    """
    # Reset slowapi limiter singleton between tests so init_limiter rebuilds.
    from src.core.security import rate_limiting as rl
    monkeypatch.setattr(rl, "_limiter_instance", None)

    from src.api.app import create_app
    return create_app()


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    """TestClient that DOES NOT trigger lifespan (no background processor,
    no real Mongo connection attempt)."""
    # Pass raise_server_exceptions=True so we surface bugs.
    test_client = TestClient(app, raise_server_exceptions=True)
    yield test_client


@pytest.fixture
def disable_rate_limit(app):
    """Disable slowapi enforcement for the duration of the test."""
    app.state.limiter.enabled = False
    yield
    app.state.limiter.enabled = True


@pytest.fixture
def auth_headers():
    """Header factory: auth_headers() → standard, auth_headers('premium') → premium."""
    def _make(tier: str = "standard") -> dict:
        if tier == "premium":
            return {"X-API-Key": "test-premium-key"}
        if tier == "invalid":
            return {"X-API-Key": "definitely-not-a-real-key"}
        return {"X-API-Key": "test-standard-key"}
    return _make


@pytest.fixture(autouse=True)
def _clear_season_event_caches():
    """Reset the process-wide season-events caches between tests.

    ``src/ingestion/reference.py`` memoizes built season calendars in a
    module-level TTL cache. They are correct in production (one process, real
    data, short TTL) but leak across tests: a test that resolves, say, 2024
    populates the cache, and a later test that mocks the 2024 Index.json with
    ``responses`` never issues the HTTP call, so it silently sees the earlier
    test's data and fails only when run as part of the full suite.

    Clearing around every test makes ordering irrelevant, which is what let
    this surface as a confusing "passes alone, fails in the suite" bug.
    """
    from src.ingestion import ergast_client, reference, static_client
    from src.repositories import result_validity, season_calendars

    def _clear():
        with reference._CALENDAR_CACHE._lock:
            reference._CALENDAR_CACHE._store.clear()
        static_client.clear_index_cache()
        result_validity.reset_checks()
        ergast_client.reset_state()
        # The last-known schedules (mongomock here) outlive a test the same way.
        stored = season_calendars._collection()
        assert isinstance(stored, mongomock.Collection), "refusing to clear a real database"
        stored.delete_many({})

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _clear_admin_ui_rate_window():
    """Reset the admin console's per-IP rate-limit window between tests.

    ``src/api/admin_security.py`` keeps a module-level sliding window of hits
    per client IP (``ADMIN_UI_RATE_PER_MINUTE``, default 60). Every TestClient
    request comes from the same IP, so once the suite carries more than ~60
    admin-console requests within a minute, whichever admin test runs last
    gets 429s -- a "passes alone, fails in the suite" failure that appeared the
    moment a second admin test module was added. Clearing the window per test
    keeps the limiter itself testable (a test can still fill its own window).
    """
    from src.api import admin_security

    with admin_security._ui_lock:
        admin_security._ui_hits.clear()
    yield
    with admin_security._ui_lock:
        admin_security._ui_hits.clear()


@pytest.fixture
def archive_open(monkeypatch):
    """The livetiming archive client may send requests, as in ``F1TV_PRIVATE_MODE``.

    Everywhere else it refuses before any request is made (``source_policy``).
    """
    from src.core.config import settings

    monkeypatch.setattr(settings, "f1tv_private_mode", True)
