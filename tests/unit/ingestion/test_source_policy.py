"""Public answers never use F1 TV, and every stored copy says where it came from."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

import mongomock
import pytest
import responses

from src.core.config import InsecureConfigurationError, Settings, check_production_safety, settings
from src.core.exceptions import LivetimingAccessError, UpstreamUnavailableError
from src.ingestion import source_policy as sp
from src.ingestion import static_client
from src.ingestion.static_client import F1StaticClient
from src.repositories import raw_stream_cache, result_validity, session_cache

RACE = "2026/2026-12-06_Abu_Dhabi_Grand_Prix/2026-12-06_Race"
OLD_RACE = "2026/2026-03-08_Australian_Grand_Prix/2026-03-08_Race"
BASE = "https://livetiming.formula1.com/static/"
BEFORE, AFTER = sp.ARCHIVE_CLOSED_AT - timedelta(days=1), sp.ARCHIVE_CLOSED_AT + timedelta(days=1)


# --------------------------------------------------------------------------- the order

def test_public_order_has_no_f1tv():
    assert sp.read_order() == ("archive", "feed")            # OpenF1 is off in the test settings
    assert sp.F1TV not in sp.read_order()


def test_private_mode_puts_f1tv_first(archive_open):
    assert sp.read_order()[0] == sp.F1TV


@pytest.mark.parametrize("value", ["f1tv", "archive,f1tv", "openf1,livetiming"])
def test_f1tv_cannot_be_configured_as_a_public_source(value):
    with pytest.raises(ValueError, match="DATA_SOURCES"):
        Settings(data_sources=value)


def _production(**over):
    return Settings(environment="production", api_secret_key="x" * 40, allowed_api_keys="k",
                    cors_origins="https://example.test", **over)


def test_production_refuses_private_mode(monkeypatch):
    monkeypatch.delenv("F1_USERNAME", raising=False)
    monkeypatch.delenv("F1_PASSWORD", raising=False)
    check_production_safety(_production())
    with pytest.raises(InsecureConfigurationError, match="F1TV_PRIVATE_MODE"):
        check_production_safety(_production(f1tv_private_mode=True))
    monkeypatch.setenv("F1_USERNAME", "someone")
    with pytest.raises(InsecureConfigurationError, match="F1_USERNAME"):
        check_production_safety(_production())


# --------------------------------------------------------------------------- the proof: no request, no token

@pytest.fixture
def tokened_worker(monkeypatch):
    """The worst case: a Worker that holds a valid F1 TV token and would answer anything."""
    monkeypatch.setattr(settings, "f1_proxy_base_url", "https://f1-proxy.example.test")
    monkeypatch.setattr(settings, "f1_proxy_key", "shared-key")
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add(responses.GET, re.compile(r"https://f1-proxy\.example\.test/.*"), json={"Meetings": [], "1": {}})
        mock.add(responses.GET, re.compile(r"https://livetiming\.formula1\.com/.*"), json={"Meetings": [], "1": {}})
        yield mock


def test_no_client_method_sends_a_public_request_to_the_archive(tokened_worker):
    client = F1StaticClient()
    url = client.BASE_URL + RACE + "/"
    attempts = [
        lambda: client.get(url + "TimingData.jsonStream"),
        lambda: client.fetch_json(url + "DriverList.json"),
        lambda: client.parse_jsonstream(url + "TimingData.jsonStream"),
        lambda: client.parse_jsonstream_simple(url + "TimingData.jsonStream"),
        lambda: client.parse_compressed_stream(url + "CarData.z.jsonStream"),
        lambda: client.parse_compressed_stream(url + "CarData.z.jsonStream", fallback=False),
        lambda: client.fetch_drivers_standings(2026),
        lambda: client.fetch_constructors_standings(2026, 3),
    ]
    for attempt in attempts:
        with pytest.raises(UpstreamUnavailableError):
            attempt()
    client.fetch_season_index(2025)                          # served from the committed calendar
    assert len(tokened_worker.calls) == 0


def test_the_store_sends_no_public_request_either(tokened_worker, monkeypatch):
    from src.services.analysis.v2.session_store import EXTRA_STREAMS, SessionDataStore

    monkeypatch.setattr(F1StaticClient, "get_event_info", lambda self, y, i: {
        "round_nr": 23, "name": "Abu Dhabi Grand Prix", "key": 1302})
    monkeypatch.setattr(F1StaticClient, "get_event_session_url", lambda self, *a, **k: self.BASE_URL + RACE + "/")
    store = SessionDataStore(2026, 23, "R")
    accessors = [store.timing_data, store.timing_app_data, store.track_status, store.weather_data, store.race_control,
                 store.driver_list, store.session_info, store.car_data, store.position_data]
    accessors += [lambda n=n: store.extra_stream(n) for n in EXTRA_STREAMS]
    for accessor in accessors:
        with pytest.raises(LivetimingAccessError):
            accessor()
    assert len(tokened_worker.calls) == 0


def test_nothing_in_the_code_bypasses_the_guarded_request():
    """``F1StaticClient.get`` is the only caller of the HTTP session."""
    from pathlib import Path

    root = Path(static_client.__file__).resolve().parents[1]
    hits = [
        f"{path.relative_to(root).as_posix()}:{n}"
        for path in root.rglob("*.py") for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if re.search(r"client\.session\.(get|request|send)\(", line)
        or (path.name == "static_client.py" and "self.session.get(" in line)
    ]
    assert len(hits) == 1 and hits[0].startswith("ingestion/static_client.py:"), hits


def test_fastf1_cannot_sign_in(monkeypatch):
    """FastF1 3.9+ would fetch with an F1 TV account it finds in the environment or on disk."""
    import sys
    import types

    from src.ingestion import fastf1_client

    class AuthError(Exception):
        pass

    manager = types.SimpleNamespace(get=lambda *a: "a token")
    monkeypatch.setitem(sys.modules, "fastf1.exceptions", types.SimpleNamespace(F1AuthError=AuthError))
    monkeypatch.setitem(sys.modules, "fastf1.internals.f1account", types.SimpleNamespace(token_manager=manager))
    assert fastf1_client._block_f1tv_sign_in() is True
    with pytest.raises(AuthError):
        manager.get()


# --------------------------------------------------------------------------- stored copies

@pytest.fixture
def bundles(monkeypatch):
    coll = mongomock.MongoClient()["t"]["bundles"]
    monkeypatch.setattr(session_cache, "_collection", lambda: coll)
    return coll


def _untagged(coll, source, created_at):
    coll.insert_one({"_id": "2026_1_R", "year": 2026, "source": source, "created_at": created_at, "bundle": {"a": 1}})


def test_untagged_copy_from_the_open_archive_is_read_as_before(bundles):
    _untagged(bundles, OLD_RACE, BEFORE)
    assert session_cache.get_session_bundle(2026, 1, "R", source=sp.tag("archive", OLD_RACE)) == {"a": 1}


def test_untagged_copy_written_after_the_closing_is_not_used(bundles):
    """After that day only a token could have produced it."""
    _untagged(bundles, OLD_RACE, AFTER)
    assert session_cache.get_session_bundle(2026, 1, "R", source=sp.tag("archive", OLD_RACE)) is None


def test_f1tv_copies_never_match_a_public_origin(bundles):
    session_cache.store_session_bundle(2026, 23, "R", {"secret": 1}, source=sp.tag("f1tv", RACE))
    assert all(session_cache.get_session_bundle(2026, 23, "R", source=sp.tag(o, RACE)) is None
               for o in ("archive", "feed", "openf1"))


def test_a_rebuilt_bundle_does_not_replace_the_original(bundles):
    _untagged(bundles, OLD_RACE, BEFORE)
    session_cache.store_session_bundle(2026, 1, "R", {"b": 2}, source=sp.tag("openf1", OLD_RACE))
    assert session_cache.get_session_bundle(2026, 1, "R", source=sp.tag("archive", OLD_RACE)) == {"a": 1}
    assert session_cache.get_session_bundle(2026, 1, "R", source=sp.tag("openf1", OLD_RACE)) == {"b": 2}


def test_originals_survive_a_purge(bundles, monkeypatch):
    _untagged(bundles, OLD_RACE, BEFORE)
    assert session_cache.delete_bundle("2026_1_R") is False

    class Files:
        deleted = []

        def find(self, query):
            blobs = [type("Blob", (), {"_id": "old", "uploadDate": BEFORE}),
                     type("Blob", (), {"_id": "new", "uploadDate": AFTER})]
            return [b for b in blobs if b.uploadDate >= query["uploadDate"]["$gte"]]

        def delete(self, file_id):
            self.deleted.append(file_id)

    monkeypatch.setattr(raw_stream_cache, "_bucket", lambda: Files())
    assert raw_stream_cache.delete_raw_streams("2026_1_R") == 1
    assert Files.deleted == ["new"]


# --------------------------------------------------------------------------- computed results

def _usable(entry):
    return result_validity.entry_is_usable({}, {"data_type": "top_speed", **entry})


def test_results_from_f1tv_or_of_unknown_origin_are_not_served():
    assert _usable({"source": RACE, "origins": ["openf1"]})
    assert not _usable({"source": RACE, "origins": ["openf1", "f1tv"]})
    assert not _usable({"source": RACE})                     # after the closing, origin unknown
    assert _usable({"source": OLD_RACE})                     # held while the archive was open


def test_results_record_the_origins_of_their_streams(monkeypatch):
    from src.repositories import plots

    written = {}

    class Manager:
        def get_or_create_gp(self, *a):
            pass

        def add_session_data(self, **kwargs):
            written.update(kwargs)
            return True

    monkeypatch.setattr(plots, "_gp_id_for", lambda *a: "2026_ABU")
    with sp.origin_scope():
        sp.note_origin(RACE, "openf1")
        sp.note_origin(OLD_RACE, "archive")                  # another session: not this result's
        plots.store_data_dict_to_mongo(2026, 23, "R", "Abu Dhabi Grand Prix", "top_speed", [{"a": 1}],
                                       db_manager=Manager(), version="v2", source=RACE)
    assert written["origins"] == ["openf1"]


def test_origins_survive_the_redis_copy(monkeypatch):
    """The backfill stores what ``cached_or_generate`` returned, which may come from Redis."""
    from src.core.cache import redis_cache
    from src.services.analysis import base

    class Cache:
        enabled, data = True, {}

        def get_json(self, key):
            return self.data.get(key)

        def set_json(self, key, value, ttl=None):
            self.data[key] = value

    monkeypatch.setattr(redis_cache, "get_sync_cache", lambda: Cache())
    monkeypatch.setattr(base, "get_plot_data_from_mongo", lambda *a, **k: None)

    def generate():
        sp.note_origin(RACE, "openf1")
        return [1]

    for _ in range(2):                                       # computed, then from Redis
        with sp.origin_scope():
            assert base.cached_or_generate(2026, 23, "R", "race_story", generate) == [1]
            assert sp.origins_used(RACE) == ["openf1"]


def test_scopes_keep_results_of_one_thread_apart():
    with sp.origin_scope():
        with sp.origin_scope():
            sp.note_origin(RACE, "archive")
        with sp.origin_scope():
            sp.note_origin(RACE, "openf1")
            assert sp.origins_used(RACE) == ["openf1"]
        assert sp.origins_used(RACE) == ["archive", "openf1"]


@pytest.mark.parametrize("origins,filed", [
    (["archive"], "archive"), (["archive", "openf1"], "openf1"), (["f1tv", "archive"], "f1tv"), ([], None),
])
def test_a_mixed_bundle_is_filed_under_its_least_independent_origin(origins, filed):
    assert sp.combined_origin(origins) == filed


def test_closing_date_matches_the_reports():
    assert datetime(2026, 10, 14) < sp.ARCHIVE_CLOSED_AT < datetime(2026, 10, 16)
