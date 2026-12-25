import json
import math
from collections.abc import Callable, Mapping
from typing import Any, Literal, TypeVar

import aiohttp

from .errors import ErrorCode, WeatherFlowError, list_stations_repair

T = TypeVar("T")

# Total per-request budget for an upstream WeatherFlow call (aiohttp would
# otherwise default to ~5 min). Surfaced to agents via
# capabilities()["latency"]; a breach maps to upstream_unavailable
# (temporary: true), so the repair is "retry with backoff".
_REQUEST_TIMEOUT_SECONDS = 15
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_SECONDS)


# WeatherFlow REST base URL. Module-level (not configurable from the
# environment) so a configured token can never be redirected to another host;
# tests patch it in-process to point at a loopback fixture server.
_BASE_URL = "https://swd.weatherflow.com/swd/rest"


def new_session() -> aiohttp.ClientSession:
    """An HTTP session for WeatherFlow calls, owned and closed by the caller.

    Bounded by the request timeout, and with no cookie storage: the token
    travels on each request, so nothing a response sets should persist.
    """
    return aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT, cookie_jar=aiohttp.DummyCookieJar())


async def _get_text(
    token: str,
    endpoint: str,
    params: Mapping[str, Any] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> str:
    """GET a WeatherFlow REST endpoint and return the response body.

    Uses the caller's `session` when one is given (the server's lifespan
    shares one so back-to-back calls reuse a connection); otherwise opens one
    for this request and closes it deterministically. The body is returned as
    text and decoded by the callers, and nothing here writes to stdout, which
    is the MCP stdio transport (#149).
    """
    query = {"token": token, **(params or {})}
    url = f"{_BASE_URL}/{endpoint}"
    headers = {"Accept": "application/json"}
    if session is not None and not session.closed:
        async with session.get(url, params=query, headers=headers) as response:
            response.raise_for_status()
            return await response.text()
    async with new_session() as own:
        async with own.get(url, params=query, headers=headers) as response:
            response.raise_for_status()
            return await response.text()


# What `json.loads` raises for a body that is not JSON: JSONDecodeError, or a
# plain ValueError for an integer literal past the interpreter's digit limit.
# Caught only around the decode call itself (see _decode), so a genuine
# server-side defect still propagates to `_dispatch`'s internal_error boundary.
_PARSE_FAILURE_EXCEPTIONS: tuple[type[Exception], ...] = (json.JSONDecodeError, ValueError)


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


def _check_status(operation: Operation, data: Any, *, required: bool = False) -> None:
    """Reject an HTTP 200 body whose `status` envelope declares failure.

    An absent `status` is not checked unless `required` (the forecast endpoint
    may omit it; the station endpoints never do, so there a body without one
    is not a WeatherFlow response). A present one must be an object whose
    `status_code` is the integer 0; any other shape or code is
    upstream_invalid_response. The upstream status_message is not echoed: it
    is arbitrary upstream text.
    """
    if not isinstance(data, dict):
        return
    if "status" not in data:
        if required:
            raise _invalid(operation, "WeatherFlow API response had no status.")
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


def _finite_float(literal: str) -> float:
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError("non-finite number in JSON body")
    return value


def _reject_constant(token: str) -> float:
    raise ValueError(f"{token} is not valid JSON")


def _load_object(operation: Operation, text: str, *, status_required: bool = False) -> dict:
    """Decode a JSON object body and check its status envelope.

    JSON has no infinity or NaN, but Python's decoder produces them for an
    overflowing literal (`1e400`) and for the bare tokens `NaN`/`Infinity`.
    Such a value would validate as a float, be cached, and then fail every
    time the result is serialized, so the body is refused here instead.
    """
    data = _decode(
        operation,
        lambda: json.loads(text, parse_float=_finite_float, parse_constant=_reject_constant),
    )
    if not isinstance(data, dict):
        raise _invalid(
            operation,
            "Failed to parse WeatherFlow API response.",
            exception_type=type(data).__name__,
        )
    _check_status(operation, data, required=status_required)
    return data


async def _fetch(
    token: str,
    endpoint: str,
    *,
    operation: Operation,
    station_id: int | None = None,
    params: Mapping[str, Any] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> str:
    """Fetch an endpoint body, translating transport and HTTP errors."""
    try:
        return await _get_text(token, endpoint, params, session)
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


def _station_rows(operation: Operation, data: dict) -> list:
    """The payload's `stations` array, insisting it is a JSON array.

    Anything else (`null`, an object, a scalar) is a malformed body, not an
    empty list: treating it as empty would report a misleading
    station_not_found.
    """
    stations = data.get("stations")
    if not isinstance(stations, list):
        raise _invalid(
            operation,
            "Failed to parse WeatherFlow API response.",
            exception_type=type(stations).__name__,
        )
    return stations


# The api_get_* functions return upstream's JSON as-is once its envelope has
# been checked. The response models in models.py are the only decoder, so a
# value is never rounded, defaulted or renamed before it is validated. (An
# earlier weatherflow4py decode step truncated fractional precipitation and
# filled absent lightning counters with 0; see #147 for the same defect on
# the observation path.)


async def api_get_stations(token: str, session: aiohttp.ClientSession | None = None) -> dict:
    text = await _fetch(token, "stations", operation="stations", session=session)
    data = _load_object("stations", text, status_required=True)
    _station_rows("stations", data)
    return data


async def api_get_station_id(
    station_id: int, token: str, session: aiohttp.ClientSession | None = None
) -> dict:
    """Return the one station record from `GET /stations/{id}`."""
    text = await _fetch(
        token,
        f"stations/{station_id}",
        operation="station",
        station_id=station_id,
        session=session,
    )
    stations = _station_rows("station", _load_object("station", text, status_required=True))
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
    station = stations[0]
    if not isinstance(station, dict):
        raise _invalid(
            "station",
            "Failed to parse WeatherFlow API response.",
            exception_type=type(station).__name__,
        )
    _check_station_id("station", station_id, station.get("station_id"))
    return station


async def api_get_forecast(
    station_id: int, token: str, session: aiohttp.ClientSession | None = None
) -> dict:
    text = await _fetch(
        token,
        "better_forecast",
        operation="forecast",
        station_id=station_id,
        params={"station_id": station_id},
        session=session,
    )
    return _load_object("forecast", text)


async def api_get_observation(
    station_id: int, token: str, session: aiohttp.ClientSession | None = None
) -> dict:
    """Return the raw observation payload, checked to be for this station."""
    text = await _fetch(
        token,
        f"observations/station/{station_id}",
        operation="observation",
        station_id=station_id,
        session=session,
    )
    data = _load_object("observation", text)
    _check_station_id("observation", station_id, data.get("station_id"))
    return data
