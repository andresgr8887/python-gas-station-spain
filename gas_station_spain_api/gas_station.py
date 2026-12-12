"""Spain fuel stations from the verified legacy Geoportal REST endpoints.

Preserves existing station/product identifiers while avoiding unnecessary HTTP
requests. The ministry's alternate endpoint is NOT used.
"""

import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import ssl
import time
from typing import Any

import aiohttp

from .exceptions import GasStationServerUnavailableException


_BASE_URL = "https://geoportalgasolineras.es/geoportal/rest"
_STATIONS_ENDPOINT = f"{_BASE_URL}/busquedaEstaciones"
_STATION_ENDPOINT = f"{_BASE_URL}/{{}}/busquedaEstacionPrecio"
_PROVINCES_ENDPOINT = f"{_BASE_URL}/getProvincias"
_MUNICIPALITIES_ENDPOINT = f"{_BASE_URL}/getMunicipios"
CACHE_SECONDS = 900
SERVER_ERROR_COOLDOWN_SECONDS = 120
_EXTRA_CA_ENV = "GAS_STATION_SPAIN_EXTRA_CA"
_DEFAULT_CERT_PATH = (
    Path(__file__).resolve().parent / "certs" / "ACComponentesInformaticos.pem"
)


def _build_ssl_context() -> ssl.SSLContext:
    """Verify certificate chains, using extra CA only when supplied."""
    context = ssl.create_default_context()
    candidates = []
    if os.environ.get(_EXTRA_CA_ENV):
        candidates.append(Path(os.environ[_EXTRA_CA_ENV]).expanduser())
    if _DEFAULT_CERT_PATH.is_file():
        candidates.append(_DEFAULT_CERT_PATH)
    for certificate in candidates:
        try:
            context.load_verify_locations(cafile=str(certificate))
        except OSError:
            continue
    return context


_SSL_CONTEXT = _build_ssl_context()


def _create_session(headers: dict[str, str]) -> aiohttp.ClientSession:
    """Create a session owned and closed by _fetch_json."""
    return aiohttp.ClientSession(
        headers=headers,
        connector=aiohttp.TCPConnector(ssl=_SSL_CONTEXT),
        timeout=aiohttp.ClientTimeout(total=20),
    )


@dataclass
class Product:
    """Fuel type and stable Home Assistant product identifier."""

    id: int
    name: str
    code: str


@dataclass
class Province:
    """Province ID and name."""

    id: str
    name: str


@dataclass
class Municipality:
    """Municipality ID and name."""

    id: str
    name: str


_PRODUCTS = {
    1: Product(id=1, name="Gasolina 95 E5", code="Gasolina95E5"),
    3: Product(id=3, name="Gasolina 98 E5", code="Gasolina98E5"),
    4: Product(id=4, name="Gasóleo A habitual", code="GasoleoA"),
    5: Product(id=5, name="Gasóleo Premium", code="GasoleoPremium"),
    6: Product(id=6, name="Gasóleo B", code="GasoleoB"),
    7: Product(id=7, name="Gasóleo C", code="GasoleoC"),
    8: Product(id=8, name="Biodiésel", code="Biodiesel"),
    16: Product(id=16, name="Bioetanol", code="Biotanol"),
    17: Product(id=17, name="Gases licuados del petróleo (GLP)", code="GasesLicuados"),
    18: Product(id=18, name="Gas natural comprimido", code="GasNatComp"),
    19: Product(id=19, name="Gas natural licuado", code="GasNatLicuado"),
    20: Product(id=20, name="Gasolina 95 E5 Premium", code="Gasolina95E5Premium"),
    21: Product(id=21, name="Gasolina 98 E10", code="Gasolina98E10"),
    22: Product(id=22, name="Hidrógeno", code="H2"),
    23: Product(id=23, name="Gasolina 95 E10", code="Gasolina95E10"),
    24: Product(id=24, name="Gasolina 95 E25", code="Gasolina95E25"),
    25: Product(id=25, name="Gasolina 95 E85", code="Gasolina95E85"),
    26: Product(id=26, name="Adblue", code="Adb"),
    27: Product(id=27, name="Diésel renovable", code="Dren"),
    28: Product(id=28, name="Gasolina renovable", code="Gren"),
    29: Product(id=29, name="Metanol", code="Met"),
    30: Product(id=30, name="Amoniaco", code="Amo"),
    31: Product(id=31, name="Biogas natural comprimido", code="Bgnc"),
    32: Product(id=32, name="Biogas natural licuado", code="Bgnl"),
}


def _decimal(value: Any) -> float | None:
    """Accept numbers and Spanish decimal-comma strings."""
    if value is None or str(value).strip() in ("", "-"):
        return None
    try:
        return float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


@dataclass
class GasStation:
    """Gas station metadata with its original Geoportal ID."""

    id: int
    marquee: str
    address: str
    province: str
    latitude: float | None
    longitude: float | None
    municipality: str

    @staticmethod
    def from_list(data: dict) -> "GasStation":
        """Parse one nested station item returned by busquedaEstaciones."""
        return GasStation(
            id=int(data["id"]),
            marquee=str(data.get("rotulo") or "").strip().title(),
            address=str(data.get("direccion") or "").strip(),
            province=str(data.get("provincia") or ""),
            latitude=_decimal(data.get("coordenadaY_dec")),
            longitude=_decimal(data.get("coordenadaX_dec")),
            municipality=str(data.get("localidad") or "").strip().title(),
        )

    @staticmethod
    def from_individual(data: dict) -> "GasStation":
        """Parse one response from busquedaEstacionPrecio."""
        return GasStation(
            id=int(data["eessId"]),
            marquee=str(data.get("rotulo") or "").strip().title(),
            address=str(data.get("direccion") or "").strip(),
            province=str(data.get("provincia") or ""),
            latitude=_decimal(data.get("coordenadaY")),
            longitude=_decimal(data.get("coordenadaX")),
            municipality=str(data.get("localidad") or "").strip().title(),
        )


