"""Tests for the structured-error model."""

import json

import pytest
from fastmcp.tools.base import ToolResult

from mcp_server_tempest.errors import _TEMPORARY, ErrorCode, WeatherFlowError


class TestErrorCode:
    def test_all_expected_codes_present(self):
        assert {c.value for c in ErrorCode} == {
            "auth_missing",
            "auth_invalid",
            "auth_forbidden",
            "invalid_argument",
            "unknown_tool",
            "resource_not_found",
            "station_not_found",
            "rate_limited",
            "upstream_unavailable",
            "upstream_invalid_response",
            "internal_error",
        }

    def test_codes_are_strings(self):
        # StrEnum: code.value is the string we serialize
        assert ErrorCode.AUTH_MISSING.value == "auth_missing"
        assert isinstance(ErrorCode.AUTH_MISSING.value, str)


class TestWeatherFlowErrorPayload:
    def test_minimal_payload(self):
        wfe = WeatherFlowError(
            code=ErrorCode.AUTH_INVALID,
            message="bad token",
        )
        payload = wfe.to_payload(request_id="abc123")
        assert payload == {
            "code": "auth_invalid",
            "message": "bad token",
            "temporary": False,
            "retry_after_ms": None,
            "request_id": "abc123",
        }

    def test_temporary_true_for_rate_limited(self):
        wfe = WeatherFlowError(code=ErrorCode.RATE_LIMITED, message="slow down")
        assert wfe.temporary is True
        assert wfe.to_payload("rid")["temporary"] is True

    def test_temporary_true_for_upstream_unavailable(self):
        wfe = WeatherFlowError(code=ErrorCode.UPSTREAM_UNAVAILABLE, message="down")
        assert wfe.temporary is True

    def test_temporary_false_for_others(self):
        for code in ErrorCode:
            if code in _TEMPORARY:
                continue
            assert WeatherFlowError(code=code, message="x").temporary is False

    def test_optional_fields_included_when_set(self):
        wfe = WeatherFlowError(
            code=ErrorCode.STATION_NOT_FOUND,
            message="no such station",
            hint="call get_stations",
            field_name="station_id",
            value=99999,
            repair={"next_step": "list_stations", "tool": "get_stations", "arguments": {}},
            details={"upstream_status": 404, "operation": "observation"},
        )
        payload = wfe.to_payload("rid")
        assert payload["hint"] == "call get_stations"
        assert payload["field"] == "station_id"  # JSON key is "field", attr is field_name
        assert payload["value"] == 99999
        assert payload["repair"] == {
            "next_step": "list_stations",
            "tool": "get_stations",
            "arguments": {},
        }
        assert payload["details"] == {"upstream_status": 404, "operation": "observation"}

    def test_optional_fields_omitted_when_none(self):
        wfe = WeatherFlowError(code=ErrorCode.AUTH_INVALID, message="bad")
        payload = wfe.to_payload("rid")
        for k in ("hint", "field", "value", "repair", "details"):
            assert k not in payload, f"expected {k!r} omitted"

    def test_retry_after_ms_round_trips(self):
        wfe = WeatherFlowError(
            code=ErrorCode.RATE_LIMITED,
            message="slow",
            retry_after_ms=5000,
        )
        assert wfe.to_payload("rid")["retry_after_ms"] == 5000

    def test_rate_limited_without_delay_carries_null_retry_after_ms(self):
        wfe = WeatherFlowError(code=ErrorCode.RATE_LIMITED, message="slow down")
        payload = wfe.to_payload("rid")
        assert "retry_after_ms" in payload
        assert payload["retry_after_ms"] is None

    def test_upstream_unavailable_carries_null_retry_after_ms(self):
        wfe = WeatherFlowError(code=ErrorCode.UPSTREAM_UNAVAILABLE, message="down")
        payload = wfe.to_payload("rid")
        assert "retry_after_ms" in payload
        assert payload["retry_after_ms"] is None

    def test_every_code_emits_retry_after_ms(self):
        # The key is always present, so an agent never special-cases a
        # missing field: null unless the error is temporary with a known delay.
        for code in ErrorCode:
            payload = WeatherFlowError(code=code, message="x").to_payload("rid")
            assert "retry_after_ms" in payload, code
            assert payload["retry_after_ms"] is None, code

    def test_non_temporary_error_never_carries_a_delay(self):
        # A delay on an error that will not succeed on retry would contradict
        # `temporary: false`, so one set by mistake is not emitted.
        wfe = WeatherFlowError(
            code=ErrorCode.STATION_NOT_FOUND,
            message="no such station",
            retry_after_ms=1000,
        )
        assert wfe.to_payload("rid")["retry_after_ms"] is None

    def test_rpc_data_renames_only_code_and_message(self):
        wfe = WeatherFlowError(
            code=ErrorCode.RESOURCE_NOT_FOUND,
            message="nope",
            hint="h",
            field_name="uri",
            repair={"next_step": "read_capabilities", "tool": "t", "arguments": {}},
        )
        payload = wfe.to_payload("rid")
        data = wfe.to_rpc_data("rid")
        assert "code" not in data and "message" not in data
        assert data["machine_code"] == payload.pop("code")
        assert data["human_message"] == payload.pop("message")
        assert {k: v for k, v in data.items() if k not in ("machine_code", "human_message")} == (
            payload
        )

    def test_value_zero_is_included(self):
        # 0 is a meaningful station_id-shaped value; must not be dropped
        wfe = WeatherFlowError(
            code=ErrorCode.STATION_NOT_FOUND,
            message="zero",
            field_name="station_id",
            value=0,
        )
        assert wfe.to_payload("rid")["value"] == 0

    def test_is_an_exception(self):
        # Must be raisable and catchable as an Exception
        with pytest.raises(WeatherFlowError):
            raise WeatherFlowError(code=ErrorCode.INTERNAL_ERROR, message="x")

    def test_str_returns_message(self):
        # __post_init__ must populate Exception.args so str(e) is informative.
        wfe = WeatherFlowError(code=ErrorCode.AUTH_INVALID, message="bad token")
        assert str(wfe) == "bad token"
        assert wfe.args == ("bad token",)


