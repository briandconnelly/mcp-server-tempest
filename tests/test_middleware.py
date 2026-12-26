"""Wire-level tests for TempestContractMiddleware via fastmcp.Client."""

import json
import os
from unittest.mock import patch

import fastmcp
import pytest

DIALECT = "https://json-schema.org/draft/2020-12/schema"


@pytest.fixture(autouse=True)
def _set_token():
    with patch.dict(os.environ, {"WEATHERFLOW_API_TOKEN": "test-token"}):
        yield


def _client():
    from mcp_server_tempest.server import mcp

    return fastmcp.Client(mcp)


async def test_negative_station_id_returns_structured_invalid_argument():
    async with _client() as c:
        r = await c.call_tool(
            "tempest_get_observation",
            {"station_id": -5},
            raise_on_error=False,
        )
    assert r.is_error
    payload = json.loads(r.content[0].text)
    assert payload["code"] == "invalid_argument"
    assert payload["field"] == "station_id"
    assert payload["value"] == -5
    assert payload["temporary"] is False
    assert "request_id" in payload
    # #78: the envelope must also be in structuredContent, not just text.
    assert r.structured_content == payload


async def test_negative_station_id_carries_structured_content_at_wire_level():
    # Same case as above, but via the raw MCP protocol result (no FastMCP
    # client-side parsing) to lock in that isError and structuredContent
    # both survive on the wire (#78). The SDK exposes them as snake_case
    # attributes; the wire keys stay camelCase..
    async with _client() as c:
        raw = await c.call_tool_mcp("tempest_get_observation", {"station_id": -5})
    assert raw.is_error is True
    assert raw.structured_content is not None
    text_payload = json.loads(raw.content[0].text)
    assert raw.structured_content == text_payload
    assert text_payload["code"] == "invalid_argument"
    assert text_payload["field"] == "station_id"


async def test_unknown_argument_returns_structured_invalid_argument():
    async with _client() as c:
        r = await c.call_tool("tempest_get_stations", {"bogus": 1}, raise_on_error=False)
    assert r.is_error
    payload = json.loads(r.content[0].text)
    assert payload["code"] == "invalid_argument"
    assert payload["details"]["unknown_argument"] == "bogus"
    assert "field" not in payload


async def test_unknown_secret_named_arg_value_not_reflected():
    # A secret misplaced as an unknown argument must not be echoed back into
    # model context / transcripts / client logs (issue #57).
    secret = "sk-super-secret-value"
    async with _client() as c:
        r = await c.call_tool("tempest_get_stations", {"api_token": secret}, raise_on_error=False)
    assert r.is_error
    payload = json.loads(r.content[0].text)
    assert payload["code"] == "invalid_argument"
    assert payload["details"]["unknown_argument"] == "api_token"
    assert "field" not in payload
    assert "value" not in payload
    assert secret not in r.content[0].text


async def test_string_value_for_known_int_field_not_reflected():
    # All tool inputs are numeric/bool; a string is never legitimate and is the
    # secret-leak vector, so its value is dropped (issue #57).
    secret = "sk-secret-as-station-id"
    async with _client() as c:
        r = await c.call_tool(
            "tempest_get_observation", {"station_id": secret}, raise_on_error=False
        )
    assert r.is_error
    payload = json.loads(r.content[0].text)
    assert payload["code"] == "invalid_argument"
    assert payload["field"] == "station_id"
    assert "value" not in payload
    assert secret not in r.content[0].text


async def test_tools_use_tempest_prefix():
    async with _client() as c:
        names = {t.name for t in await c.list_tools()}
    assert names == {
        "tempest_get_stations",
        "tempest_get_station_details",
        "tempest_get_observation",
        "tempest_get_forecast",
        "tempest_get_capabilities",
    }


async def test_station_not_found_repair_references_prefixed_name():
    from mcp_server_tempest.errors import ErrorCode, WeatherFlowError, list_stations_repair

    wfe = WeatherFlowError(
        code=ErrorCode.STATION_NOT_FOUND,
        message="Station not found.",
        hint="Call tempest_get_stations to list valid station_ids.",
        field_name="station_id",
        value=99999,
        repair=list_stations_repair(),
    )
    with patch("mcp_server_tempest.server.api_get_observation", side_effect=wfe):
        async with _client() as c:
            r = await c.call_tool(
                "tempest_get_observation", {"station_id": 99999}, raise_on_error=False
            )
    assert r.is_error
    payload = json.loads(r.content[0].text)
    assert payload["code"] == "station_not_found"
    assert payload["repair"] == list_stations_repair()
    assert "tempest_get_stations" in payload["hint"]
    assert payload["temporary"] is False
    assert "request_id" in payload
    # #78: the envelope must also be in structuredContent, not just text.
    assert r.structured_content == payload