# Cache metadata and prices by URL + POST body. An in-flight lock for each key
# makes concurrent metadata/price reads for a station share the same request.
_cache: dict[str, tuple[float, Any]] = {}
_cache_locks: dict[str, asyncio.Lock] = {}
_server_errors: dict[str, tuple[float, int]] = {}


def _cache_key(
    url: str, *, json_data: dict | None = None, form_data: dict | None = None
) -> str:
    """Different POST filters must never share a response."""
    return json.dumps(
        {"url": url, "json": json_data, "form": form_data},
        sort_keys=True,
        ensure_ascii=True,
    )


async def _fetch_json(
    url: str, *, json_data: dict | None = None, form_data: dict | None = None
) -> Any:
    """GET/POST JSON, always closing both response and client session.

    HTTP 5xx are not retried immediately: retries would overload the server.
    """
    session = _create_session({"Accept": "application/json"})
    try:
        if json_data is not None:
            response = await session.post(url, json=json_data)
        elif form_data is not None:
            response = await session.post(url, data=form_data)
        else:
            response = await session.get(url)
        try:
            if response.status >= 500:
                raise GasStationServerUnavailableException(response.status)
            response.raise_for_status()
            return await response.json()
        finally:
            response.release()
    finally:
        await session.close()


async def _cached_json(
    url: str, *, json_data: dict | None = None, form_data: dict | None = None
) -> Any:
    """Cache valid data and temporarily suppress repeated HTTP 5xx requests."""
    key = _cache_key(url, json_data=json_data, form_data=form_data)
    lock = _cache_locks.setdefault(key, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        cached = _cache.get(key)
        if cached and now < cached[0]:
            return cached[1]
        failed = _server_errors.get(key)
        if failed and now < failed[0]:
            raise GasStationServerUnavailableException(failed[1])
        try:
            result = await _fetch_json(
                url, json_data=json_data, form_data=form_data
            )
        except GasStationServerUnavailableException as error:
            _server_errors[key] = (
                time.monotonic() + SERVER_ERROR_COOLDOWN_SECONDS,
                error.status_code,
            )
            raise
        _server_errors.pop(key, None)
        _cache[key] = (time.monotonic() + CACHE_SECONDS, result)
        return result


async def get_gas_stations(
    province_id: int | None = None,
    municipality_id: int | None = None,
    product_id: int | None = None,
) -> list[GasStation]:
    """List stations using the Geoportal JSON POST filters."""
    if municipality_id is None and province_id is None:
        raise ValueError("province_id or municipality_id is required")
    result = await _cached_json(
        _STATIONS_ENDPOINT,
        json_data={
            "tipoEstacion": "EESS",
            "idProvincia": int(province_id) if province_id is not None else None,
            "idMunicipio": int(municipality_id) if municipality_id is not None else None,
            "idProducto": int(product_id) if product_id is not None else None,
        },
    )
    if not isinstance(result, dict) or not isinstance(result.get("estaciones"), list):
        raise ValueError("Unexpected Geoportal stations response")
    return [GasStation.from_list(item["estacion"]) for item in result["estaciones"]]


async def get_gas_station(
    station_id: int, municipality_id: int | None = None
) -> GasStation:
    """Read station by its stable ID; municipality filter is not needed."""
    del municipality_id  # Kept for compatibility with the current HA component.
    data = await _cached_json(_STATION_ENDPOINT.format(int(station_id)))
    if not isinstance(data, dict) or int(data.get("eessId", -1)) != int(station_id):
        raise LookupError(f"Station {station_id} not found in Geoportal response")
    return GasStation.from_individual(data)


async def get_price(
    station_id: int, product_id: int, municipality_id: int | None = None
) -> float | None:
    """Read a specific fuel from the same cached station JSON as metadata."""
    del municipality_id  # Kept for compatibility with the current HA component.
    data = await _cached_json(_STATION_ENDPOINT.format(int(station_id)))
    if not isinstance(data, dict) or int(data.get("eessId", -1)) != int(station_id):
        raise LookupError(f"Station {station_id} not found in Geoportal response")
    product = _PRODUCTS[int(product_id)]
    return _decimal(data.get(f"precio{product.code}"))


def get_products() -> list[Product]:
    """Keep the original fuel IDs used by existing Home Assistant entries."""
    return list(_PRODUCTS.values())


async def get_provinces() -> list[Province]:
    """Return original Geoportal province IDs and names."""
    data = await _cached_json(_PROVINCES_ENDPOINT)
    if not isinstance(data, dict) or not isinstance(data.get("provincias"), list):
        raise ValueError("Unexpected Geoportal provinces response")
    return [
        Province(id=str(item["id"]), name=str(item["nombre"]).title())
        for item in data["provincias"]
    ]


async def get_municipalities(id_province: str) -> list[Municipality]:
    """Return original Geoportal municipality IDs and names."""
    data = await _cached_json(
        _MUNICIPALITIES_ENDPOINT, form_data={"idProvincia": str(id_province)}
    )
    if not isinstance(data, list):
        raise ValueError("Unexpected Geoportal municipalities response")
    return [
        Municipality(id=str(item["id"]), name=str(item["desMunicipio"]).title())
        for item in data
    ]