class TestSensitiveFieldRedaction:
    def test_sensitive_field_value_redacted(self):
        wfe = WeatherFlowError(
            code=ErrorCode.INVALID_ARGUMENT,
            message="bad",
            field_name="api_token",
            value="sk-secret",
        )
        payload = wfe.to_payload("rid")
        assert payload["value"] == "[redacted]"
        assert "sk-secret" not in json.dumps(payload)

    def test_nonsensitive_lookalike_not_redacted(self):
        # "monkey" contains the substring "key" but must not be redacted.
        wfe = WeatherFlowError(
            code=ErrorCode.STATION_NOT_FOUND,
            message="x",
            field_name="monkey",
            value=7,
        )
        assert wfe.to_payload("rid")["value"] == 7

    def test_is_sensitive_field_matcher(self):
        from mcp_server_tempest.errors import _is_sensitive_field

        for name in (
            "token",
            "api_token",
            "apiKey",
            "API_KEY",
            "X-Auth-Key",
            "password",
            "secret",
            "auth",
            "authorization",
            "bearer",
            "credentials",
        ):
            assert _is_sensitive_field(name), name
        for name in ("station_id", "monkey", "author", "keystone", "hours", None, ""):
            assert not _is_sensitive_field(name), name


def test_invalid_argument_code_is_nontemporary_and_carries_field():
    from mcp_server_tempest.errors import ErrorCode, WeatherFlowError

    payload = WeatherFlowError(
        code=ErrorCode.INVALID_ARGUMENT,
        message="bad arg",
        field_name="station_id",
        value=-5,
    ).to_payload("rid123")
    assert payload["code"] == "invalid_argument"
    assert payload["temporary"] is False
    assert payload["field"] == "station_id"
    assert payload["value"] == -5


def test_new_request_id_is_16_hex_chars():
    from mcp_server_tempest.errors import _new_request_id

    rid = _new_request_id()
    assert len(rid) == 16
    int(rid, 16)  # parses as hex


class TestWeatherFlowErrorToolResult:
    def test_to_tool_result_is_tool_result(self):
        wfe = WeatherFlowError(code=ErrorCode.AUTH_INVALID, message="bad")
        tr = wfe.to_tool_result("rid")
        assert isinstance(tr, ToolResult)
        assert tr.is_error is True

    def test_to_tool_result_text_is_compact_json(self):
        # Use a space-free message so any space in the body must come from
        # the serializer — guards against someone flipping separators back
        # to defaults.
        wfe = WeatherFlowError(code=ErrorCode.AUTH_INVALID, message="bad")
        body = wfe.to_tool_result("rid").content[0].text
        # Byte-equality against a known-compact reference is the strict check.
        expected = json.dumps(wfe.to_payload("rid"), separators=(",", ":"))
        assert body == expected
        # And the body must be parseable back to the same payload.
        assert json.loads(body) == wfe.to_payload("rid")

    def test_to_tool_result_structured_content_matches_text(self):
        wfe = WeatherFlowError(code=ErrorCode.AUTH_INVALID, message="bad")
        tr = wfe.to_tool_result("rid")
        assert tr.structured_content == json.loads(tr.content[0].text)

    def test_to_tool_result_round_trips_all_fields(self):
        wfe = WeatherFlowError(
            code=ErrorCode.STATION_NOT_FOUND,
            message="no such station",
            hint="call get_stations",
            field_name="station_id",
            value=99999,
            repair={"next_step": "list_stations", "tool": "get_stations", "arguments": {}},
            retry_after_ms=None,
            details={"upstream_status": 404, "operation": "observation"},
        )
        tr = wfe.to_tool_result("rid")
        assert tr.is_error is True
        for parsed in (tr.structured_content, json.loads(tr.content[0].text)):
            assert parsed["code"] == "station_not_found"
            assert parsed["field"] == "station_id"
            assert parsed["value"] == 99999
            assert parsed["repair"] == {
                "next_step": "list_stations",
                "tool": "get_stations",
                "arguments": {},
            }
            assert parsed["details"]["operation"] == "observation"
