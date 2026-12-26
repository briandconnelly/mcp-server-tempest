"""Protocol-era parity: the server targets the sessionless 2026-07-28 revision
but must keep working for handshake-era clients on 2025-11-25.

`fastmcp.Client` negotiates the modern era by default, so the rest of the
suite already exercises 2026-07-28. Each test here runs against both eras so a
regression that only shows up on the handshake path fails loudly.
"""

import json
import os
import re
from unittest.mock import AsyncMock, patch

import fastmcp
import pytest

import mcp_server_tempest.server as server_module
from mcp_server_tempest.middleware import JSON_SCHEMA_DIALECT
from mcp_server_tempest.server import cache, mcp

from .test_server import (
    SAMPLE_FORECAST_DATA,
    SAMPLE_OBSERVATION_DATA,
    SAMPLE_SINGLE_STATION_DATA,
    SAMPLE_STATION_DATA,
)

ERAS = [
    pytest.param("auto", "2026-07-28", id="sessionless-2026-07-28"),
    pytest.param("legacy", "2025-11-25", id="handshake-2025-11-25"),
]
MODES = [pytest.param(p.values[0], id=p.id) for p in ERAS]

TOOL_CALLS = [
    ("tempest_get_stations", {}),
    ("tempest_get_station_details", {"station_id": 12345}),
    ("tempest_get_observation", {"station_id": 12345}),
    ("tempest_get_forecast", {"station_id": 12345}),
    ("tempest_get_capabilities", {}),
]


@pytest.fixture(autouse=True)
def _isolated_upstream():
    """Stub every WeatherFlow call and keep caches out of the picture."""
    cache.clear()
    server_module._fetch_times.clear()
    with (
        patch.dict(os.environ, {"WEATHERFLOW_API_TOKEN": "test-token"}),
        patch.object(server_module, "_get_disk_cache", return_value=None),
        patch.object(server_module, "disk_cache", None),
        patch.object(
            server_module, "api_get_stations", AsyncMock(return_value=SAMPLE_STATION_DATA)
        ),
        patch.object(
            server_module,
            "api_get_station_id",
            AsyncMock(return_value=SAMPLE_SINGLE_STATION_DATA),
        ),
        patch.object(
            server_module, "api_get_observation", AsyncMock(return_value=SAMPLE_OBSERVATION_DATA)
        ),
        patch.object(
            server_module, "api_get_forecast", AsyncMock(return_value=SAMPLE_FORECAST_DATA)
        ),
    ):
        yield
    cache.clear()
    server_module._fetch_times.clear()


@pytest.mark.parametrize(("mode", "revision"), ERAS)
async def test_negotiates_expected_revision(mode, revision):
    async with fastmcp.Client(mcp, mode=mode) as c:
        assert c.protocol_version == revision


@pytest.mark.parametrize("mode", MODES)
async def test_tool_list_is_identical_across_eras(mode):
    async with fastmcp.Client(mcp, mode=mode) as c:
        tools = await c.list_tools()
    assert {t.name for t in tools} == {name for name, _ in TOOL_CALLS}
    for t in tools:
        assert t.input_schema.get("$schema") == JSON_SCHEMA_DIALECT, t.name
        assert (t.output_schema or {}).get("$schema") == JSON_SCHEMA_DIALECT, t.name
        assert t.annotations is not None and t.annotations.read_only_hint is True, t.name


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("tool", "args"), TOOL_CALLS, ids=[name for name, _ in TOOL_CALLS])
async def test_every_tool_succeeds(mode, tool, args):
    async with fastmcp.Client(mcp, mode=mode) as c:
        r = await c.call_tool(tool, args)
    assert not r.is_error
    assert r.structured_content


@pytest.mark.parametrize("mode", MODES)
async def test_server_info_version_across_eras(mode):
    from mcp_server_tempest.server import _PKG_VERSION

    async with fastmcp.Client(mcp, mode=mode) as c:
        if mode == "legacy":
            # Handshake-era: access version from initialize_result
            assert c.initialize_result.server_info.version == _PKG_VERSION
        else:
            # Sessionless/modern: access version from server_info
            assert c.server_info.version == _PKG_VERSION


@pytest.mark.parametrize("mode", MODES)
async def test_invalid_argument_is_structured(mode):
    async with fastmcp.Client(mcp, mode=mode) as c:
        r = await c.call_tool_mcp("tempest_get_observation", {"station_id": -5})
    assert r.is_error is True
    payload = json.loads(r.content[0].text)
    assert payload["code"] == "invalid_argument"
    assert payload["field"] == "station_id"
    assert r.structured_content == payload


async def _cache_hinted_results(c):
    return {
        "tools/list": await c.list_tools_mcp(),
        "resources/list": await c.list_resources_mcp(),
        "resources/templates/list": await c.list_resource_templates_mcp(),
        "resources/read": await c.read_resource_mcp("tempest://capabilities"),
    }


async def test_modern_era_sends_public_cache_hint():
    """SEP-2549: list and resource-read results carry the configured hint."""
    from mcp_server_tempest.server import _LIST_CACHE_TTL_SECONDS

    async with fastmcp.Client(mcp, mode="auto") as c:
        results = await _cache_hinted_results(c)
    for method, r in results.items():
        assert r.ttl_ms == _LIST_CACHE_TTL_SECONDS * 1000, method
        assert r.cache_scope == "public", method


async def test_handshake_era_has_no_cache_hint():
    """2025-11-25 has no ttlMs/cacheScope on the wire; the client sees the
    'do not reuse' default."""
    async with fastmcp.Client(mcp, mode="legacy") as c:
        results = await _cache_hinted_results(c)
    for method, r in results.items():
        assert r.ttl_ms == 0, method
        assert r.cache_scope == "private", method


