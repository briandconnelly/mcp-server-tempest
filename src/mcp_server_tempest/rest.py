import json
import math
from collections.abc import Callable, Mapping
from typing import Any, Literal, TypeVar

import aiohttp
from marshmallow.exceptions import MarshmallowError
from weatherflow4py.models.rest.forecast import WeatherDataForecastREST as _ForecastREST
from weatherflow4py.models.rest.stations import StationsResponseREST as _StationsREST

from .errors import ErrorCode, WeatherFlowError, list_stations_repair

T = TypeVar("T")

# weatherflow4py's dataclass_json models add `from_json`/`to_dict` at runtime
# but don't declare them, so bind them as Any for the type checker.
StationsResponseREST: Any = _StationsREST
WeatherDataForecastREST: Any = _ForecastREST

# Total per-request budget for an upstream WeatherFlow call. weatherflow4py
# creates its own aiohttp session with NO timeout (aiohttp would otherwise
# default to ~5 min) and — worse — its `__aexit__` is a no-op that never closes
# that session, so `async with WeatherFlowRestAPI(token)` leaks a session on
# every call. We therefore own the session here: bound it with an explicit
# timeout and close it deterministically. Surfaced to agents via
# capabilities()["latency"]; a breach maps to upstream_unavailable
# (temporary: true), so the repair is "retry with backoff".
_REQUEST_TIMEOUT_SECONDS = 15
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_SECONDS)


# WeatherFlow REST base URL. Module-level (not configurable from the
# environment) so a configured token can never be redirected to another host;
# tests patch it in-process to point at a loopback fixture server.
_BASE_URL = "https://swd.weatherflow.com/swd/rest"


async def _get_text(token: str, endpoint: str, params: Mapping[str, Any] | None = None) -> str:
    """GET a WeatherFlow REST endpoint and return the response body.

    We issue the request ourselves instead of calling weatherflow4py's
    `WeatherFlowRestAPI`, because its `_make_request` `print()`s the whole
    response body to stdout when decoding fails — which corrupts the MCP stdio
    transport (#149) — and its session is never closed. The session is created
    and closed here with an explicit timeout. Decoding happens in the callers.
    """
    query = {"token": token, **(params or {})}
    async with aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session:
        async with session.get(
            f"{_BASE_URL}/{endpoint}", params=query, headers={"Accept": "application/json"}
        ) as response:
            response.raise_for_status()
            return await response.text()


# Parse-failure exception types from `weatherflow4py.api._make_request()`'s
# `response_model.from_json(data)` step. We catch a narrow set so genuine
# server-side defects (KeyError, AttributeError, etc.) propagate to
# `_dispatch`'s internal_error boundary instead of getting misclassified as
# upstream_invalid_response. Add new types here only if observed in production.
_PARSE_FAILURE_EXCEPTIONS: tuple[type[Exception], ...] = (
    MarshmallowError,
    json.JSONDecodeError,
    # dataclasses_json's decode path does a bare `kvs[field.name]` lookup, so a
    # syntactically valid body missing a required key raises KeyError; a
    # non-object body raises TypeError/AttributeError. These are caught only
    # around the decode call itself (see _decode), never around our own code.
    # Scalar/enum coercion failures (e.g. int("x"), an unknown enum value).
    KeyError,
    TypeError,
    AttributeError,
    ValueError,
)


def _retry_after_ms(headers: Mapping[str, str] | None) -> int | None:
    """Parse a `Retry-After` header value to milliseconds.

    Numeric-seconds form only (RFC 9110 §10.2.3 `delay-seconds`).
    HTTP-date form, negative values, and non-finite values (`inf`/`nan`)
    return None — agents seeing `temporary: true` with `retry_after_ms: null`
    should treat it as 'retry with backoff' (see wire-contract policy
    in the spec).
    """
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return int(seconds * 1000)


# Operations that take a station_id and where 404 means "no such station".
_STATION_SCOPED: frozenset[str] = frozenset({"station", "forecast", "observation"})

Operation = Literal["stations", "station", "forecast", "observation"]

# URL repeated in every wrapper's parse-failure hint; lift to a constant so
# the repo move doesn't require touching four call sites.
ISSUES_URL = "https://github.com/briandconnelly/mcp-server-tempest/issues"
_ISSUES_URL = ISSUES_URL


