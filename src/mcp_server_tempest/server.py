"""
WeatherFlow Tempest MCP Server

This module provides a Model Context Protocol (MCP) server for accessing
WeatherFlow Tempest weather station data. It exposes tools for retrieving
real-time weather observations, forecasts, and station metadata.

Features:
- Real-time weather observations from personal weather stations
- Weather forecasts and current conditions
- Station and device metadata
- Automatic caching with configurable TTL
- Support for multiple stations per user account

Setup:
    1. Get an API token from https://tempestwx.com/settings/tokens
    2. Set the WEATHERFLOW_API_TOKEN environment variable
    3. Run the server: mcp-server-tempest

Environment Variables:
    WEATHERFLOW_API_TOKEN: Your WeatherFlow API token (required)
    WEATHERFLOW_CACHE_TTL: In-memory cache TTL in seconds (default: 300;
        0 disables the in-memory cache; negative values fall back to 300)
    WEATHERFLOW_CACHE_SIZE: Maximum in-memory cache entries (default: 100)
    WEATHERFLOW_DISK_CACHE_TTL: Disk cache TTL in seconds (default: 86400).
        Per-token JSON files under
        platformdirs.user_cache_dir("mcp-server-tempest").
        Used by tempest_get_stations and tempest_get_station_details.
        Best-effort: if the directory cannot be created, the server logs one
        warning and runs with the in-memory cache only.

Example Usage:
    # Get available stations
    stations = await client.call_tool("tempest_get_stations")

    # Get current conditions for a specific station
    conditions = await client.call_tool("tempest_get_observation", {"station_id": 12345})

    # Get the forecast
    forecast = await client.call_tool("tempest_get_forecast", {"station_id": 12345})
"""

import hashlib
import json
import logging
import os
import traceback
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from time import time as _now
from typing import Annotated, Any, Generic, Literal, TypeVar

import aiohttp
from cachetools import TTLCache
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.resources import Resource
from fastmcp.tools.base import Tool, ToolResult
from fastmcp.utilities.json_schema import dereference_refs
from jsonschema import Draft202012Validator
from mcp_types import Icon
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field, ValidationError