# -- review-neon F3: advertise only what the server serves --------------------


@pytest.mark.parametrize("mode", MODES)
async def test_advertised_capabilities_are_exactly_what_is_served(mode):
    # FastMCP advertises prompts, logging, change notifications, resource
    # subscriptions and the MCP Apps UI extension for every server. This one
    # uses none of them, so the advertisement is narrowed; pinning the exact
    # value makes a FastMCP upgrade that changes it fail here.
    async with fastmcp.Client(mcp, mode=mode) as c:
        caps = c.initialize_result.capabilities if mode == "legacy" else c.server_capabilities
    assert caps.model_dump(mode="json", by_alias=True, exclude_none=True) == {
        "resources": {"subscribe": False, "listChanged": False},
        "tools": {"listChanged": False},
    }


@pytest.mark.parametrize("mode", MODES)
async def test_capability_filter_is_an_allowlist(mode, monkeypatch):
    # The published contract promises tools and resources only, so anything
    # else is dropped whatever it is: a capability or extension a later
    # FastMCP 4.x starts advertising must not reach clients unreviewed.
    from mcp_types import CompletionsCapability, ServerCapabilities

    low_level = type(mcp._mcp_server)
    real = low_level.get_capabilities

    def with_extras(self, *args, **kwargs) -> ServerCapabilities:
        return real(self, *args, **kwargs).model_copy(
            update={
                "completions": CompletionsCapability(),
                "experimental": {"x": {}},
                "extensions": {"com.example/other": {"a": 1}},
            }
        )

    monkeypatch.setattr(low_level, "get_capabilities", with_extras)
    async with fastmcp.Client(mcp, mode=mode) as c:
        caps = c.initialize_result.capabilities if mode == "legacy" else c.server_capabilities
    assert caps.model_dump(mode="json", by_alias=True, exclude_none=True) == {
        "resources": {"subscribe": False, "listChanged": False},
        "tools": {"listChanged": False},
    }


def test_capability_summary_describes_the_advertisement():
    text = server_module._MCP_PROTOCOL["advertised_capabilities"]
    for phrase in ("tools and resources only", "listChanged", "resources.subscribe", "false"):
        assert phrase in text


# -- review-neon F8: display metadata -----------------------------------------


@pytest.mark.parametrize("mode", MODES)
async def test_server_info_carries_display_metadata(mode):
    async with fastmcp.Client(mcp, mode=mode) as c:
        info = c.initialize_result.server_info if mode == "legacy" else c.server_info
    assert info.name == "WeatherFlow Tempest"
    assert info.description and "read-only" in info.description.lower()
    assert info.website_url == "https://github.com/briandconnelly/mcp-server-tempest"
    assert [(i.src, i.mime_type) for i in info.icons] == [(server_module._ICON_URL, "image/png")]
    assert server_module._ICON_URL.startswith("https://") and server_module._ICON_URL.endswith(
        "icon.png"
    )
    # Pinned to a commit, not a branch: an installed release keeps its icon
    # even if icon.png later moves or changes on main.
    assert re.fullmatch(
        r"https://raw\.githubusercontent\.com/briandconnelly/mcp-server-tempest/[0-9a-f]{40}/icon\.png",
        server_module._ICON_URL,
    )


# -- review-neon F2: resource-read failures carry the error envelope ----------


@pytest.mark.parametrize("mode", MODES)
async def test_unknown_resource_returns_envelope_in_error_data(mode):
    from fastmcp.exceptions import MCPError

    uri = "tempest://sk-secret-looking-value"
    async with fastmcp.Client(mcp, mode=mode) as c:
        with pytest.raises(MCPError) as excinfo:
            await c.read_resource(uri)
        err = excinfo.value.error
        data = err.data
        assert err.code == -32602
        assert data["machine_code"] == "resource_not_found"
        assert data["human_message"] == err.message
        assert "code" not in data and "message" not in data
        assert data["temporary"] is False
        assert data["retry_after_ms"] is None
        assert data["field"] == "uri"
        assert data["request_id"]
        # The URI is caller-supplied text and is never reflected.
        assert "sk-secret" not in json.dumps(data) and "sk-secret" not in err.message
        # The repair is a real, callable surface.
        repair = data["repair"]
        assert repair == {
            "next_step": "read_capabilities",
            "tool": "tempest_get_capabilities",
            "arguments": {},
        }
        r = await c.call_tool(repair["tool"], repair["arguments"])
        assert not r.is_error


@pytest.mark.parametrize("mode", MODES)
async def test_known_resource_still_reads(mode):
    async with fastmcp.Client(mcp, mode=mode) as c:
        contents = await c.read_resource("tempest://capabilities")
    payload = json.loads(contents[0].text)
    assert "resource_not_found" in payload["error_codes"]
    assert "error.data" in payload["error_channel"]
    assert "machine_code" in payload["error_channel"]


@pytest.mark.parametrize("mode", MODES)
async def test_unexpected_resource_failure_is_sanitized_internal_error(mode):
    from fastmcp.exceptions import MCPError

    with patch.object(server_module, "_build_capabilities", side_effect=RuntimeError("s3cret")):
        async with fastmcp.Client(mcp, mode=mode) as c:
            with pytest.raises(MCPError) as excinfo:
                await c.read_resource("tempest://capabilities")
    err = excinfo.value.error
    assert err.code == -32603
    assert err.data["machine_code"] == "internal_error"
    assert err.data["temporary"] is False and err.data["retry_after_ms"] is None
    assert "s3cret" not in json.dumps(err.data) and "s3cret" not in err.message