async def test_every_tool_advertises_schema_dialect():
    async with _client() as c:
        tools = await c.list_tools()
    assert tools
    for t in tools:
        assert t.input_schema.get("$schema") == DIALECT, t.name
        assert (t.output_schema or {}).get("$schema") == DIALECT, t.name


async def test_every_tool_description_states_station_scope():
    async with _client() as c:
        tools = await c.list_tools()
    for t in tools:
        assert "not a global" in (t.description or "").lower(), t.name


async def _call(name, args):
    async with _client() as c:
        r = await c.call_tool(name, args, raise_on_error=False)
    assert r.is_error
    return json.loads(r.content[0].text), r.content[0].text


async def test_out_of_range_hours_repairs_to_bound_preserving_intent():
    payload, _ = await _call(
        "tempest_get_forecast", {"station_id": 1, "hours": 100, "detailed": True}
    )
    assert payload["repair"] == {
        "next_step": "retry_with_corrected_arguments",
        "tool": "tempest_get_forecast",
        "arguments": {"station_id": 1, "detailed": True, "hours": 48},
    }
    # The clamp changes the request, so it is disclosed, not silent.
    assert payload["details"]["repair_changes"] == [
        {"argument": "hours", "repair_value": 48, "requested": 100}
    ]


async def test_below_minimum_hours_repairs_to_lower_bound():
    payload, _ = await _call("tempest_get_forecast", {"station_id": 1, "hours": -1})
    assert payload["repair"]["arguments"] == {"station_id": 1, "hours": 0}


async def test_repair_fixes_every_invalid_argument_at_once():
    # Pydantic reports both errors; a repair that fixed only `hours` would
    # hand the agent a retry that fails again on `days`.
    payload, _ = await _call("tempest_get_forecast", {"station_id": 1, "hours": 100, "days": -1})
    assert payload["details"]["error_count"] == 2
    assert payload["repair"] == {
        "next_step": "retry_with_corrected_arguments",
        "tool": "tempest_get_forecast",
        "arguments": {"station_id": 1, "hours": 48, "days": 0},
    }


async def test_bad_station_id_repairs_via_station_lookup():
    for args in ({"station_id": -5}, {}):
        payload, _ = await _call("tempest_get_observation", args)
        assert payload["repair"] == {
            "next_step": "list_stations",
            "tool": "tempest_get_stations",
            "arguments": {},
        }


async def test_unparseable_optional_argument_gets_allowed_values_not_repair():
    # Dropping the value would silently apply the default; the agent must
    # choose a valid value itself.
    payload, _ = await _call("tempest_get_forecast", {"station_id": 1, "hours": "abc"})
    assert "repair" not in payload
    assert payload["details"]["allowed"] == {
        "hours": {"type": "integer", "minimum": 0, "maximum": 48}
    }


async def test_unusable_refresh_is_not_silently_dropped():
    # refresh="latest" dropped would replay as refresh=false and serve cache.
    payload, _ = await _call("tempest_get_observation", {"station_id": 1, "refresh": "latest"})
    assert "repair" not in payload
    assert payload["details"]["allowed"] == {"refresh": {"type": "boolean"}}


async def test_repair_never_carries_unknown_or_string_arguments():
    # Review Focus #1.
    secret = "sk-super-secret-value"
    payload, text = await _call("tempest_get_observation", {"station_id": 1, "api_token": secret})
    assert "field" not in payload
    assert payload["details"]["unknown_argument"] == "api_token"
    assert payload["repair"] == {
        "next_step": "retry_without_unknown_arguments",
        "tool": "tempest_get_observation",
        "arguments": {"station_id": 1},
    }
    assert secret not in text