from .cache import DISK_CACHE_TTL_DEFAULT, DiskCache
from .errors import ErrorCode, WeatherFlowError, _new_request_id
from .middleware import JSON_SCHEMA_DIALECT, TempestContractMiddleware
from .models import (
    OBSERVATION_VALUE_UNITS,
    ForecastResponse,
    ObservationResponse,
    StationResponse,
    StationsResponse,
    Units,
)
from .rest import (
    ISSUES_URL as _ISSUES_URL,
)
from .rest import (
    api_get_forecast,
    api_get_observation,
    api_get_station_id,
    api_get_stations,
    new_session,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")
M = TypeVar("M", bound=BaseModel)

# Capability fingerprint source. Read directly from the installed dist-info,
# not from `__init__.__version__`, because `__init__` imports `server.mcp` and
# the reverse import would be circular. Falls back to "unknown" when the
# package is not installed (e.g. running from a source checkout without
# `uv sync` / `pip install -e .`).
try:
    _PKG_VERSION = version("mcp-server-tempest")
except PackageNotFoundError:
    _PKG_VERSION = "unknown"


# Fingerprint contract version. Bumped when the *inputs* to the hash change,
# so a client can tell "the surface changed" from "the server now measures the
# surface differently". Version 2 hashes complete wire records (see
# _compute_fingerprint); version 1 hashed a hand-enumerated field list that
# omitted tool descriptions and every resource record.
_FINGERPRINT_CONTRACT_VERSION = 2

# The MCP revision this server is authored and tested against, distinct from
# what any given connection negotiates. `accepted_revisions` is read from the
# SDK rather than hardcoded so it cannot drift from what the server will
# actually accept: the SDK serves every handshake-era revision (via
# `initialize`) and every modern sessionless revision (via `server/discover`),
# and offers no server-side way to narrow that set. A plain import, so an SDK
# that moves these constants fails loudly at import instead of letting the
# server publish a revision list it does not honor. 2025-11-25 (the newest
# handshake revision) is covered by tests/test_legacy_protocol.py.
_AUTHORED_PROTOCOL_TARGET = "2026-07-28"
_ACCEPTED_PROTOCOL_REVISIONS = sorted((*HANDSHAKE_PROTOCOL_VERSIONS, *MODERN_PROTOCOL_VERSIONS))

# Freshness hint (SEP-2549 ttlMs/cacheScope) sent on list and resource-read
# results. Tool results are never cacheable; each carries the fingerprint in
# _meta, so a client holding a stale list can detect it.
_LIST_CACHE_TTL_SECONDS = 3600

_MCP_PROTOCOL: dict = {
    "authored_target": _AUTHORED_PROTOCOL_TARGET,
    "accepted_revisions": _ACCEPTED_PROTOCOL_REVISIONS,
    "extensions": [],
    "advertised_capabilities": (
        "server/discover and `initialize` advertise tools and resources only. "
        "tools.listChanged, resources.listChanged and resources.subscribe are "
        "false: the catalogs never change while the server runs. No prompts, "
        "logging, completions, tasks, or extensions are advertised or used."
    ),
    "negotiated_value_is_authoritative": (
        "The revision in force is the one negotiated for the connection: on "
        "sessionless revisions (2026-07-28 and later) the one agreed via "
        "server/discover and carried on every request; on handshake-era "
        "revisions the one `initialize` returned in "
        "InitializeResult.protocolVersion. This object declares the authored "
        "target and the full accepted set, not the active connection's revision."
    ),
}


_KNOWN_CODES: frozenset[str] = frozenset(c.value for c in ErrorCode)


def _parse_structured_tool_error(te: ToolError) -> dict[str, Any] | None:
    """Return the parsed payload if the ToolError message is JSON with a
    known code, else None.

    `WeatherFlowError.to_tool_result` no longer raises ToolError, so this is
    a defensive parse for any ToolError a future helper or framework path
    might still raise directly; anything else is unstructured and must not
    bypass _dispatch's wire-contract enforcement.
    """
    if not te.args:
        return None
    try:
        payload = json.loads(te.args[0])
    except (TypeError, json.JSONDecodeError):
        return None
    if isinstance(payload, dict) and payload.get("code") in _KNOWN_CODES:
        return payload
    return None


async def _dispatch(work: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
    """Run a tool body. Convert WeatherFlowError → a ToolResult carrying the
    structured envelope in both structuredContent and a content[0].text JSON
    mirror; pass through ToolErrors that already carry a structured payload
    the same way; convert everything else (including unstructured
    ToolErrors) → internal_error. Always log with rid.
    """
    rid = _new_request_id()
    try:
        return await work()
    except WeatherFlowError as wfe:
        logger.warning("rid=%s code=%s msg=%s", rid, wfe.code.value, wfe.message)
        return wfe.to_tool_result(rid)
    except ToolError as te:
        # Pass through ONLY if already structured. Plain ToolError("text") from
        # a helper or future framework path would otherwise leak as unstructured
        # text and defeat the wire contract; wrap it as internal_error instead.
        payload = _parse_structured_tool_error(te)
        if payload is not None:
            # Log the payload's own request_id (what the client actually
            # sees), not the rid generated above for this dispatch — the
            # payload was built by whatever raised the pre-structured error.
            logger.debug(
                "rid=%s passing through pre-structured ToolError",
                payload.get("request_id", rid),
            )
            # Hold a pre-serialized payload to the envelope's presence rule
            # too: retry_after_ms is always there, and null unless temporary.
            if not payload.get("temporary"):
                payload["retry_after_ms"] = None
            payload.setdefault("retry_after_ms", None)
            return ToolResult(
                content=json.dumps(payload, separators=(",", ":")),
                structured_content=payload,
                is_error=True,
            )
        logger.error("rid=%s caught unstructured ToolError: %r", rid, te.args)
        wfe = WeatherFlowError(
            code=ErrorCode.INTERNAL_ERROR,
            message="Unexpected server error.",
            hint=f"Check server logs for request_id={rid}.",
        )
        return wfe.to_tool_result(rid)
    except Exception as exc:
        logger.error("rid=%s unexpected: %s\n%s", rid, exc, traceback.format_exc())
        wfe = WeatherFlowError(
            code=ErrorCode.INTERNAL_ERROR,
            message="Unexpected server error.",
            hint=f"Check server logs for request_id={rid}.",
        )
        return wfe.to_tool_result(rid)


def _int_env(name: str, default: int) -> int:
    """Read an integer from an environment variable with a default."""
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        logger.warning("%s=%r is not a valid integer, using default %d", name, value, default)
        return default


# Values are the four response models; typed Any because each entry site
# narrows to its concrete model and a BaseModel bound would force casts at
# every read.
def _cache_ttl() -> int:
    """WEATHERFLOW_CACHE_TTL in seconds. 0 disables the in-memory cache (every
    weather call fetches upstream); a negative value is rejected with a warning
    and falls back to the default."""
    ttl = _int_env("WEATHERFLOW_CACHE_TTL", 300)
    if ttl < 0:
        logger.warning("WEATHERFLOW_CACHE_TTL=%d is negative, using default 300", ttl)
        return 300
    return ttl


_CACHE_TTL = _cache_ttl()

cache: TTLCache[str, Any] = TTLCache(
    maxsize=_int_env("WEATHERFLOW_CACHE_SIZE", 100),
    ttl=_CACHE_TTL,
)

# Epoch seconds of the last upstream fetch per cache key. A bounded TTLCache
# (same shape as the data cache) so it cannot leak relative to it; if an entry
# expires before its data, ts_retrieved is simply omitted on that hit.
_fetch_times: TTLCache[str, float] = TTLCache(
    maxsize=_int_env("WEATHERFLOW_CACHE_SIZE", 100),
    ttl=_CACHE_TTL,
)


@dataclass
class Fetched(Generic[T]):
    """A model plus where it came from, for response _meta."""

    data: T
    cache: Literal["memory", "disk", "miss"]
    ts_epoch: float | None


def _iso(ts_epoch: float | None) -> str | None:
    return None if ts_epoch is None else datetime.fromtimestamp(ts_epoch, tz=UTC).isoformat()


# All convention metadata on tool results lives under this single prefixed
# _meta key (MCP reserves unprefixed _meta names for the protocol; the
# reverse-DNS prefix is the spec's collision guard). Grouped under one key
# rather than three prefixed siblings to keep payloads and the capability
# prose compact.
_META_KEY = "net.bconnelly.tempest/fetch"


def _meta_for(fetched: Fetched) -> dict:
    fetch_meta: dict = {
        "cache": fetched.cache,
        "fingerprint": _FINGERPRINT,
        "fingerprint_contract_version": _FINGERPRINT_CONTRACT_VERSION,
    }
    iso = _iso(fetched.ts_epoch)
    if iso is not None:
        fetch_meta["ts_retrieved"] = iso
    return {_META_KEY: fetch_meta}


disk_cache: DiskCache | None = None


def _station_ttl() -> int:
    """WEATHERFLOW_DISK_CACHE_TTL: the freshness bound advertised for station
    data, whichever cache layer serves it (same parsing as DiskCache)."""
    dc = disk_cache
    if dc is not None:
        return dc.ttl
    return _int_env("WEATHERFLOW_DISK_CACHE_TTL", DISK_CACHE_TTL_DEFAULT)


def _promote_disk_hit(dc: DiskCache, key: str, model: Any, ts: float) -> None:
    """Copy a disk-cache hit into the in-memory cache. Its original fetch time
    travels with it, so _fresh_station_hit still enforces the station bound."""
    cache[key] = model
    _fetch_times[key] = ts


def _fresh_station_hit(key: str) -> tuple[Any, float] | None:
    """The in-memory station entry and its fetch time, when it is within the
    station bound; None otherwise.

    The memory cache's own TTL (WEATHERFLOW_CACHE_TTL) can exceed
    WEATHERFLOW_DISK_CACHE_TTL, and a disk hit promoted near its expiry would
    otherwise live a further memory TTL — either way station data could be
    served older than advertised. Age is measured from the upstream fetch.

    Each cache is read exactly once: an entry can expire between any two
    reads, so the caller works from the snapshot returned here and never
    indexes the cache again.
    """
    model = cache.get(key)
    ts = _fetch_times.get(key)
    if model is None or ts is None or _now() - ts > _station_ttl():
        return None
    return model, ts


_DEFAULT_FORECAST_HOURS = 6
_DEFAULT_FORECAST_DAYS = 2

_STATION_REFRESH_DESCRIPTION = (
    "If true, bypass the server's memory and disk caches and fetch the "
    "station list/record fresh from WeatherFlow. Omit to accept cached station "
    "data up to WEATHERFLOW_DISK_CACHE_TTL old (default 24h). Use after a "
    "station_not_found or auth_forbidden error, whose repair sets it."
)

# Set once DiskCache construction has failed, so the server runs memory-only for
# the rest of the process and warns exactly once instead of on every call.
_disk_cache_unavailable = False


def _get_disk_cache() -> DiskCache | None:
    """Get or lazily initialize the disk cache, scoped to the current API token.

    The disk cache is best-effort: if its directory cannot be created (read-only
    or unavailable cache location) or its configuration is invalid, the server
    degrades to the in-memory cache rather than failing startup or tool calls.
    """
    global disk_cache, _disk_cache_unavailable  # noqa: PLW0603
    if disk_cache is not None or _disk_cache_unavailable:
        return disk_cache
    token = os.getenv("WEATHERFLOW_API_TOKEN")
    if token:
        try:
            disk_cache = DiskCache(token)
        except (OSError, ValueError) as e:
            _disk_cache_unavailable = True
            logger.warning(
                "Station disk cache unavailable (%s: %s); continuing with the in-memory cache only",
                type(e).__name__,
                e,
            )
    return disk_cache


@asynccontextmanager
async def lifespan(server: FastMCP) -> AsyncGenerator[dict[str, Any]]:
    """Validate configuration on startup, pre-warm caches, and own the HTTP
    session the tools share.

    The session lives in this server's lifespan state (not a module global),
    so it belongs to the event loop that serves the requests and is closed
    when the server stops. Sharing it lets back-to-back calls (stations, then
    an observation) reuse one connection.
    """
    token = os.getenv("WEATHERFLOW_API_TOKEN")
    if not token:
        logger.warning(
            "WEATHERFLOW_API_TOKEN is not set. Get a token at https://tempestwx.com/settings/tokens"
        )
    else:
        logger.info("WeatherFlow Tempest server starting")
        dc = _get_disk_cache()
        if dc:
            hit = dc.get_with_age("stations", StationsResponse)
            if hit is not None:
                model, ts = hit
                _promote_disk_hit(dc, "stations", model, ts)
                logger.info(
                    "Pre-warmed stations cache from disk (%d stations)",
                    len(model.stations),
                )
    async with new_session() as session:
        yield {_HTTP_SESSION_KEY: session}


_HTTP_SESSION_KEY = "http_session"


def _http_session(ctx: Context | None) -> aiohttp.ClientSession | None:
    """This server's shared HTTP session, or None outside a running lifespan
    (a direct call, a unit test); the REST layer then opens its own."""
    state = getattr(ctx, "lifespan_context", None)
    session = state.get(_HTTP_SESSION_KEY) if isinstance(state, dict) else None
    return session if isinstance(session, aiohttp.ClientSession) else None


_INSTRUCTIONS = """\
WeatherFlow Tempest — read-only access to the user's own Tempest weather
station(s). Not a global weather service.
Completeness check: this text ends with the line END OF TEMPEST INSTRUCTIONS.
If your copy does not, read tempest://capabilities (or call
tempest_get_capabilities) for the full contract.

DO NOT USE for:
- Locations away from the user's station, or general/global weather —
  use a public weather API
- Air quality, pollen, smoke index; severe-weather alerts, radar,
  watches/warnings — not provided
- Historical analysis: the live API keeps no archive

REQUIRED:
- Never guess a station_id. Without one, call tempest_get_stations first;
  if it returns exactly one station, use it without asking.
- A result's `units` describes its values (observations: always metric).
  `station_units` (observations only) is the owner's display preference,
  NOT the values' units: convert to it when presenting. Never assume °F/mph.
- Prefer RFC3339 `*_at` fields over epoch seconds. A reading's age is
  `observed_at`, not `retrieved_at`; `observation_available: false` means
  no current reading.
- On an error, branch on `code` (`machine_code` on a failed resource read).
  Call `repair`'s `tool` with its `arguments` (check details.repair_changes
  for clamped values); with no repair, pick from details.allowed or follow
  `hint`. `temporary: true`: retry after `retry_after_ms` (null: back off).
  If a refreshed station list still has a rejected station_id, stop and tell
  the user.
- Pass refresh=true when the user needs data newer than the cache: weather
  is up to WEATHERFLOW_CACHE_TTL old (300s), station data up to
  WEATHERFLOW_DISK_CACHE_TTL (24h).

TOOL SELECTION:
- "List my stations / what can they measure" -> tempest_get_stations
- "Station hardware / sensor environment" -> tempest_get_station_details
- "Current conditions / right now" -> tempest_get_observation(station_id)
- "Forecast / later / tomorrow / this week" -> tempest_get_forecast(station_id)
- "What can this server do" -> tempest_get_capabilities

USE THIS SERVER when the user asks about:
- Current conditions on their station ("is it raining", "how warm is it",
  "wind speed", "humidity", "UV", "pressure", "any lightning nearby")
- Their local forecast ("will it rain tomorrow", "this week's outlook",
  "10-day forecast")
- Station inventory, location, devices ("what stations do I have", "where
  is my station", "elevation", "what timezone")

NOTES:
- tempest_get_stations returns `station_items`, the sensors each station
  reports (air_temperature_humidity, wind, rain, ...), which usually answers
  "what can my station measure". Only tempest_get_station_details returns the
  `capabilities` list, which adds each sensor's indoor/outdoor environment.
- tempest_get_forecast also returns a current snapshot, but
  tempest_get_observation is lighter for current-only questions.
- tempest_get_forecast returns 6 hourly / 2 daily unless you pass hours/days;
  0 skips a series. Entry counts come from hours/days alone; detailed=True
  adds field density (null fields, station coordinates) and never changes how
  many entries come back. `truncated` (with `truncation_hint`) flags an
  upstream shortfall against the requested or default count.

AMBIENT STATE: a memory cache (WEATHERFLOW_CACHE_TTL, WEATHERFLOW_CACHE_SIZE)
and, for the station tools, a disk cache (WEATHERFLOW_DISK_CACHE_TTL) under
platformdirs.user_cache_dir("mcp-server-tempest").

SETUP (required): WEATHERFLOW_API_TOKEN — get one at
https://tempestwx.com/settings/tokens.

TRANSPORT: stdio.

SERVER SURFACE: mcp-server-tempest@{version}. tempest://capabilities (or
tempest_get_capabilities) holds the full contract: error envelope, caching,
protocol revisions, and the surface fingerprint.
END OF TEMPEST INSTRUCTIONS
""".format(version=_PKG_VERSION)

# Display metadata for human-facing client pickers. The icon is served from
# the repository because the 282 KB file is not shipped in the wheel.
_REPOSITORY_URL = "https://github.com/briandconnelly/mcp-server-tempest"
# Pinned to the commit that added icon.png, not a branch, so an installed
# release keeps its icon if the file later moves or changes on main.
_ICON_URL = (
    "https://raw.githubusercontent.com/briandconnelly/mcp-server-tempest/"
    "1787fdd5c128c803c8be796b80a326dc5ce26559/icon.png"
)

# Create the MCP server
mcp = FastMCP(
    name="WeatherFlow Tempest",
    version=_PKG_VERSION,
    description=(
        "Read-only access to the user's own WeatherFlow Tempest weather "
        "station(s): current conditions, forecast, and station details."
    ),
    website_url=_REPOSITORY_URL,
    icons=[Icon(src=_ICON_URL, mime_type="image/png")],
    instructions=_INSTRUCTIONS,
    lifespan=lifespan,
    on_duplicate="error",
    # SEP-2549 freshness hint on tools/list, resources/list,
    # resources/templates/list and resources/read. None of these change while
    # the process runs, and tempest://capabilities holds no per-user data.
    cache_ttl=_LIST_CACHE_TTL_SECONDS,
    cache_scope="public",
)
mcp.add_middleware(TempestContractMiddleware())


def _get_api_token(env_var: str = "WEATHERFLOW_API_TOKEN") -> str:
    if not (token := os.getenv(env_var)):
        raise WeatherFlowError(
            code=ErrorCode.AUTH_MISSING,
            message=f"{env_var} is not configured.",
            hint=(f"Set {env_var}. Generate a token at https://tempestwx.com/settings/tokens"),
        )
    return token


# ---------------------------------------------------------------------------
# Output schemas and field exclusion sets.
#
# Tools return filtered dicts (via model_dump(exclude=...)) to reduce LLM
# context, but we still want clients to see a typed outputSchema. We generate
# schemas from the Pydantic models and then mark only the *actually excluded*
# fields as non-required so that:
#   - Clients know exactly which fields are guaranteed vs. optional
#   - FastMCP's output validation passes for filtered responses
#   - The schema accurately describes what the tool returns
# ---------------------------------------------------------------------------


def _lock_additional_properties(obj: Any) -> None:
    """Recursively fill in ``additionalProperties: false`` on every object
    schema that does not already declare a value for ``additionalProperties``.

    The conditional guard preserves explicit declarations: a future model
    with ``model_config = ConfigDict(extra="allow")`` would cause Pydantic
    to emit ``additionalProperties: true`` in the generated schema, and
    that intent should survive the lockdown. Today no model opts in (and
    ``test_runtime_models_remain_permissive`` asserts ``extra="ignore"``
    everywhere), so the helper acts as a default-filling pass on every
    object schema in practice.

    Locks the published JSON Schema (output contract) without touching the
    runtime Pydantic models — those keep their default ``extra="ignore"`` so
    benign upstream additions to the WeatherFlow API still parse cleanly and
    are dropped on serialization. Drift detection happens on what we emit,
    not what we ingest.
    """
    if isinstance(obj, dict):
        if obj.get("type") == "object" and "additionalProperties" not in obj:
            obj["additionalProperties"] = False
        for value in obj.values():
            _lock_additional_properties(value)
    elif isinstance(obj, list):
        for item in obj:
            _lock_additional_properties(item)


def _strip_titles(obj: Any) -> None:
    """Recursively delete every ``title`` annotation from a JSON Schema tree.

    Pydantic emits a ``title`` on every property and ``$defs`` entry, each a
    title-cased echo of the field/model name (``air_temperature`` ->
    "Air Temperature", ``uv`` -> "Uv"). Titles carry no validation semantics
    and add nothing an agent can't read off the field name, yet they account
    for ~16% of the published output-schema bytes that clients pay for on
    ``tools/list``. Stripping them is the largest validation-safe lever for
    shrinking the tool catalog (see issue #69). Interpretive ``description``
    strings are deliberately left untouched.

    Only the JSON Schema ``title`` *keyword* (a string annotation) is removed.
    A model field literally named ``title`` appears as ``properties["title"]``
    whose value is a schema (a dict), so guarding on ``str`` preserves it
    instead of deleting the whole property.
    """
    if isinstance(obj, dict):
        if isinstance(obj.get("title"), str):
            del obj["title"]
        for value in obj.values():
            _strip_titles(value)
    elif isinstance(obj, list):
        for item in obj:
            _strip_titles(item)


def _strip_examples(obj: Any) -> None:
    """Recursively delete every JSON Schema ``examples`` *keyword*.

    Pydantic copies ``Field(examples=[...])`` into the published output
    schema; examples carry no validation semantics and cost bytes on every
    ``tools/list`` (measured 482 bytes, 2026-09-27). The keyword's value is a
    list, so guarding on ``list`` preserves a property literally named
    ``examples`` (whose value is a schema dict).
    """
    if isinstance(obj, dict):
        if isinstance(obj.get("examples"), list):
            del obj["examples"]
        for value in obj.values():
            _strip_examples(value)
    elif isinstance(obj, list):
        for item in obj:
            _strip_examples(item)


_SCALAR_TYPES = frozenset({"string", "integer", "number", "boolean"})
# Keywords that may sit beside a scalar `type` when it is widened to include
# null. Each is an annotation or constrains only numbers or strings, so it
# ignores null. Anything else (enum, const, not, allOf, $ref, ...) could
# reject null once hoisted, so a branch carrying one is left as a union.
_NULL_SAFE_KEYWORDS = frozenset(
    {
        "type",
        "title",
        "description",
        "format",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
    }
)


def _compact_nullables(obj: Any) -> None:
    """Rewrite Pydantic's nullable-scalar form into JSON Schema's native one.

    Pydantic publishes `T | None = None` as
    ``{"anyOf": [{"type": T, ...}, {"type": "null"}], "default": null}``.
    For a plain scalar that is exactly ``{"type": [T, "null"], ...}``, provided
    every keyword on the branch is in ``_NULL_SAFE_KEYWORDS``. The flat form
    is smaller on every ``tools/list`` and avoids a union where none is
    needed. Any other branch is left alone: a ``$ref``, an object or array, or
    one with a keyword that could reject null once hoisted (``enum``,
    ``const``, ``not``, ...).

    ``"default": null`` is dropped wherever it appears. It is an annotation
    with no validation effect, and on an output schema it says nothing a
    consumer can act on.
    """
    if isinstance(obj, dict):
        if obj.get("default", ...) is None:
            del obj["default"]
        branches = obj.get("anyOf")
        if isinstance(branches, list) and len(branches) == 2:
            nulls = [b for b in branches if b == {"type": "null"}]
            others = [b for b in branches if b != {"type": "null"}]
            if len(nulls) == 1 and len(others) == 1:
                branch = others[0]
                if (
                    isinstance(branch, dict)
                    and branch.get("type") in _SCALAR_TYPES
                    and branch.keys() <= _NULL_SAFE_KEYWORDS
                    and not branch.keys() & obj.keys()
                ):
                    del obj["anyOf"]
                    obj.update(branch)
                    obj["type"] = [branch["type"], "null"]
        for value in obj.values():
            _compact_nullables(value)
    elif isinstance(obj, list):
        for item in obj:
            _compact_nullables(item)


def _refs_in(obj: Any) -> set[str]:
    """Every ``#/$defs/<name>`` target referenced anywhere under ``obj``.

    Descends into a ``$defs`` container's *members* only when ``obj`` is that
    member — the top-level call is handed a root with ``$defs`` stripped, so
    reachability starts from the schema proper rather than from every
    definition trivially referencing itself.
    """
    found: set[str] = set()
    if isinstance(obj, dict):
        ref = obj.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            found.add(ref.removeprefix("#/$defs/"))
        for key, value in obj.items():
            if key != "$defs":
                found |= _refs_in(value)
    elif isinstance(obj, list):
        for item in obj:
            found |= _refs_in(item)
    return found


def _prune_unreferenced_defs(schema: dict) -> None:
    """Drop ``$defs`` entries nothing reaches, transitively.

    Omitting a property (see ``omitted_fields`` below) can orphan the
    definitions it alone referenced. Leaving them behind would publish a
    sub-schema for data the tool cannot return — the same
    schema-contradicts-behavior defect omission is meant to fix — and would
    bill every client for the bytes on ``tools/list``.
    """
    defs = schema.get("$defs")
    if not defs:
        return

    reachable = _refs_in({k: v for k, v in schema.items() if k != "$defs"})
    frontier = set(reachable)
    while frontier:
        discovered: set[str] = set()
        for name in frontier:
            if name in defs:
                discovered |= _refs_in(defs[name]) - reachable
        reachable |= discovered
        frontier = discovered

    for name in set(defs) - reachable:
        del defs[name]
    if not defs:
        del schema["$defs"]


def _relaxed_schema(
    model_class: type[BaseModel],
    optional_fields: dict[str, set[str]],
    omitted_fields: dict[str, set[str]] | None = None,
) -> dict:
    """Generate a JSON schema where only specified fields are made non-required.

    Args:
        model_class: The Pydantic model to generate the schema from.
        optional_fields: Mapping of schema definition name (or "$root" for the
            top-level object) to the set of field names that should be removed
            from that definition's ``required`` list.
        omitted_fields: Same mapping shape, but the named properties are
            deleted from the schema outright rather than merely made optional.
            Use this where a tool can *never* populate a field its model
            declares, so the published contract does not advertise data the
            handler always drops. The handler's ``exclude`` set must omit the
            same fields, or the response fails output validation against the
            locked (``additionalProperties: false``) schema.

    Strips redundant Pydantic ``title`` annotations (see :func:`_strip_titles`)
    and locks every object schema with ``additionalProperties: false`` so
    clients can detect drift if a tool response sprouts a field that wasn't
    in the contract.
    """
    schema = model_class.model_json_schema(mode="serialization")

    def _relax(obj: dict, name: str) -> None:
        fields = optional_fields.get(name, set())
        if fields and "required" in obj:
            obj["required"] = [r for r in obj["required"] if r not in fields]

    def _omit(obj: dict, name: str) -> None:
        fields = (omitted_fields or {}).get(name, set())
        if not fields:
            return
        properties = obj.get("properties", {})
        for field_name in fields:
            properties.pop(field_name, None)
        if "required" in obj:
            obj["required"] = [r for r in obj["required"] if r not in fields]

    # Top-level
    _relax(schema, "$root")
    _omit(schema, "$root")

    # $defs
    for def_name, defn in schema.get("$defs", {}).items():
        _relax(defn, def_name)
        _omit(defn, def_name)

    _prune_unreferenced_defs(schema)
    _strip_titles(schema)
    _strip_examples(schema)
    _compact_nullables(schema)
    _lock_additional_properties(schema)

    # Stamp the dialect at generation time (not only via the on_list_tools
    # middleware) so the advertised output schema and the fingerprinted schema
    # are identical — the fingerprint genuinely covers the declared dialect.
    schema["$schema"] = JSON_SCHEMA_DIALECT

    return schema


# `capabilities` is omitted outright rather than merely relaxed: upstream's
# `GET /stations` never populates it (only `GET /stations/{id}` does), so
# publishing it here would advertise data this tool cannot return and point
# agents at the wrong tool for "what can my station measure". The
# WeatherStation model keeps the field because StationResponse subclasses it
# and tempest_get_station_details genuinely returns it. Dropping the property
# orphans the StationCapability definition, which _prune_unreferenced_defs
# then removes from this schema only.
_RETRIEVED_AT_SCHEMA: dict = {
    "type": "string",
    "format": "date-time",
    "description": (
        "RFC3339 UTC time this server fetched the data from WeatherFlow; it may "
        "have been served from cache since, so compare it with the current time "
        "for the data's age. Omitted when unknown."
    ),
}


def _with_retrieved_at(schema: dict) -> dict:
    """Advertise the optional top-level `retrieved_at` a fetching tool adds."""
    schema["properties"]["retrieved_at"] = dict(_RETRIEVED_AT_SCHEMA)
    return schema


def _stamp_retrieved_at(result: dict, fetched: Fetched) -> dict:
    iso = _iso(fetched.ts_epoch)
    if iso is not None:
        result["retrieved_at"] = iso
    return result


_STATIONS_SCHEMA = _with_retrieved_at(
    _relaxed_schema(
        StationsResponse,
        {},
        # Every field the handler always strips is omitted, not merely made
        # optional, so the schema never advertises data the tool cannot return.
        omitted_fields={
            "WeatherStation": {"capabilities", "created_epoch", "last_modified_epoch"},
            "StationMeta": {"share_with_wf", "share_with_wu"},
            "StationItem": {"station_item_id", "location_id", "location_item_id"},
        },
    )
)

_STATION_SCHEMA = _with_retrieved_at(
    _relaxed_schema(
        StationResponse,
        # device_id is returned (it joins a capability to its device) but
        # upstream may omit it.
        {"StationCapability": {"device_id"}},
        omitted_fields={
            "$root": {"created_epoch", "last_modified_epoch"},
            "StationMeta": {"share_with_wf", "share_with_wu"},
            "StationItem": {"station_item_id", "location_id", "location_item_id"},
            "StationCapability": {"agl", "show_precip_final"},
        },
    )
)

_FORECAST_SCHEMA = _with_retrieved_at(
    _relaxed_schema(
        ForecastResponse,
        {
            "$root": {"latitude", "longitude", "timezone_offset_minutes"},
            "CurrentConditions": {"lightning_strike_last_at"},
        },
        omitted_fields={
            "CurrentConditions": {"icon"},
            "DailyForecast": {"icon", "precip_icon"},
            "HourlyForecast": {"icon"},
        },
    )
)

# Observation fields detailed mode still emits as explicit null.
_OBSERVATION_DETAILED_NULLS: frozenset[str] = frozenset(
    {"lightning_strike_last_epoch", "lightning_strike_last_at"}
)


def _observation_schema() -> dict:
    """Observation schema: every measurement is optional (#147/#148).

    Stations omit readings they don't report, and the handler omits an absent
    reading rather than emitting null, so each measurement is published as
    optional and non-nullable. Only `timestamp`/`observed_at` stay required;
    the "no strike recorded" lightning timestamps keep their explicit null.
    """
    schema = _relaxed_schema(
        ObservationResponse,
        {
            "$root": {"latitude", "longitude", "elevation", "is_public"},
            "WeatherObservation": {"lightning_strike_last_at", "wind_direction_cardinal"},
        },
        omitted_fields={"$root": {"outdoor_keys"}},
    )
    obs = schema["$defs"]["WeatherObservation"]
    for name, prop in obs["properties"].items():
        if name in _OBSERVATION_DETAILED_NULLS:
            continue
        # A nullable scalar (already flattened by _compact_nullables) ...
        kinds = prop.get("type")
        if isinstance(kinds, list):
            non_null = [k for k in kinds if k != "null"]
            if len(non_null) == 1:
                prop["type"] = non_null[0]
            continue
        # ... or a nullable enum, which stays a union.
        if "anyOf" in prop:
            variants = [v for v in prop["anyOf"] if v.get("type") != "null"]
            if len(variants) == 1:
                del prop["anyOf"]
                prop.update(variants[0])
    return schema


_OBSERVATION_SCHEMA = _with_retrieved_at(_observation_schema())


# Output schema for tempest_get_capabilities. Deliberately permissive
# (additionalProperties: true): the capability summary grows additively, and
# new informational fields must not be a breaking change for clients that
# validate against this schema. Only the keys agents branch on are required.
_CAPABILITIES_OUTPUT_SCHEMA: dict = {
    "$schema": JSON_SCHEMA_DIALECT,
    "type": "object",
    "additionalProperties": True,
    "required": [
        "name",
        "scope",
        "not_in_scope",
        "tools",
        "error_codes",
        "version",
        "fingerprint",
        "fingerprint_contract_version",
    ],
    "properties": {
        "name": {"type": "string"},
        "transport": {"type": "string"},
        "scope": {"type": "string"},
        "not_in_scope": {"type": "array", "items": {"type": "string"}},
        "tools": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": True,
                "required": ["name", "purpose"],
                "properties": {
                    "name": {"type": "string"},
                    "purpose": {"type": "string"},
                },
            },
        },
        "error_codes": {"type": "array", "items": {"type": "string"}},
        "version": {"type": "string"},
        "fingerprint": {"type": "string"},
        "fingerprint_contract_version": {"type": "integer"},
    },
}


