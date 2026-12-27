"""Jolpica's rate limit must not reach our callers: caching, waiting, last good copy."""
from __future__ import annotations

import pytest
import responses

from src.core.exceptions import SessionNotFoundError, UpstreamUnavailableError
from src.ingestion import ergast_client as ec

URL = "https://api.jolpi.ca/ergast/f1/2026/results.json?limit=100&offset=0"
PAGE = {"MRData": {"total": "0"}}


@pytest.fixture
def clock(monkeypatch):
    """Time stands still except for what the client sleeps."""
    class Clock:
        now, slept = 1000.0, 0.0

        def sleep(self, seconds):
            self.now += seconds
            self.slept += seconds

    c = Clock()
    monkeypatch.setattr(ec.time, "monotonic", lambda: c.now)
    monkeypatch.setattr(ec.time, "time", lambda: 1.8e9 + c.now)
    monkeypatch.setattr(ec.time, "sleep", c.sleep)
    return c


@responses.activate
def test_a_page_is_fetched_once(clock):
    responses.get(URL, json=PAGE)
    assert ec.ErgastStandingsClient()._get_json(URL) == PAGE
    assert ec.ErgastStandingsClient()._get_json(URL) == PAGE
    assert len(responses.calls) == 1


@responses.activate
def test_a_short_retry_after_is_waited_out(clock):
    responses.get(URL, status=429, headers={"Retry-After": "3"})
    responses.get(URL, json=PAGE)
    assert ec.ErgastStandingsClient()._get_json(URL) == PAGE
    assert clock.slept == pytest.approx(3.0)


@responses.activate
def test_the_last_good_copy_is_served_when_jolpica_refuses(clock):
    responses.get(URL, json=PAGE)
    client = ec.ErgastStandingsClient()
    client._get_json(URL)
    clock.now += 86400
    responses.replace(responses.GET, URL, status=429, headers={"Retry-After": "600"})
    assert client._get_json(URL) == PAGE


@responses.activate
def test_a_long_pause_is_remembered_and_not_waited_for(clock):
    responses.get(URL, status=429, headers={"Retry-After": "600"})
    client = ec.ErgastStandingsClient()
    for _ in range(3):
        with pytest.raises(UpstreamUnavailableError):
            client._get_json(URL)
    assert len(responses.calls) == 1 and clock.slept == 0


@responses.activate
@pytest.mark.parametrize("status", [429, 500, 403])
def test_the_error_does_not_name_the_address(clock, status):
    responses.get(URL, status=status, headers={"Retry-After": "600"})
    with pytest.raises(UpstreamUnavailableError) as err:
        ec.ErgastStandingsClient()._get_json(URL)
    assert "jolpi" not in err.value.reason and "http" not in err.value.reason.lower()


@responses.activate
def test_unknown_season_is_a_404_without_the_address(clock):
    responses.get(URL, status=404)
    with pytest.raises(SessionNotFoundError) as err:
        ec.ErgastStandingsClient()._get_json(URL)
    assert "http" not in err.value.reason


@responses.activate
def test_requests_stay_under_the_burst_limit(clock):
    client = ec.ErgastStandingsClient()
    for offset in range(9):
        url = URL.replace("offset=0", f"offset={offset}")
        responses.get(url, json=PAGE)
        client._get_json(url)
    assert clock.slept == pytest.approx(2.0)      # 9 requests at 4 a second


def test_a_refused_season_is_not_requested_twice(monkeypatch):
    from src.services.analysis.v2 import _season_helpers as sh

    for year in (2020, 2099):
        calls = []

        def generate():
            calls.append(year)
            raise UpstreamUnavailableError(source="ergast", reason="busy")

        monkeypatch.setattr("src.services.analysis.base.get_plot_data_from_mongo", lambda *a, **k: None)
        with pytest.raises(UpstreamUnavailableError):
            sh.season_cached_or_generate(year, "season_form_w3", generate)
        assert calls == [year]
