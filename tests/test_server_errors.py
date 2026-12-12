# pylint: disable=protected-access,unused-argument,missing-function-docstring,missing-class-docstring,redefined-outer-name
"""Verify Geoportal HTTP status handling and guaranteed session closure."""

from unittest.mock import AsyncMock

import aiohttp
import pytest

from gas_station_spain_api import gas_station as api
from gas_station_spain_api.exceptions import GasStationServerUnavailableException


class FakeResponse:
    """Simulated aiohttp response."""

    def __init__(self, status=200, result=None, error=None):
        self.status = status
        self.result = result
        self.error = error
        self.released = False

    async def json(self):
        if self.error:
            raise self.error
        return self.result

    def release(self):
        self.released = True

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=None, history=(), status=self.status
            )


class FakeSession:
    """Capture requests and eventual resource cleanup."""

    def __init__(self, response):
        self.response = response
        self.closed = False
        self.requests = []

    async def get(self, url):
        self.requests.append(("GET", url))
        return self.response

    async def post(self, url, *, json=None, data=None):
        self.requests.append(("POST", url, json, data))
        return self.response

    async def close(self):
        self.closed = True


@pytest.fixture
def fake_http(monkeypatch):
    sessions = []

    def install(response):
        def factory(headers):
            assert headers == {"Accept": "application/json"}
            session = FakeSession(response)
            sessions.append(session)
            return session

        monkeypatch.setattr(api, "_create_session", factory)

    return install, sessions


@pytest.mark.asyncio
async def test_http_503_not_retried_and_closed(fake_http):
    install, sessions = fake_http
    response = FakeResponse(status=503)
    install(response)
    with pytest.raises(GasStationServerUnavailableException) as exc:
        await api._fetch_json("https://example.invalid/stations")
    assert exc.value.status_code == 503
    assert len(sessions) == 1
    assert sessions[0].closed
    assert response.released


@pytest.mark.asyncio
async def test_404_is_not_retried(fake_http):
    install, sessions = fake_http
    response = FakeResponse(status=404)
    install(response)
    with pytest.raises(aiohttp.ClientResponseError) as exc:
        await api._fetch_json("https://example.invalid/stations")
    assert exc.value.status == 404
    assert len(sessions) == 1
    assert sessions[0].closed
    assert response.released


@pytest.mark.asyncio
async def test_bad_json_still_closes_get(fake_http):
    install, sessions = fake_http
    response = FakeResponse(error=ValueError("Invalid JSON"))
    install(response)
    with pytest.raises(ValueError, match="Invalid JSON"):
        await api._fetch_json("https://example.invalid/stations")
    assert sessions[0].closed
    assert response.released


@pytest.mark.asyncio
async def test_post_json_body_sent_and_closed(fake_http):
    install, sessions = fake_http
    response = FakeResponse(result={"estaciones": []})
    install(response)
    result = await api._fetch_json(
        "https://example.invalid/stations", json_data={"idProvincia": 41}
    )
    assert result == {"estaciones": []}
    assert sessions[0].requests == [
        ("POST", "https://example.invalid/stations", {"idProvincia": 41}, None)
    ]
    assert sessions[0].closed
    assert response.released


@pytest.mark.asyncio
async def test_post_form_body_sent_and_closed(fake_http):
    install, sessions = fake_http
    response = FakeResponse(result=[{"id": 6138}])
    install(response)
    await api._fetch_json(
        "https://example.invalid/municipios", form_data={"idProvincia": "41"}
    )
    assert sessions[0].requests == [
        ("POST", "https://example.invalid/municipios", None, {"idProvincia": "41"})
    ]
    assert sessions[0].closed
    assert response.released


@pytest.mark.asyncio
async def test_successful_get_releases_resources(fake_http):
    install, sessions = fake_http
    response = FakeResponse(result={"provincias": []})
    install(response)
    assert await api._fetch_json("https://example.invalid/p") == {"provincias": []}
    assert sessions[0].closed
    assert response.released


@pytest.mark.asyncio
async def test_network_failure_still_closes_session(monkeypatch):
    class NetworkSession(FakeSession):
        async def get(self, url):
            raise aiohttp.ClientConnectionError("Connection unavailable")

    sessions = []

    def factory(headers):
        instance = NetworkSession(None)
        sessions.append(instance)
        return instance

    monkeypatch.setattr(api, "_create_session", factory)
    with pytest.raises(aiohttp.ClientConnectionError):
        await api._fetch_json("https://example.invalid/stations")
    assert len(sessions) == 1
    assert sessions[0].closed


@pytest.mark.asyncio
async def test_negative_cache_prevents_repeat_server_request(monkeypatch):
    api._cache.clear()
    api._server_errors.clear()
    api._cache_locks.clear()
    fetch = AsyncMock(side_effect=GasStationServerUnavailableException(503))
    monkeypatch.setattr(api, "_fetch_json", fetch)
    url = "https://example.invalid/server503"
    for _ in range(2):
        with pytest.raises(GasStationServerUnavailableException):
            await api._cached_json(url)
    assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_cached_data_reused(monkeypatch):
    api._cache.clear()
    api._server_errors.clear()
    api._cache_locks.clear()
    fetch = AsyncMock(return_value={"estaciones": []})
    monkeypatch.setattr(api, "_fetch_json", fetch)
    url = "https://example.invalid/cache-ok"
    assert await api._cached_json(url) == {"estaciones": []}
    assert await api._cached_json(url) == {"estaciones": []}
    assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_post_filters_have_distinct_cache_keys(monkeypatch):
    api._cache.clear()
    api._server_errors.clear()
    api._cache_locks.clear()
    fetch = AsyncMock(return_value={"estaciones": []})
    monkeypatch.setattr(api, "_fetch_json", fetch)
    url = "https://example.invalid/stations"
    await api._cached_json(url, json_data={"idProvincia": 41})
    await api._cached_json(url, json_data={"idProvincia": 28})
    await api._cached_json(url, json_data={"idProvincia": 41})
    assert fetch.await_count == 2


@pytest.mark.asyncio
async def test_form_filters_have_distinct_cache_keys(monkeypatch):
    api._cache.clear()
    api._server_errors.clear()
    api._cache_locks.clear()
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(api, "_fetch_json", fetch)
    url = "https://example.invalid/municipios"
    await api._cached_json(url, form_data={"idProvincia": "41"})
    await api._cached_json(url, form_data={"idProvincia": "28"})
    assert fetch.await_count == 2