# Static, agent-visible capability contract. Folded into the fingerprint (see
# _compute_fingerprint) so any change to this prose — scope, negative scope,
# tool purposes, the error envelope — moves the fingerprint, and served
# verbatim by the tempest://capabilities resource. Excludes the
# self-referential `fingerprint` and the already-fingerprinted `version` /
# `error_codes`, which _build_capabilities() adds back at serve time.
_CAPABILITY_CONTRACT: dict = {
    "name": "WeatherFlow Tempest",
    "transport": "stdio",
    "scope": (
        "Read-only access to the user's own WeatherFlow Tempest station(s) — "
        "not a global weather service."
    ),
    "not_in_scope": [
        "Global, regional, or arbitrary-location weather — use a public weather API",
        "Air quality, pollen, smoke index",
        "Severe-weather alerts, radar imagery, watches/warnings",
        "Historical/archive analysis beyond the live API",
    ],
    "tools": [
        {
            "name": "tempest_get_stations",
            "purpose": "List the user's stations, locations, devices.",
        },
        {
            "name": "tempest_get_station_details",
            "purpose": (
                "Deep config/hardware/location for one station, plus the "
                "sensor capabilities the station list omits."
            ),
        },
        {
            "name": "tempest_get_observation",
            "purpose": "Current conditions for one station.",
        },
        {
            "name": "tempest_get_forecast",
            "purpose": "Hourly + daily forecast plus a current snapshot.",
        },
        {
            "name": "tempest_get_capabilities",
            "purpose": (
                "Structured surface summary; mirrors the tempest://capabilities "
                "resource for clients without resource support."
            ),
        },
    ],
    "error_channel": (
        "One envelope, two carriers. A failed tool call is an isError tool "
        "result with the envelope in `structuredContent` and an identical "
        "compact-JSON copy in `content[0].text` for clients that only read "
        "text content. A failed resources/read is a JSON-RPC error with the "
        "same envelope in `error.data`, where `code` and `message` are "
        "spelled `machine_code` and `human_message` (so nothing sits beside "
        "JSON-RPC's numeric error.code under the same name); every other "
        "field is identical. The envelope is {code, message, temporary, "
        "retry_after_ms, request_id} plus optional hint, field, value, "
        "repair, details. Branch on `code` / `machine_code` (see "
        "error_codes), not the message or the numeric JSON-RPC code; treat "
        "an unrecognized code as a generic failure (codes are added "
        "additively). `retry_after_ms` is always present: a non-negative "
        "integer when `temporary` is true and the delay is known, else null "
        "(retry with backoff when temporary; always null when `temporary` is "
        "false). `repair`, when present, is one callable next step "
        "{next_step, tool, arguments}: call `tool` with `arguments` exactly, "
        "after checking details.repair_changes, which lists every value the "
        "repair clamped ({argument, repair_value, requested}). When an "
        "argument's value cannot be corrected without changing its meaning "
        "(e.g. a non-boolean refresh, a non-integer hours), there is no "
        "`repair` and no details.repair_changes; details.allowed gives the "
        "published {type, minimum, maximum} of every rejected argument. A "
        "call to an unregistered tool name returns code "
        "unknown_tool; a read of an unknown resource URI returns "
        "machine_code resource_not_found (JSON-RPC -32602) with `field` "
        '"uri" and a repair to tempest_get_capabilities. `field`, `value` '
        "and `hint` sit at the top level of the envelope, not inside "
        "`details`. `field` always names a published input parameter (or "
        "`uri` for a resource read); an unknown argument is reported as "
        "details.unknown_argument (the first one), and several as "
        "details.unknown_arguments (all, in order); a name not shaped like a "
        'parameter (lowercase snake_case) is reported as "[redacted]". '
        "`value` echoes only numeric/boolean inputs; string inputs, unknown "
        "arguments' values and resource URIs are never reflected, since they "
        "may be misplaced secrets. Optional fields are omitted when absent."
    ),
    "fingerprint_covers": (
        "The authored surface an agent plans against: version, the complete wire "
        "record of every tool (name, title, description, input schema, output "
        "schema, annotations, _meta) exactly as tools/list returns it, the "
        "complete record of every resource as resources/list returns it, error "
        "codes, instructions, the protocol contract, and this capability "
        "contract. Because whole records are hashed rather than a field list, "
        "fields the MCP types gain later are covered automatically. Read "
        "fingerprint_contract_version alongside the fingerprint: it identifies "
        "WHAT is hashed, so a change to it means the surface is measured "
        "differently, not that the surface itself changed. Not hashed: the "
        "capability advertisement in server/discover / initialize and the "
        "server's display metadata (description, website, icon)."
    ),
    "protocol": _MCP_PROTOCOL,
    "latency": (
        "Each tool makes at most one upstream WeatherFlow call with a 15s total "
        "timeout; a breach returns upstream_unavailable (temporary). Cached "
        "reads return immediately."
    ),
    "timestamps": (
        "Upstream weather timestamps are Unix epoch seconds, as provided by "
        "WeatherFlow; interpret local-time fields with the station's IANA "
        "`timezone`. Server-generated timestamps are RFC3339 UTC `*_at` twins of "
        "those epochs: `observed_at` and `lightning_strike_last_at` on "
        "observation entries and forecast `current_conditions`; `day_start_at`, "
        "`sunrise_at`, and `sunset_at` on daily forecasts; `starts_at` on hourly "
        "forecasts. `retrieved_at` is on every fetching tool's result, and "
        'ts_retrieved in _meta["net.bconnelly.tempest/fetch"].'
    ),
    "units": (
        "Observation values are metric/SI, described by the result's `units` "
        "object; forecast values are described by the forecast result's own "
        "`units`; `station_units` is the owner's display preference, not the "
        "units of the values, and only tempest_get_observation returns it."
    ),
    "caching": (
        "In-memory (WEATHERFLOW_CACHE_TTL, default 300s; 0 disables it) for "
        "every tool that fetches upstream (stations, station_details, "
        "observation, forecast); stations and station_details additionally "
        "use a best-effort disk cache (WEATHERFLOW_DISK_CACHE_TTL, default "
        "86400s), skipped if its directory is unavailable. The memory cache "
        "holds up to WEATHERFLOW_CACHE_SIZE entries (default 100). The disk "
        "cache survives restarts and lives in a per-token subdirectory "
        "(hash-keyed, so accounts never share entries) under "
        'platformdirs.user_cache_dir("mcp-server-tempest"). '
        "Each fetching tool's "
        'result carries cache provenance under _meta["net.bconnelly.tempest/'
        'fetch"]: {cache, fingerprint, fingerprint_contract_version, '
        "ts_retrieved}; ts_retrieved is included when the fetch time is known "
        "(it may be omitted on some cache hits). tempest_get_capabilities is "
        "static — no upstream fetch or cache — so its _meta carries only "
        "{fingerprint, fingerprint_contract_version}."
        " Results also carry `retrieved_at` (RFC3339 UTC) in structuredContent; "
        "use it for data age, since some clients do not show _meta to the model. "
        "Pass refresh=true to any data tool to bypass the cache (memory and, for "
        "station tools, disk)."
        " On 2026-07-28 and later, tools/list, resources/list, "
        "resources/templates/list and resources/read results carry the cache "
        f"hint ttlMs={_LIST_CACHE_TTL_SECONDS * 1000}, cacheScope=public: none "
        "of them change while the server runs. Tool-call results are never "
        "cacheable."
    ),
}


