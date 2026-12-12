# pylint: disable=protected-access,unused-argument,missing-function-docstring,missing-class-docstring,redefined-outer-name
"""Regression tests for the original Geoportal JSON API, using offline fixtures."""

from unittest.mock import AsyncMock

import pytest

from gas_station_spain_api import gas_station as api

STATION = {
    "eessId": 6738,
    "rotulo": "AGLA",
    "direccion": "N-433, KM 884",
    "provincia": "SEVILLA",
    "localidad": "ALCOLEA DEL RIO",
    "coordenadaY": 37.5,
    "coordenadaX": -5.9,
    "precioGasolina95E5": 1.439,
    "precioGasoleoA": 1.389,
    "precioGasoleoPremium": None,
}
SEARCH_ITEM = {
    "id": 6738,
    "rotulo": "AGLA",
    "direccion": "N-433, KM 884",
    "provincia": "SEVILLA",
    "localidad": "ALCOLEA DEL RIO",
    "coordenadaY_dec": 37.5,
    "coordenadaX_dec": -5.9,
}


@pytest.fixture
def geoportal(monkeypatch):
    """Provide legacy GET and POST response shapes without network access."""

    async def get(url, *, json_data=None, form_data=None):
        if url.endswith("/6738/busquedaEstacionPrecio"):
            return STATION
        if url.endswith("/9999/busquedaEstacionPrecio"):
            return {**STATION, "eessId": 6738}
        if url.endswith("/getProvincias"):
            return {"provincias": [{"id": 41, "nombre": "SEVILLA"}]}
        if url.endswith("/getMunicipios"):
            assert form_data == {"idProvincia": "41"}
            return [{"id": 6138, "desMunicipio": "LA RINCONADA"}]
        if url.endswith("/busquedaEstaciones"):
            assert json_data["idProvincia"] == 41
            assert json_data["idMunicipio"] == 6138
            return {"bbox": None, "estaciones": [{"estacion": SEARCH_ITEM}]}
        raise AssertionError(f"Unexpected URL: {url}")

    fetch = AsyncMock(side_effect=get)
    monkeypatch.setattr(api, "_cached_json", fetch)
    return fetch


@pytest.mark.asyncio
async def test_station_price_and_metadata_share_url(geoportal):
    """Price and station metadata use one stable Geoportal station endpoint."""
    station = await api.get_gas_station(6738, municipality_id=6138)
    price = await api.get_price(6738, 1, municipality_id=6138)
    assert station.id == 6738
    assert station.marquee == "Agla"
    assert station.latitude == 37.5
    assert station.longitude == -5.9
    assert station.address == "N-433, KM 884"
    assert price == 1.439
    assert all(
        call.args[0] == api._STATION_ENDPOINT.format(6738)
        for call in geoportal.await_args_list
    )


@pytest.mark.asyncio
async def test_other_product_and_missing_product(geoportal):
    """Do not invent prices for fuels absent from the source station."""
    assert await api.get_price(6738, 4) == 1.389
    assert await api.get_price(6738, 5) is None


@pytest.mark.asyncio
async def test_missing_station_cannot_reuse_another_station(geoportal):
    """Validate eessId to avoid associating the wrong station with a sensor."""
    with pytest.raises(LookupError, match="9999"):
        await api.get_price(9999, 1)
    with pytest.raises(LookupError, match="9999"):
        await api.get_gas_station(9999)


@pytest.mark.asyncio
async def test_provinces_and_municipalities(geoportal):
    """The API's legacy municipality identifiers remain unchanged."""
    provinces = await api.get_provinces()
    municipalities = await api.get_municipalities("41")
    assert [(p.id, p.name) for p in provinces] == [("41", "Sevilla")]
    assert [(m.id, m.name) for m in municipalities] == [("6138", "La Rinconada")]


@pytest.mark.asyncio
async def test_station_search_keeps_json_post_filters(geoportal):
    """New stations are listed through the original nested response."""
    stations = await api.get_gas_stations(
        province_id=41, municipality_id=6138, product_id=1
    )
    assert [station.id for station in stations] == [6738]
    assert stations[0].latitude == 37.5
    assert stations[0].longitude == -5.9
    assert geoportal.await_args.kwargs["json_data"] == {
        "tipoEstacion": "EESS",
        "idProvincia": 41,
        "idMunicipio": 6138,
        "idProducto": 1,
    }


@pytest.mark.asyncio
async def test_search_requires_geographic_filter(geoportal):
    """Avoid accidentally downloading every fuel station in Spain."""
    with pytest.raises(ValueError, match="province_id or municipality_id"):
        await api.get_gas_stations()
    geoportal.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_geoportal_json_rejected(monkeypatch):
    """Unexpected HTML or changed JSON shapes cannot become empty fuel lists."""
    monkeypatch.setattr(api, "_cached_json", AsyncMock(return_value={"bad": True}))
    with pytest.raises(ValueError, match="stations"):
        await api.get_gas_stations(province_id=41)
    with pytest.raises(ValueError, match="provinces"):
        await api.get_provinces()
    monkeypatch.setattr(api, "_cached_json", AsyncMock(return_value={"bad": True}))
    with pytest.raises(ValueError, match="municipalities"):
        await api.get_municipalities("41")


@pytest.mark.asyncio
async def test_empty_station_search_is_valid(monkeypatch):
    """An explicitly empty station list is not a network error."""
    monkeypatch.setattr(
        api,
        "_cached_json",
        AsyncMock(return_value={"estaciones": []}),
    )
    assert await api.get_gas_stations(province_id=41) == []


@pytest.mark.asyncio
async def test_wrong_station_response_raises(monkeypatch):
    """Missing eessId is not considered a valid station response."""
    monkeypatch.setattr(api, "_cached_json", AsyncMock(return_value={}))
    with pytest.raises(LookupError, match="6738"):
        await api.get_price(6738, 1)


def test_decimal_products_and_list_item():
    """Maintain identifiers, decimal parsing, and legacy search metadata."""
    station = api.GasStation.from_list(SEARCH_ITEM)
    assert station.id == 6738
    assert station.latitude == 37.5
    assert api._decimal("1,439") == 1.439
    assert api._decimal("no disponible") is None
    assert api._decimal(None) is None
    assert api._decimal("-") is None
    ids = {p.id for p in api.get_products()}
    assert {1, 3, 4, 5, 17, 26}.issubset(ids)