async def test_numeric_unknown_argument_value_not_reflected():
    # Review Focus #4: FastMCP 4 reports unexpected_keyword_argument.
    payload, _ = await _call("tempest_get_capabilities", {"bogus": 1})
    assert "value" not in payload
    assert payload["repair"] == {
        "next_step": "retry_without_unknown_arguments",
        "tool": "tempest_get_capabilities",
        "arguments": {},
    }


async def test_non_integer_station_id_is_rejected_strictly():
    # station_id is strict: true would otherwise coerce to station 1 and "1"
    # would pass despite the published integer schema.
    for bad in (True, "1", 1.0):
        payload, _ = await _call("tempest_get_forecast", {"station_id": bad})
        assert payload["code"] == "invalid_argument"
        assert payload["field"] == "station_id"
        assert payload["repair"]["tool"] == "tempest_get_stations"


async def test_repair_keeps_lax_coerced_boolean_argument():
    payload, _ = await _call(
        "tempest_get_forecast", {"station_id": 1, "hours": 100, "detailed": "true"}
    )
    assert payload["repair"]["arguments"] == {"station_id": 1, "hours": 48, "detailed": True}


async def test_repair_with_bound_correction_never_carries_secret_unknown_argument():
    # Review Focus #1, riskiest variant: a bound correction plus a secret in
    # an unknown argument, in either argument order.
    secret = "sk-super-secret-value"
    for args in (
        {"station_id": 1, "hours": 100, "api_token": secret},
        {"api_token": secret, "station_id": 1, "hours": 100},
    ):
        payload, text = await _call("tempest_get_forecast", args)
        assert secret not in text
        assert payload["repair"]["arguments"] == {"station_id": 1, "hours": 48}
        assert payload["details"]["unknown_argument"] == "api_token"


async def test_every_unknown_argument_is_reported():
    # F-2: the unknown arguments are not the first error.
    payload, _ = await _call(
        "tempest_get_forecast", {"station_id": 1, "days": 100, "bogus": 2, "other": 3}
    )
    assert payload["details"]["unknown_argument"] == "bogus"
    assert payload["details"]["unknown_arguments"] == ["bogus", "other"]
    assert payload["repair"]["arguments"] == {"station_id": 1, "days": 10}
    assert payload.get("value") not in (2, 3)


async def test_single_unknown_argument_has_no_unknown_arguments_list():
    payload, _ = await _call("tempest_get_observation", {"station_id": 1, "bogus": 2})
    assert payload["details"]["unknown_argument"] == "bogus"
    assert "unknown_arguments" not in payload["details"]


def test_no_repair_when_required_parameter_would_be_missing():
    # F-1 safety net: a repair certain to fail is worse than none.
    from mcp_server_tempest.middleware import _repair_for

    schema = {
        "type": "object",
        "properties": {
            "station_id": {"type": "integer", "exclusiveMinimum": 0},
            "hours": {
                "anyOf": [{"type": "integer", "minimum": 1, "maximum": 48}, {"type": "null"}]
            },
        },
        "required": ["station_id"],
    }
    errors = [{"type": "less_than_equal", "loc": ("hours",), "ctx": {"le": 48}, "input": 100}]
    # station_id carries a value the published type cannot coerce, so it
    # cannot be preserved.
    assert (
        _repair_for(errors, "tempest_get_forecast", {"station_id": "x", "hours": 100}, schema)
        is None
    )
    assert _repair_for(errors, "tempest_get_forecast", {"hours": 100}, schema) is None
    # Integers are validated strictly, so a numeric string is not preservable.
    assert (
        _repair_for(errors, "tempest_get_forecast", {"station_id": "7", "hours": 100}, schema)
        is None
    )
    # Control: the same call with a preservable station_id does get a repair.
    assert _repair_for(errors, "tempest_get_forecast", {"station_id": 7, "hours": 100}, schema) == {
        "next_step": "retry_with_corrected_arguments",
        "tool": "tempest_get_forecast",
        "arguments": {"station_id": 7, "hours": 48},
    }


async def test_combined_unknown_and_invalid_drop_uses_invalid_label():
    # F-3
    payload, _ = await _call(
        "tempest_get_forecast", {"station_id": 1, "detailed": "maybe", "zzz": 2}
    )
    assert "repair" not in payload
    assert payload["details"]["allowed"] == {"detailed": {"type": "boolean"}}
    assert payload["details"]["unknown_argument"] == "zzz"