def _local_components() -> dict:
    """FastMCP's private local component registry.

    Read synchronously — the public list_tools()/list_resources() APIs are
    async and unusable at import time, where the fingerprint is computed.
    Raises if the registry has moved (a FastMCP upgrade) so every caller fails
    with one diagnosable message instead of a bare AttributeError.
    """
    try:
        return mcp._local_provider._components  # noqa: SLF001
    except AttributeError as exc:
        raise RuntimeError(
            "FastMCP's local component registry has moved; cannot compute the "
            "capability fingerprint. Update _local_components for this "
            "FastMCP version."
        ) from exc


def _local_tool_components() -> dict[str, Tool]:
    """Registered Tool components keyed by wire name, from the local registry.

    Raises if the registry is empty, so the capability fingerprint fails
    loudly instead of silently hashing the wrong contract.
    """
    tools = {c.name: c for c in _local_components().values() if isinstance(c, Tool)}
    if not tools:
        raise RuntimeError(
            "FastMCP local tool registry is empty; cannot compute the capability fingerprint."
        )
    return tools


def _to_wire_schema_form(record: dict) -> dict:
    """Put a record's schemas into the exact form clients receive, in place.

    Two serve-time transforms stand between a registered component and the
    wire, and the fingerprint is only honest if it hashes the far side of
    both:

    1. FastMCP's dereference middleware (on by default,
       ``FastMCP(dereference_schemas=True)``) inlines every ``$ref`` so the
       published schema is self-contained. ``to_mcp_tool()`` does not — it
       still carries ``$defs``.
    2. TempestContractMiddleware.on_list_tools stamps the JSON Schema dialect.
       It mutates the live component dicts, so applying the same setdefault
       here also keeps _compute_fingerprint() idempotent across the first
       tools/list — otherwise the pre- and post-middleware hashes would
       differ.

    test_fingerprinted_tool_records_match_list_tools compares the result
    byte-for-byte against list_tools(), so if a FastMCP upgrade moves either
    transform this fails loudly instead of hashing a shape no client sees.
    """
    for key in ("inputSchema", "outputSchema"):
        schema = record.get(key)
        if isinstance(schema, dict):
            schema = dereference_refs(schema)
            schema.setdefault("$schema", JSON_SCHEMA_DIALECT)
            record[key] = schema
    return record