def _translate_response_error(
    e: aiohttp.ClientResponseError,
    *,
    operation: Operation,
    station_id: int | None = None,
) -> WeatherFlowError:
    """Map an aiohttp HTTP error to a structured WeatherFlowError.

    `operation` is the canonical name of the WeatherFlow REST endpoint
    being called (`"stations"`, `"station"`, `"forecast"`, `"observation"`)
    and is used to vary 403/404 hints. `station_id` is threaded by
    station-scoped wrappers so the 404 branch can populate `value`.
    """
    status = e.status
    if status == 401:
        return WeatherFlowError(
            code=ErrorCode.AUTH_INVALID,
            message="WeatherFlow rejected the API token.",
            hint="Generate a new token at https://tempestwx.com/settings/tokens",
            details={"upstream_status": 401, "operation": operation},
        )
    if status == 403:
        if operation in _STATION_SCOPED:
            return WeatherFlowError(
                code=ErrorCode.AUTH_FORBIDDEN,
                message="Token does not have access to this station.",
                hint=(
                    "Call tempest_get_stations(refresh=true). If the fresh list still "
                    "contains this station_id, stop and report the access problem to "
                    "the user."
                ),
                repair=list_stations_repair(refresh=True),
                details={"upstream_status": 403, "operation": operation},
            )
        return WeatherFlowError(
            code=ErrorCode.AUTH_FORBIDDEN,
            message="Token does not have access to this resource.",
            hint="Verify token scope.",
            details={"upstream_status": 403, "operation": operation},
        )
    if status == 404:
        if operation in _STATION_SCOPED:
            return WeatherFlowError(
                code=ErrorCode.STATION_NOT_FOUND,
                message="Station not found.",
                hint=(
                    "Call tempest_get_stations(refresh=true). If the fresh list still "
                    "contains this station_id, stop and report the problem to the user."
                ),
                field_name="station_id",
                value=station_id,
                repair=list_stations_repair(refresh=True),
                details={"upstream_status": 404, "operation": operation},
            )
        return WeatherFlowError(
            code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
            message=f"Upstream returned 404 for operation {operation!r}.",
            details={"upstream_status": 404, "operation": operation},
        )
    if status == 429:
        return WeatherFlowError(
            code=ErrorCode.RATE_LIMITED,
            message="WeatherFlow rate limit hit.",
            hint="Wait retry_after_ms before retrying.",
            retry_after_ms=_retry_after_ms(e.headers),
            details={"upstream_status": 429, "operation": operation},
        )
    if 500 <= status < 600:
        return WeatherFlowError(
            code=ErrorCode.UPSTREAM_UNAVAILABLE,
            message="WeatherFlow API is temporarily unavailable.",
            hint="Retry in a few seconds.",
            details={"upstream_status": status, "operation": operation},
        )
    return WeatherFlowError(
        code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
        message=f"Unexpected upstream status {status}.",
        details={"upstream_status": status, "operation": operation},
    )


def _decode(operation: Operation, decode: Callable[[], T]) -> T:
    """Run an upstream-body decode step, mapping parse failures to
    upstream_invalid_response. Scoped to the decode call only, so genuine
    server-side defects elsewhere still surface as internal_error."""
    try:
        return decode()
    except _PARSE_FAILURE_EXCEPTIONS as exc:
        raise WeatherFlowError(
            code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
            message="Failed to parse WeatherFlow API response.",
            hint=f"Report at {ISSUES_URL} if persistent.",
            details={"operation": operation, "exception_type": type(exc).__name__},
        ) from exc


def _invalid(operation: Operation, message: str, **details: Any) -> WeatherFlowError:
    return WeatherFlowError(
        code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
        message=message,
        hint=f"Report at {ISSUES_URL} if persistent.",
        details={"operation": operation, **details},
    )


def _check_status(operation: Operation, data: Any) -> None:
    """Reject an HTTP 200 body whose `status` envelope declares failure.

    An absent `status` is not checked (the forecast endpoint may omit it). A
    present one must be an object whose `status_code` is the integer 0; any
    other shape or code is upstream_invalid_response. The upstream
    status_message is not echoed: it is arbitrary upstream text.
    """
    if not isinstance(data, dict) or "status" not in data:
        return
    status = data["status"]
    code = status.get("status_code") if isinstance(status, dict) else None
    if type(code) is not int:
        raise _invalid(operation, "WeatherFlow API response had a malformed status.")
    if code != 0:
        raise _invalid(
            operation,
            "WeatherFlow API reported a failure status.",
            upstream_status_code=code,
        )