async def test_secret_shaped_unknown_argument_name_is_redacted():
    # Copilot review (PR #125): an unknown argument's *name* is caller-controlled
    # too. A secret pasted as a key must not be echoed into the error.
    for secret in (
        "sk-proj-AbC123xyz",
        "a3f9c1d2e4b5a6978877665544332211",
        "sk_live_4ec39hqlyjwdarjtt1zd",
    ):
        payload, text = await _call("tempest_get_observation", {"station_id": 1, secret: 1})
        assert payload["details"]["unknown_argument"] == "[redacted]"
        assert secret not in text
        assert payload["repair"]["arguments"] == {"station_id": 1}


async def test_parameter_shaped_unknown_argument_name_is_still_reported():
    # A plausible typo keeps its diagnostic value.
    payload, _ = await _call("tempest_get_observation", {"station": 1})
    assert payload["details"]["unknown_argument"] == "station"


async def test_unknown_tool_gets_structured_envelope():
    # A stale or mistyped tool name must not fall back to FastMCP's plain text.
    payload, text = await _call("tempest_get_weather_sk-secret", {})
    assert payload["code"] == "unknown_tool"
    assert payload["repair"] == {
        "next_step": "list_tools",
        "tool": "tempest_get_capabilities",
        "arguments": {},
    }
    assert "sk-secret" not in text


# -- review-neon F1: forecast counts are strict integers ----------------------


@pytest.mark.parametrize("axis", ["hours", "days"])
@pytest.mark.parametrize("bad", [True, False, "3", 3.0, 2.5])
async def test_forecast_counts_reject_non_integers(axis, bad):
    # true would otherwise coerce to 1 and false to 0 (silently dropping the
    # series); "3" and 3.0 would pass despite the published integer schema.
    payload, _ = await _call("tempest_get_forecast", {"station_id": 1, axis: bad})
    assert payload["code"] == "invalid_argument"
    assert payload["field"] == axis
    # No faithful corrective value exists, so no repair that would silently
    # apply the default depth; the agent picks from the published bounds.
    assert "repair" not in payload
    assert payload["details"]["allowed"][axis]["type"] == "integer"
    assert payload["details"]["allowed"][axis]["minimum"] == 0


async def test_out_of_range_forecast_count_is_still_clamped():
    payload, _ = await _call("tempest_get_forecast", {"station_id": 1, "days": 99})
    assert payload["repair"]["arguments"] == {"station_id": 1, "days": 10}
    assert payload["details"]["repair_changes"] == [
        {"argument": "days", "repair_value": 10, "requested": 99}
    ]


def test_typed_value_is_strict_for_integers_and_lax_for_booleans():
    from mcp_server_tempest.middleware import _typed_value

    integer = {"anyOf": [{"type": "integer"}, {"type": "null"}]}
    assert _typed_value(integer, 5) == 5
    for not_an_int in (True, "5", 5.0):
        assert _typed_value(integer, not_an_int) is None
    assert _typed_value({"type": "boolean"}, "true") is True

    # The compact nullable form (a `type` list) has no single scalar type to
    # normalise to; it yields no value instead of raising on the unhashable list.
    assert _typed_value({"type": ["integer", "null"]}, 5) is None


async def test_mixed_clampable_and_unrepairable_errors_give_bounds_for_both():
    # hours is out of range (clampable alone) and days is the wrong type
    # (never repairable), so there is no repair. With no repair there must be
    # no repair_changes describing one, and the agent needs the published
    # bounds for BOTH arguments, including the one `field` names.
    payload, _ = await _call("tempest_get_forecast", {"station_id": 1, "hours": 100, "days": "3"})
    assert "repair" not in payload
    assert payload["details"]["error_count"] == 2
    assert "repair_changes" not in payload["details"]
    assert payload["details"]["allowed"] == {
        "hours": {"type": "integer", "minimum": 0, "maximum": 48},
        "days": {"type": "integer", "minimum": 0, "maximum": 10},
    }


# -- review-neon F6: retry_after_ms is always present -------------------------


async def test_permanent_error_carries_null_retry_after_ms():
    for tool, args in (("tempest_get_observation", {"station_id": -5}), ("tempest_nope", {})):
        payload, text = await _call(tool, args)
        assert payload["temporary"] is False
        assert "retry_after_ms" in payload and payload["retry_after_ms"] is None
        assert '"retry_after_ms":null' in text