def _wire_tool_records() -> dict[str, dict]:
    """Complete `Tool` records for every registered tool, as clients receive
    them from tools/list.

    Hashing the whole canonical record — rather than a hand-picked list of
    fields — is what makes the fingerprint's coverage claim honest. It sweeps
    in name, title, description, inputSchema, outputSchema, annotations, and
    `_meta` together, and it keeps covering fields the MCP `Tool` type gains
    later (icons, execution metadata) without anyone remembering to extend
    this function. Contract version 1 enumerated fields by hand and silently
    omitted tool descriptions, the primary input to tool selection.

    Tests compare this against mcp.list_tools() so registry or serialization
    drift fails loudly.
    """
    return {
        name: _to_wire_schema_form(
            component.to_mcp_tool().model_dump(exclude_none=True, mode="json", by_alias=True)
        )
        for name, component in _local_tool_components().items()
    }


def _wire_resource_records() -> dict[str, dict]:
    """Complete `Resource` records, keyed by URI, as clients receive them from
    resources/list.

    The resource catalog is agent-visible surface too: renaming
    tempest://capabilities or rewriting its description changes what an agent
    plans against. Contract version 1 hashed no resource record at all, so
    either edit was invisible to a fingerprint-caching client.

    Selects by ``isinstance`` rather than probing for a ``to_mcp_resource``
    attribute: a FastMCP upgrade that renamed that method would make an
    attribute probe skip every resource and silently hash an empty catalog,
    which is the exact coverage loss this function exists to close.
    test_fingerprinted_resource_records_match_list_resources is the backstop
    either way.
    """
    records: dict[str, dict] = {}
    for component in _local_components().values():
        if not isinstance(component, Resource):
            continue
        record = component.to_mcp_resource().model_dump(
            exclude_none=True, mode="json", by_alias=True
        )
        records[str(record["uri"])] = record
    return records


def _require_tool_descriptions(records: dict[str, dict]) -> None:
    """Refuse to publish a catalog whose tools have no descriptions.

    Tool descriptions come from docstrings, which `python -OO` discards. An
    -OO run therefore serves every tool with its primary selection guidance
    missing — an agent choosing between five same-prefixed weather tools gets
    names and schemas only. That is a worse failure than not starting, and it
    is silent: the catalog still validates and the tools still work.

    Never paper over it by substituting a placeholder or normalizing the
    missing description away before hashing. Absent descriptions ARE a
    different agent-visible surface, so a fingerprint that hid the difference
    would be lying about what the client received.
    """
    undescribed = sorted(name for name, record in records.items() if not record.get("description"))
    if undescribed:
        raise RuntimeError(
            "Tools are missing descriptions: "
            f"{', '.join(undescribed)}. Tool descriptions come from docstrings; "
            "running under `python -OO` strips them and would serve a catalog "
            "agents cannot select from. Run without -OO."
        )