def _check_station_id(operation: Operation, requested: int, returned: Any) -> None:
    """Require the raw JSON station_id to be exactly the requested int.

    Strict on type: JSON true, 12345.0 and 12345.9 must not pass as 12345.
    """
    if type(returned) is not int or returned != requested:
        raise _invalid(
            operation,
            "WeatherFlow API returned a different station than requested.",
            requested_station_id=requested,
            returned_station_id=returned if type(returned) is int else None,
        )


def _load_object(operation: Operation, text: str) -> dict:
    """Decode a JSON object body and check its status envelope."""
    data = _decode(operation, lambda: json.loads(text))
    if not isinstance(data, dict):
        raise _invalid(
            operation,
            "Failed to parse WeatherFlow API response.",
            exception_type=type(data).__name__,
        )
    _check_status(operation, data)
    return data


async def _fetch(
    token: str,
    endpoint: str,
    *,
    operation: Operation,
    station_id: int | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Fetch an endpoint body, translating transport and HTTP errors."""
    try:
        return await _get_text(token, endpoint, params)
    except aiohttp.ClientResponseError as e:
        raise _translate_response_error(e, operation=operation, station_id=station_id) from e
    except (TimeoutError, aiohttp.ClientError) as e:
        # transport / DNS / connection error, or our _REQUEST_TIMEOUT firing
        # (the total-timeout path raises asyncio.TimeoutError, which is
        # builtins.TimeoutError on 3.11+ and is NOT an aiohttp.ClientError).
        raise WeatherFlowError(
            code=ErrorCode.UPSTREAM_UNAVAILABLE,
            message="Could not reach WeatherFlow API in time.",
            hint="Check network connectivity; retry.",
            details={"operation": operation},
        ) from e


def _decode_stations(operation: Operation, data: dict) -> Any:
    """Decode a stations payload, insisting `stations` is a JSON array.

    The dataclass decoder coerces `{}` to `[]` and passes `null` through, which
    would turn a malformed body into a misleading station_not_found.
    """

    def decode() -> Any:
        if not isinstance(data.get("stations"), list):
            raise TypeError("`stations` is not a JSON array")
        return StationsResponseREST.from_dict(data)

    return _decode(operation, decode)


async def api_get_stations(token: str) -> dict:
    text = await _fetch(token, "stations", operation="stations")
    decoded = _decode_stations("stations", _load_object("stations", text))
    return _decode("stations", decoded.to_dict)


async def api_get_station_id(station_id: int, token: str) -> dict:
    text = await _fetch(token, f"stations/{station_id}", operation="station", station_id=station_id)
    data = _load_object("station", text)
    stations = _decode_stations("station", data).stations
    if not stations:
        raise WeatherFlowError(
            code=ErrorCode.STATION_NOT_FOUND,
            message="Station not found.",
            hint=(
                "Call tempest_get_stations(refresh=true). If the fresh list still "
                "contains this station_id, stop and report the problem to the user."
            ),
            field_name="station_id",
            value=station_id,
            repair=list_stations_repair(refresh=True),
            # No upstream_status — the API returned 200 with an empty list.
            details={"operation": "station"},
        )
    # Check the raw JSON id: the decoder coerces 12345.9 to 12345.
    _check_station_id("station", station_id, data["stations"][0].get("station_id"))
    return _decode("station", lambda: stations[0].to_dict())


async def api_get_forecast(station_id: int, token: str) -> dict:
    text = await _fetch(
        token,
        "better_forecast",
        operation="forecast",
        station_id=station_id,
        params={"station_id": station_id},
    )
    data = _load_object("forecast", text)
    return _decode("forecast", lambda: WeatherDataForecastREST.from_dict(data).to_dict())


async def api_get_observation(station_id: int, token: str) -> dict:
    """Return the raw observation payload.

    Deliberately NOT decoded through weatherflow4py's `ObservationStationREST`:
    that decoder fills missing counters (precip accumulations, lightning counts
    and distance) with 0, erasing the difference between "station reported
    zero" and "station reported nothing" (#147). Our Pydantic model validates
    the raw payload instead and keeps absent readings as None.
    """
    text = await _fetch(
        token, f"observations/station/{station_id}", operation="observation", station_id=station_id
    )
    data = _load_object("observation", text)
    _check_station_id("observation", station_id, data.get("station_id"))
    return data