def _compute_fingerprint() -> str:
    """Deterministic hash of the agent-visible authored surface.

    Contract version 2 (see _FINGERPRINT_CONTRACT_VERSION). Hashes complete
    wire records — every `Tool` record from tools/list and every `Resource`
    record from resources/list — plus package version, error codes, the
    instructions text, the MCP protocol contract, and _CAPABILITY_CONTRACT.
    Hashing whole records rather than a hand-picked field list is what makes
    the coverage claim honest: tool descriptions, titles, `_meta`, and the
    resource catalog are all swept in, as is any field the MCP types gain
    later.

    Version 1 enumerated fields by hand and omitted tool descriptions (the
    primary input to tool selection) and every resource record. It justified
    the description exclusion as avoiding fingerprint churn on prose polish,
    which mistook the fingerprint doing its job for a cost: a changed
    selection document is exactly what a caching client must be told about.

    Output schemas are no longer hashed separately — each rides inside its
    tool's wire record, so the module-level _*_SCHEMA constants are covered
    via the records rather than by name.

    Must be called after all tools are registered: the records come from the
    live registry, so the _FINGERPRINT assignment sits at the end of this
    module.
    """
    tool_records = _wire_tool_records()
    _require_tool_descriptions(tool_records)
    surface = json.dumps(
        {
            "fingerprint_contract_version": _FINGERPRINT_CONTRACT_VERSION,
            "version": _PKG_VERSION,
            "tools": sorted(tool_records),
            "tool_records": tool_records,
            "resource_records": _wire_resource_records(),
            "error_codes": sorted(c.value for c in ErrorCode),
            "instructions": _INSTRUCTIONS,
            "protocol": _MCP_PROTOCOL,
            "capability_contract": _CAPABILITY_CONTRACT,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(surface.encode()).hexdigest()[:16]


# The server skips its own output validation when a ToolResult carries _meta,
# so we validate here against the same locked schemas before shipping. A
# failure means the response drifted from the published contract — a server
# bug, surfaced as internal_error rather than handed to the agent.
# values are Draft202012Validator; annotated Any because jsonschema ships no py.typed
_OUTPUT_VALIDATORS: dict[str, Any] = {
    "stations": Draft202012Validator(_STATIONS_SCHEMA),
    "station": Draft202012Validator(_STATION_SCHEMA),
    "forecast": Draft202012Validator(_FORECAST_SCHEMA),
    "observation": Draft202012Validator(_OBSERVATION_SCHEMA),
    "capabilities": Draft202012Validator(_CAPABILITIES_OUTPUT_SCHEMA),
}


def _validated(schema_key: str, result: dict, meta: dict) -> ToolResult:
    validator = _OUTPUT_VALIDATORS[schema_key]
    if not validator.is_valid(result):
        # str() each path element: paths mix str keys and int indices, and
        # sorting heterogeneous types would raise TypeError and mask the real
        # validation error.
        errs = sorted(
            validator.iter_errors(result),
            key=lambda e: [str(x) for x in e.path],
        )
        raise WeatherFlowError(
            code=ErrorCode.INTERNAL_ERROR,
            message="Response failed output-schema validation.",
            hint="Server contract drift; report at "
            "https://github.com/briandconnelly/mcp-server-tempest/issues",
            details={"validation_error": errs[0].message},
        )
    return ToolResult(structured_content=result, meta=meta)


def _build_capabilities() -> dict:
    # The static contract (_CAPABILITY_CONTRACT) is fingerprinted; version,
    # fingerprint, and error_codes are stamped in at serve time. error_codes
    # is sorted here from the live ErrorCode enum (the fingerprint hashes the
    # same sorted list separately), so the two can never disagree.
    return {
        **_CAPABILITY_CONTRACT,
        "version": _PKG_VERSION,
        "fingerprint": _FINGERPRINT,
        "fingerprint_contract_version": _FINGERPRINT_CONTRACT_VERSION,
        "error_codes": sorted(c.value for c in ErrorCode),
    }


@mcp.resource(
    "tempest://capabilities",
    name="Server capabilities",
    description="Structured summary: scope, negative scope, tools, error codes, fingerprint.",
    mime_type="application/json",
)
def capabilities() -> dict:
    return _build_capabilities()


# `capabilities` is dropped wholesale here, matching its omission from
# _STATIONS_SCHEMA. Upstream's station-list payload carries no `capabilities`
# key at all; the model's `None` default materialized one, which we then
# serialized as `capabilities: null` — a value that reads as "this station
# reports no sensors" rather than "ask tempest_get_station_details", the tool
# that actually returns it.
_STATIONS_EXCLUDE: dict = {
    "stations": {
        "__all__": {
            "created_epoch": True,
            "last_modified_epoch": True,
            "capabilities": True,
            "station_meta": {"share_with_wf", "share_with_wu"},
            "station_items": {
                "__all__": {"station_item_id", "location_id", "location_item_id"},
            },
        },
    },
}

_STATION_EXCLUDE: dict = {
    "created_epoch": True,
    "last_modified_epoch": True,
    "station_meta": {"share_with_wf", "share_with_wu"},
    "station_items": {
        "__all__": {"station_item_id", "location_id", "location_item_id"},
    },
    "capabilities": {
        "__all__": {"agl", "show_precip_final"},
    },
}

_FORECAST_EXCLUDE: dict = {
    "current_conditions": {"icon"},
    "forecast": {
        "daily": {"__all__": {"icon", "precip_icon"}},
        "hourly": {"__all__": {"icon"}},
    },
}

_OBSERVATION_EXCLUDE: dict = {
    "outdoor_keys": True,
}

# Fields to drop from each observation in summary mode.
_OBSERVATION_SUMMARY_FIELDS: set[str] = {
    "barometric_pressure",
    "station_pressure",
    "heat_index",
    "wind_chill",
    "wet_bulb_temperature",
    "wet_bulb_globe_temperature",
    "delta_t",
    "air_density",
    "brightness",
    "precip_accum_local_day_final",
    "precip_accum_local_yesterday_final",
    "precip_analysis_type_yesterday",
    "precip_minutes_local_day",
    "precip_minutes_local_yesterday",
    "precip_minutes_local_yesterday_final",
}


async def _notify_progress(ctx: Context | None, *, progress: float, total: float) -> None:
    """Best-effort ctx.report_progress. Progress notifications are advisory: a
    send failure (transport hiccup, disconnect) must never turn an
    otherwise-successful fetch into an internal_error."""
    if ctx is None:
        return
    try:
        await ctx.report_progress(progress=progress, total=total)
    except Exception as exc:  # noqa: BLE001 - advisory notification, never fatal
        logger.debug("ctx.report_progress notification dropped: %s", exc)


def _parse_upstream(model_class: type[M], data: Any, operation: str) -> M:
    """Validate an upstream payload into our response model.

    A payload that does not match the model is an upstream contract violation,
    reported as upstream_invalid_response, not a server defect.
    """
    try:
        return model_class.model_validate(data)
    except ValidationError as exc:
        raise WeatherFlowError(
            code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
            message="WeatherFlow API response did not match the expected shape.",
            hint=f"Report at {_ISSUES_URL} if persistent.",
            details={
                "operation": operation,
                "exception_type": type(exc).__name__,
                "error_count": exc.error_count(),
            },
        ) from exc


def _strip_observation_units(raw: dict) -> dict:
    """Remove an upstream `units` key so the result's `units` stays server-derived.

    Observation values are always metric/SI (#160). A supplied `units` that
    is not exactly that contract is rejected rather than allowed to relabel
    the values.
    """
    if "units" not in raw:
        return raw
    rest = {k: v for k, v in raw.items() if k != "units"}
    try:
        supplied = Units.model_validate(raw["units"])
    except ValidationError:
        supplied = None
    if supplied != OBSERVATION_VALUE_UNITS:
        raise WeatherFlowError(
            code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
            message="WeatherFlow observation declared units other than metric/SI.",
            hint=f"Report at {_ISSUES_URL} if persistent.",
            details={"operation": "observation"},
        )
    return rest


def _valid_stations_hit(model: StationsResponse) -> bool:
    # Entries cached before status checking (#161) may record a failure.
    return model.status.status_code == 0


async def _get_stations_data(
    ctx: Context | None, use_cache: bool = True
) -> Fetched[StationsResponse]:
    """Shared logic for getting stations data."""
    token = _get_api_token()

    hit = _fresh_station_hit("stations") if use_cache else None
    if hit is not None and _valid_stations_hit(hit[0]):
        logger.debug("Using cached station data")
        return Fetched(hit[0], "memory", hit[1])

    dc = _get_disk_cache()
    if use_cache and dc:
        disk_hit = dc.get_with_age("stations", StationsResponse)
        if disk_hit is not None and _valid_stations_hit(disk_hit[0]):
            model, ts = disk_hit
            logger.debug("Using disk-cached station data")
            _promote_disk_hit(dc, "stations", model, ts)
            return Fetched(model, "disk", ts)

    await _notify_progress(ctx, progress=0, total=1)
    logger.debug("Getting available stations via the Tempest API")
    model = _parse_upstream(
        StationsResponse, await api_get_stations(token, session=_http_session(ctx)), "stations"
    )
    ts = _now()
    cache["stations"] = model
    _fetch_times["stations"] = ts
    if dc:
        dc.set("stations", model)
    await _notify_progress(ctx, progress=1, total=1)
    # Return this request's own model and timestamp: the cache entries may have
    # expired or been evicted by a concurrent request during the await above.
    return Fetched(model, "miss", ts)


async def _get_station_details_data(
    station_id: int, ctx: Context | None, use_cache: bool = True
) -> Fetched[StationResponse]:
    """Shared logic for getting station details data."""
    token = _get_api_token()

    cache_id = f"station_id_{station_id}"

    # A cached entry for another station (cached before #159) is a miss.
    hit = _fresh_station_hit(cache_id) if use_cache else None
    if hit is not None and hit[0].station_id == station_id:
        logger.debug("Using cached station data for station %s", station_id)
        return Fetched(hit[0], "memory", hit[1])

    dc = _get_disk_cache()
    if use_cache and dc:
        disk_hit = dc.get_with_age(cache_id, StationResponse)
        if disk_hit is not None and disk_hit[0].station_id == station_id:
            model, ts = disk_hit
            logger.debug("Using disk-cached station data for station %s", station_id)
            _promote_disk_hit(dc, cache_id, model, ts)
            return Fetched(model, "disk", ts)

    await _notify_progress(ctx, progress=0, total=1)
    logger.debug("Getting station ID data for station %s via the Tempest API", station_id)
    model = _parse_upstream(
        StationResponse,
        await api_get_station_id(station_id, token, session=_http_session(ctx)),
        "station",
    )
    ts = _now()
    cache[cache_id] = model
    _fetch_times[cache_id] = ts
    if dc:
        dc.set(cache_id, model)
    await _notify_progress(ctx, progress=1, total=1)
    return Fetched(model, "miss", ts)


async def _get_forecast_data(
    station_id: int, ctx: Context | None, use_cache: bool = True
) -> Fetched[ForecastResponse]:
    """Shared logic for getting forecast data."""
    token = _get_api_token()

    cache_id = f"forecast_{station_id}"
    # One read: an entry can expire between a membership test and an index.
    cached = cache.get(cache_id) if use_cache else None
    if cached is not None:
        logger.debug("Using cached forecast data for station %s", station_id)
        return Fetched(cached, "memory", _fetch_times.get(cache_id))

    await _notify_progress(ctx, progress=0, total=1)
    logger.debug("Getting forecast for station %s via the Tempest API", station_id)
    result = await api_get_forecast(station_id, token, session=_http_session(ctx))
    model = _parse_upstream(ForecastResponse, {**result, "station_id": station_id}, "forecast")
    ts = _now()
    cache[cache_id] = model
    _fetch_times[cache_id] = ts
    await _notify_progress(ctx, progress=1, total=1)
    return Fetched(model, "miss", ts)


async def _get_observation_data(
    station_id: int, ctx: Context | None, use_cache: bool = True
) -> Fetched[ObservationResponse]:
    """Shared logic for getting observation data."""
    token = _get_api_token()

    cache_id = f"observation_{station_id}"
    cached = cache.get(cache_id) if use_cache else None
    if cached is not None:
        logger.debug("Using cached observation data for station %s", station_id)
        return Fetched(cached, "memory", _fetch_times.get(cache_id))

    await _notify_progress(ctx, progress=0, total=1)
    logger.debug("Getting observations for station %s via the Tempest API", station_id)
    raw = _strip_observation_units(
        await api_get_observation(station_id, token, session=_http_session(ctx))
    )
    model = _parse_upstream(ObservationResponse, raw, "observation")
    ts = _now()
    cache[cache_id] = model
    _fetch_times[cache_id] = ts
    await _notify_progress(ctx, progress=1, total=1)
    return Fetched(model, "miss", ts)


# Annotation policy, applied to every tool below. openWorldHint reflects the
# tool's interaction boundary, per the MCP tool-annotations guidance: the four
# WeatherFlow-backed tools reach an external service and return externally
# mutable data (live weather, station config that can change outside this
# server), so they are open-world (True); tempest_get_capabilities is static
# and local, so it stays closed-world (False). idempotentHint is omitted
# because the MCP spec defines it as meaningful only when readOnlyHint is false.
@mcp.tool(
    name="tempest_get_stations",
    tags={"weather", "stations"},
    annotations={
        "title": "Get Weather Stations",
        "readOnlyHint": True,
        "openWorldHint": True,
    },
    output_schema=_STATIONS_SCHEMA,
)
async def get_stations(
    refresh: Annotated[
        bool,
        Field(default=False, description=_STATION_REFRESH_DESCRIPTION),
    ] = False,
    ctx: Context | None = None,
) -> ToolResult:
    """List the user's weather stations.

    Use when: station_id is unknown, or for general inventory ("what
    stations do I have", "where", "what devices"). Covers most
    inventory questions without a follow-up call to tempest_get_station_details.

    Don't use for: current conditions (-> tempest_get_observation) or forecasts
    (-> tempest_get_forecast).

    Output: list of stations with id, name, location (lat, lon, timezone),
    devices, and `station_items` — the sensors each station reports, which
    usually answers "what can my station measure". Admin/internal fields are
    excluded. There is no `capabilities` field here; call
    tempest_get_station_details(station_id) if you need each sensor's
    indoor/outdoor environment.

    Errors: auth_missing / auth_invalid / auth_forbidden (see `hint`);
    rate_limited / upstream_unavailable (temporary: retry after
    retry_after_ms; null: back off). Full catalog: tempest_get_capabilities
    or tempest://capabilities (error_codes, error_channel).

    Scope: the user's own WeatherFlow Tempest station(s) only — not a global
    or arbitrary-location weather service.
    """

    async def _work() -> ToolResult:
        fetched = await _get_stations_data(ctx, use_cache=not refresh)
        result = _stamp_retrieved_at(fetched.data.model_dump(exclude=_STATIONS_EXCLUDE), fetched)
        return _validated("stations", result, _meta_for(fetched))

    return await _dispatch(_work)


@mcp.tool(
    name="tempest_get_station_details",
    tags={"weather", "stations"},
    annotations={
        "title": "Get Weather Station Information",
        "readOnlyHint": True,
        "openWorldHint": True,
    },
    output_schema=_STATION_SCHEMA,
)
async def get_station_details(
    station_id: Annotated[
        int, Field(description="The station ID to get information for", gt=0, strict=True)
    ],
    refresh: Annotated[
        bool,
        Field(default=False, description=_STATION_REFRESH_DESCRIPTION),
    ] = False,
    ctx: Context | None = None,
) -> ToolResult:
    """Get configuration, devices, hardware, and location for one specific station.

    Use when: you need the `capabilities` list, which adds each sensor's
    indoor/outdoor environment to the sensor inventory that
    tempest_get_stations already returns as `station_items`. Also for one
    station's hardware, location ("where is my station", "elevation", "what's
    my timezone"), or station-level metadata.

    Don't use for: weather data (-> tempest_get_observation, -> tempest_get_forecast).

    Workflow: requires station_id from tempest_get_stations.

    Output: detailed station record — sensor capabilities, devices, location,
    metadata. Apart from `capabilities`, this repeats the matching
    tempest_get_stations entry; skip it if you already have that and don't
    need capabilities.

    Errors: station_not_found (follow `repair`); auth_missing / auth_invalid /
    auth_forbidden (see `hint`); rate_limited / upstream_unavailable
    (temporary: retry after retry_after_ms; null: back off). Full catalog:
    tempest_get_capabilities or tempest://capabilities (error_codes,
    error_channel).

    Scope: the user's own WeatherFlow Tempest station(s) only — not a global
    or arbitrary-location weather service.
    """

    async def _work() -> ToolResult:
        fetched = await _get_station_details_data(station_id, ctx, use_cache=not refresh)
        result = _stamp_retrieved_at(fetched.data.model_dump(exclude=_STATION_EXCLUDE), fetched)
        return _validated("station", result, _meta_for(fetched))

    return await _dispatch(_work)


@mcp.tool(
    name="tempest_get_forecast",
    tags={"weather", "forecast"},
    annotations={
        "title": "Get Weather Forecast for a Station",
        "readOnlyHint": True,
        "openWorldHint": True,
    },
    output_schema=_FORECAST_SCHEMA,
)
async def get_forecast(
    station_id: Annotated[
        int, Field(description="The ID of the station to get forecast for", gt=0, strict=True)
    ],
    hours: Annotated[
        int | None,
        Field(
            default=None,
            description=(
                "Number of hourly forecasts to return; 0 omits the hourly series. "
                "Omit for the default depth of 6. Independent of `detailed`, which "
                "changes field density only. Must be a JSON integer."
            ),
            ge=0,
            le=48,
            strict=True,
        ),
    ] = None,
    days: Annotated[
        int | None,
        Field(
            default=None,
            description=(
                "Number of daily forecasts to return; 0 omits the daily series. "
                "Omit for the default depth of 2. Independent of `detailed`, which "
                "changes field density only. Must be a JSON integer."
            ),
            ge=0,
            le=10,
            strict=True,
        ),
    ] = None,
    detailed: Annotated[
        bool,
        Field(
            default=False,
            description=(
                "If true, return full field density (including null fields and "
                "station coordinates). Default is a condensed summary. Controls "
                "field density only — entry counts come from hours/days alone."
            ),
        ),
    ] = False,
    refresh: Annotated[
        bool,
        Field(
            default=False,
            description=(
                "If true, bypass the server's cache and fetch fresh data from "
                "WeatherFlow. Omit to accept cached data up to "
                "WEATHERFLOW_CACHE_TTL old (default 300s); `retrieved_at` says when "
                "it was fetched."
            ),
        ),
    ] = False,
    ctx: Context | None = None,
) -> ToolResult:
    """Get the weather forecast for a station — includes a current snapshot
    plus hourly and daily forecasts.

    Use when: user asks about future weather ("will it rain tomorrow", "this
    weekend", "10-day forecast", "next few hours").

    Don't use for: current-only questions when tempest_get_observation will do —
    this returns a much larger response. If you need both current AND
    future, this tool covers both in one call.

    Workflow: requires station_id from tempest_get_stations. Entry counts come
    from hours/days alone (default 6 hourly / 2 daily when omitted); detailed
    changes field density, not how many entries come back. Pass hours=0 or
    days=0 to skip a series you don't need (e.g. days=10, hours=0 for a
    10-day outlook). `truncated` is true when upstream supplied fewer entries
    than the requested count, or than the default depth for an omitted axis;
    `truncation_hint` then states the shortfall.

    Output: current snapshot + hourly + daily forecasts, with RFC3339 `*_at`
    twins of the epoch times (sunrise_at, sunset_at, starts_at, ...). Read
    `units` for the units of these values (WeatherFlow returns metric by
    default). This result has no `station_units`: to present in the owner's
    preferred units, read `station_units` from tempest_get_observation.
    A current-conditions reading WeatherFlow did not report is omitted (null
    with detailed=True), never 0, so a present 0 is a measured zero.
    `precip_type` is WeatherFlow's own string, passed through unchanged.

    Errors: station_not_found (follow `repair`); auth_missing / auth_invalid /
    auth_forbidden (see `hint`); rate_limited / upstream_unavailable
    (temporary: retry after retry_after_ms; null: back off). Full catalog:
    tempest_get_capabilities or tempest://capabilities (error_codes,
    error_channel).

    Scope: the user's own WeatherFlow Tempest station(s) only — not a global
    or arbitrary-location weather service.
    """

    async def _work() -> ToolResult:
        fetched = await _get_forecast_data(station_id, ctx, use_cache=not refresh)
        result = fetched.data.model_dump(exclude=_FORECAST_EXCLUDE, exclude_none=not detailed)

        all_hourly = result["forecast"]["hourly"]
        all_daily = result["forecast"]["daily"]

        # Entry counts depend on hours/days ONLY — never on `detailed`, which
        # controls field density alone (exclude_none above, metadata pops
        # below). Omitting an axis means the default depth (6 hourly / 2
        # daily) in both modes.
        #
        # `detailed` used to also mean "all available entries" when hours/days
        # were omitted, which made one boolean move row count 38x (6 -> 230
        # hourly on a live station, a ~76 KB response) while leaving field
        # density untouched. Worse, it returned more hourly entries than the
        # `hours` maximum the input schema publishes. Row count is now the
        # sole province of hours/days, whose schema bounds (<=48, <=10) cap
        # the response for every caller.
        target_hours = _DEFAULT_FORECAST_HOURS if hours is None else hours
        target_days = _DEFAULT_FORECAST_DAYS if days is None else days
        result["forecast"]["hourly"] = all_hourly[:target_hours]
        result["forecast"]["daily"] = all_daily[:target_days]
        if not detailed:
            for key in ("latitude", "longitude", "timezone_offset_minutes"):
                result.pop(key, None)

        returned_hours = len(result["forecast"]["hourly"])
        returned_days = len(result["forecast"]["daily"])

        # `truncated` is measured against the EFFECTIVE target — the explicit
        # count, or the default depth when the axis was omitted — so a short
        # default response is never mistaken for complete coverage. The only
        # cause is an upstream shortfall: WeatherFlow supplied fewer entries.
        truncated = returned_hours < target_hours or returned_days < target_days

        # returned_* are always factual; requested_* echo only what the agent
        # explicitly passed (omitted when None), so they never report a default
        # the agent didn't choose.
        result["truncated"] = truncated
        result["returned_hours"] = returned_hours
        result["returned_days"] = returned_days
        if hours is not None:
            result["requested_hours"] = hours
        else:
            result.pop("requested_hours", None)
        if days is not None:
            result["requested_days"] = days
        else:
            result.pop("requested_days", None)

        # Factual shortfall note, not a repair — the data does not exist
        # upstream, so there is no parameter change that recovers it.
        if truncated:
            shortfalls = []
            if returned_hours < target_hours:
                asked = "default" if hours is None else "requested"
                shortfalls.append(
                    f"upstream returned only {returned_hours} hourly entries "
                    f"for {asked}_hours={target_hours}"
                )
            if returned_days < target_days:
                asked = "default" if days is None else "requested"
                shortfalls.append(
                    f"upstream returned only {returned_days} daily entries "
                    f"for {asked}_days={target_days}"
                )
            result["truncation_hint"] = "; ".join(shortfalls)
        else:
            result.pop("truncation_hint", None)

        result = _stamp_retrieved_at(result, fetched)
        return _validated("forecast", result, _meta_for(fetched))

    return await _dispatch(_work)


@mcp.tool(
    name="tempest_get_observation",
    tags={"weather", "observations"},
    annotations={
        "title": "Get Current Weather Observations for a Station",
        "readOnlyHint": True,
        "openWorldHint": True,
    },
    output_schema=_OBSERVATION_SCHEMA,
)
async def get_observation(
    station_id: Annotated[
        int, Field(description="The ID of the station to get observations for", gt=0, strict=True)
    ],
    detailed: Annotated[
        bool,
        Field(
            default=False,
            description=(
                "If true, add secondary fields (heat index, wind chill, wet bulb, "
                "wet bulb globe temperature (WBGT), delta-T, air density, "
                "brightness, station/barometric pressure, final precip totals) "
                "and station coordinates. Default is a condensed summary."
            ),
        ),
    ] = False,
    refresh: Annotated[
        bool,
        Field(
            default=False,
            description=(
                "If true, bypass the server's cache and fetch fresh data from "
                "WeatherFlow. Omit to accept cached data up to "
                "WEATHERFLOW_CACHE_TTL old (default 300s); `retrieved_at` says when "
                "it was fetched."
            ),
        ),
    ] = False,
    ctx: Context | None = None,
) -> ToolResult:
    """Get the most recent weather observations from a station — current
    conditions including temperature, humidity, pressure, wind, precipitation,
    solar/UV, and lightning.

    Use when: the user asks about right-now conditions ("how warm is it",
    "is it raining", "any lightning"). Lighter and faster than tempest_get_forecast
    for current-only questions.

    Don't use for: future weather (-> tempest_get_forecast).

    Pass detailed=True only when the answer needs a field the summary omits,
    whether or not the user names it: for example heat index, wind chill, wet
    bulb, WBGT, delta-T (spray safety), air density, brightness,
    `station_pressure` / `barometric_pressure`, final or per-minute
    precipitation totals, or station coordinates. The summary already
    carries `sea_level_pressure` and `pressure_trend`, and is what most
    answers need.

    Workflow: requires station_id from tempest_get_stations.

    Output: current observations, including `wind_direction_cardinal`.
    `observation_available` is false (and `obs` empty) when the station has
    no current reading — say so rather than reporting conditions. Judge the
    reading's age by `observed_at`, not `retrieved_at` (the fetch time).
    A reading the station did not report is omitted from its observation
    entry rather than sent as 0, so a present 0 is a measured zero. (In
    detailed mode only the lightning_strike_last_epoch/_at timestamps are
    null when no strike is recorded.)
    Values are metric/SI — read `units`.
    `station_units` is the owner's display preference, not the units of the
    values; convert to it when presenting to the user.

    Errors: station_not_found (follow `repair`); auth_missing / auth_invalid /
    auth_forbidden (see `hint`); rate_limited / upstream_unavailable
    (temporary: retry after retry_after_ms; null: back off). Full catalog:
    tempest_get_capabilities or tempest://capabilities (error_codes,
    error_channel).

    Scope: the user's own WeatherFlow Tempest station(s) only — not a global
    or arbitrary-location weather service.
    """

    async def _work() -> ToolResult:
        fetched = await _get_observation_data(station_id, ctx, use_cache=not refresh)

        if detailed:
            result = fetched.data.model_dump(exclude=_OBSERVATION_EXCLUDE)
            # Omit readings the station did not report so absence is never
            # mistaken for a measured zero; keep the long-standing explicit
            # nulls for the "no strike recorded" lightning timestamps.
            result["obs"] = [
                {k: v for k, v in obs.items() if v is not None or k in _OBSERVATION_DETAILED_NULLS}
                for obs in result["obs"]
            ]
        else:
            result = fetched.data.model_dump(exclude=_OBSERVATION_EXCLUDE, exclude_none=True)
            for obs in result["obs"]:
                for field_name in _OBSERVATION_SUMMARY_FIELDS:
                    obs.pop(field_name, None)
            for key in ("latitude", "longitude", "elevation", "is_public"):
                result.pop(key, None)

        result["observation_available"] = bool(result["obs"])

        result = _stamp_retrieved_at(result, fetched)
        return _validated("observation", result, _meta_for(fetched))

    return await _dispatch(_work)


@mcp.tool(
    name="tempest_get_capabilities",
    tags={"discovery"},
    annotations={
        "title": "Get Server Capabilities",
        "readOnlyHint": True,
        "openWorldHint": False,
    },
    output_schema=_CAPABILITIES_OUTPUT_SCHEMA,
)
async def get_capabilities() -> ToolResult:
    """Describe this server: scope, negative scope, tools, error codes,
    caching/latency behavior, and the capability fingerprint.

    Use when: you need the structured surface summary and your client does
    not expose MCP resources — this mirrors the tempest://capabilities
    resource exactly. Also useful to detect surface changes cheaply: compare
    `fingerprint` against a cached value instead of re-reading every tool.

    Don't use for: weather or station data (-> tempest_get_stations,
    tempest_get_observation, tempest_get_forecast).

    Output: static capability summary. Requires no API token and makes no
    upstream call.

    Errors:
    - invalid_argument — an unknown argument was passed (this tool takes none);
      omit it and retry
    - internal_error — server bug; report at
      https://github.com/briandconnelly/mcp-server-tempest/issues

    Scope: describes this server only — read-only access to the user's own
    WeatherFlow Tempest station(s), not a global or arbitrary-location
    weather service.
    """

    async def _work() -> ToolResult:
        return _validated(
            "capabilities",
            _build_capabilities(),
            {
                _META_KEY: {
                    "fingerprint": _FINGERPRINT,
                    "fingerprint_contract_version": _FINGERPRINT_CONTRACT_VERSION,
                }
            },
        )

    return await _dispatch(_work)


# Computed after every tool above is registered: the fingerprint derives tool
# names and input schemas from the live registry (see _compute_fingerprint).
# Tool bodies and the capabilities resource only read this at request time,
# so the late assignment is safe.
_FINGERPRINT = _compute_fingerprint()


if __name__ == "__main__":
    mcp.run()
