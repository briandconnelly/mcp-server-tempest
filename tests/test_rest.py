"""Tests for REST API wrapper functions."""

from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

import mcp_server_tempest.rest as rest
from mcp_server_tempest.errors import ErrorCode, WeatherFlowError, list_stations_repair
from mcp_server_tempest.rest import (
    _STATION_SCOPED,
    _retry_after_ms,
    _translate_response_error,
    api_get_forecast,
    api_get_observation,
    api_get_station_id,
    api_get_stations,
)

from .upstream import FakeUpstream, raw_forecast

STATIONS_BODY = {
    "stations": [],
    "status": {"status_code": 0, "status_message": "SUCCESS"},
}


@pytest.fixture()
async def upstream(monkeypatch):
    server = FakeUpstream()
    await server.start()
    monkeypatch.setattr(rest, "_BASE_URL", server.base_url)
    yield server
    await server.stop()


class TestRealHttpRequests:
    """Exercise the actual transport + decoders against a loopback server."""

    async def test_stations_path_and_token_query(self, upstream):
        upstream.set_json("stations", STATIONS_BODY)
        result = await api_get_stations("fake-token")
        assert result["stations"] == []
        assert upstream.requests == [("stations", {"token": "fake-token"})]

    async def test_station_empty_list_is_station_not_found(self, upstream):
        upstream.set_json("stations/99999", STATIONS_BODY)
        with pytest.raises(WeatherFlowError) as excinfo:
            await api_get_station_id(99999, "fake-token")
        wfe = excinfo.value
        assert wfe.code is ErrorCode.STATION_NOT_FOUND
        assert wfe.value == 99999
        assert "upstream_status" not in wfe.details
        assert wfe.details.get("operation") == "station"

    async def test_forecast_decodes_real_payload(self, upstream):
        upstream.set_json("better_forecast", raw_forecast())
        result = await api_get_forecast(123, "fake-token")
        assert upstream.requests == [
            ("better_forecast", {"token": "fake-token", "station_id": "123"})
        ]
        assert result["location_name"] == "Seattle"
        assert len(result["forecast"]["daily"]) == 10
        assert result["current_conditions"]["air_temperature"] == 72.0

    async def test_forecast_returns_raw_payload_unchanged(self, upstream):
        # No decode step sits between upstream and our models: a fractional
        # accumulation keeps its fraction and an absent counter stays absent
        # (the weatherflow4py decoder returned 1 and 0 here).
        payload = raw_forecast()
        payload["current_conditions"]["precip_accum_local_day"] = 1.9
        payload["current_conditions"].pop("lightning_strike_count_last_1hr", None)
        upstream.set_json("better_forecast", payload)
        result = await api_get_forecast(123, "fake-token")
        assert result == payload
        assert result["current_conditions"]["precip_accum_local_day"] == 1.9
        assert "lightning_strike_count_last_1hr" not in result["current_conditions"]

    @pytest.mark.parametrize("body", ["{not json", "[1, 2]", "null", "1" + "0" * 5000])
    async def test_forecast_malformed_is_invalid_response(self, upstream, body):
        upstream.set_text("better_forecast", body)
        with pytest.raises(WeatherFlowError) as excinfo:
            await api_get_forecast(123, "fake-token")
        assert excinfo.value.code is ErrorCode.UPSTREAM_INVALID_RESPONSE

    @pytest.mark.parametrize("first", [None, 5, "x", [1]])
    async def test_station_details_non_object_row_is_invalid(self, upstream, first):
        upstream.set_json("stations/7", {**STATIONS_BODY, "stations": [first]})
        with pytest.raises(WeatherFlowError) as excinfo:
            await api_get_station_id(7, "t")
        assert excinfo.value.code is ErrorCode.UPSTREAM_INVALID_RESPONSE

    @pytest.mark.parametrize("stations", [None, {}, "x"])
    async def test_non_array_stations_is_invalid_not_missing(self, upstream, stations):
        body = {**STATIONS_BODY, "stations": stations}
        upstream.set_json("stations", body)
        upstream.set_json("stations/7", body)
        for call in (lambda: api_get_stations("t"), lambda: api_get_station_id(7, "t")):
            with pytest.raises(WeatherFlowError) as excinfo:
                await call()
            assert excinfo.value.code is ErrorCode.UPSTREAM_INVALID_RESPONSE

    async def test_bad_status_code_is_invalid_response(self, upstream):
        upstream.set_json(
            "stations", {"stations": [], "status": {"status_code": "x", "status_message": ""}}
        )
        with pytest.raises(WeatherFlowError) as excinfo:
            await api_get_stations("t")
        assert excinfo.value.code is ErrorCode.UPSTREAM_INVALID_RESPONSE

    async def test_observation_returns_raw_payload_without_decoder_defaults(self, upstream):
        # #147: the weatherflow4py decoder would fill these with 0.
        body = {"station_id": 12345, "obs": [{"timestamp": 1}]}
        upstream.set_json("observations/station/12345", body)
        result = await api_get_observation(12345, "fake-token")
        assert result == body
        assert upstream.requests[0][0] == "observations/station/12345"

    @pytest.mark.parametrize("body", ["{not json", "[1, 2]", "null"])
    async def test_observation_malformed_is_invalid_response(self, upstream, body):
        upstream.set_text("observations/station/12345", body)
        with pytest.raises(WeatherFlowError) as excinfo:
            await api_get_observation(12345, "fake-token")
        assert excinfo.value.code is ErrorCode.UPSTREAM_INVALID_RESPONSE

    @pytest.mark.parametrize("body", ["{not json", "{}", "[]", '{"stations": 5}'])
    async def test_stations_malformed_is_invalid_response(self, upstream, body, capsys):
        upstream.set_text("stations", body)
        with pytest.raises(WeatherFlowError) as excinfo:
            await api_get_stations("fake-token")
        assert excinfo.value.code is ErrorCode.UPSTREAM_INVALID_RESPONSE
        # #149: decoder diagnostics must never reach stdout (the MCP stdio
        # transport), and the raw body must not be echoed anywhere we write.
        assert capsys.readouterr().out == ""

    async def test_429_carries_retry_after(self, upstream):
        upstream.set_text("observations/station/12345", "{}", status=429)
        with pytest.raises(WeatherFlowError) as excinfo:
            await api_get_observation(12345, "fake-token")
        assert excinfo.value.code is ErrorCode.RATE_LIMITED

    async def test_404_station_scoped_includes_station_id(self, upstream):
        with pytest.raises(WeatherFlowError) as excinfo:
            await api_get_station_id(424242, "fake-token")
        assert excinfo.value.code is ErrorCode.STATION_NOT_FOUND
        assert excinfo.value.value == 424242


class TestRetryAfterMs:
    def test_seconds_form(self):
        assert _retry_after_ms({"Retry-After": "5"}) == 5000

    def test_float_seconds_form(self):
        assert _retry_after_ms({"Retry-After": "1.5"}) == 1500

    def test_missing_header_returns_none(self):
        assert _retry_after_ms({}) is None

    def test_none_headers_returns_none(self):
        assert _retry_after_ms(None) is None

    def test_http_date_form_returns_none(self):
        # We intentionally don't parse RFC 7231 §7.1.3 HTTP-date form;
        # documented behavior is "drop and degrade gracefully"
        assert _retry_after_ms({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}) is None

    def test_empty_value_returns_none(self):
        assert _retry_after_ms({"Retry-After": ""}) is None

    def test_negative_value_returns_none(self):
        # RFC 9110 §10.2.3: delay-seconds is 1*DIGIT (non-negative).
        # Out-of-spec input — drop and degrade gracefully.
        assert _retry_after_ms({"Retry-After": "-5"}) is None

    def test_inf_value_returns_none(self):
        # `int(float("inf") * 1000)` would raise OverflowError; we filter first.
        assert _retry_after_ms({"Retry-After": "inf"}) is None

    def test_nan_value_returns_none(self):
        assert _retry_after_ms({"Retry-After": "nan"}) is None


def _make_response_error(status: int, headers: dict[str, str] | None = None):
    """Build an aiohttp.ClientResponseError with .status and .headers populated."""
    request_info = MagicMock(spec=aiohttp.RequestInfo)
    return aiohttp.ClientResponseError(
        request_info=request_info,
        history=(),
        status=status,
        message=f"HTTP {status}",
        headers=headers or {},
    )


class TestTranslateResponseError:
    def test_401_always_auth_invalid(self):
        e = _make_response_error(401)
        for op in ("stations", "station", "forecast", "observation"):
            wfe = _translate_response_error(e, operation=op)
            assert wfe.code is ErrorCode.AUTH_INVALID
            assert "tempestwx.com/settings/tokens" in wfe.hint
            assert wfe.details["upstream_status"] == 401
            assert wfe.details["operation"] == op
            assert wfe.repair is None

    def test_403_station_scoped_recommends_get_stations(self):
        e = _make_response_error(403)
        for op in _STATION_SCOPED:
            wfe = _translate_response_error(e, operation=op)
            assert wfe.code is ErrorCode.AUTH_FORBIDDEN
            assert wfe.repair == list_stations_repair(refresh=True)
            assert "station" in wfe.message.lower()

    def test_403_stations_op_no_next(self):
        e = _make_response_error(403)
        wfe = _translate_response_error(e, operation="stations")
        assert wfe.code is ErrorCode.AUTH_FORBIDDEN
        assert wfe.repair is None
        assert "scope" in wfe.hint.lower()

    def test_404_station_scoped_is_station_not_found(self):
        e = _make_response_error(404)
        for op in _STATION_SCOPED:
            wfe = _translate_response_error(e, operation=op, station_id=12345)
            assert wfe.code is ErrorCode.STATION_NOT_FOUND
            assert wfe.field_name == "station_id"
            assert wfe.value == 12345
            assert wfe.repair == list_stations_repair(refresh=True)

    def test_404_stations_op_is_invalid_response(self):
        # 404 on the /stations endpoint isn't "no such station" — it's an
        # unexpected upstream answer.
        e = _make_response_error(404)
        wfe = _translate_response_error(e, operation="stations")
        assert wfe.code is ErrorCode.UPSTREAM_INVALID_RESPONSE
        assert wfe.field_name is None

    def test_404_station_scoped_without_station_id_omits_value(self):
        # If a station-scoped op forgot to thread station_id, value stays absent
        e = _make_response_error(404)
        wfe = _translate_response_error(e, operation="observation")
        assert wfe.code is ErrorCode.STATION_NOT_FOUND
        assert wfe.value is None

    def test_429_rate_limited_with_retry_after(self):
        e = _make_response_error(429, headers={"Retry-After": "30"})
        wfe = _translate_response_error(e, operation="observation")
        assert wfe.code is ErrorCode.RATE_LIMITED
        assert wfe.retry_after_ms == 30_000
        assert wfe.temporary is True

    def test_429_without_retry_after_header(self):
        e = _make_response_error(429)
        wfe = _translate_response_error(e, operation="observation")
        assert wfe.code is ErrorCode.RATE_LIMITED
        assert wfe.retry_after_ms is None

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    def test_5xx_upstream_unavailable(self, status):
        e = _make_response_error(status)
        wfe = _translate_response_error(e, operation="forecast")
        assert wfe.code is ErrorCode.UPSTREAM_UNAVAILABLE
        assert wfe.temporary is True
        assert wfe.details["upstream_status"] == status

    def test_unexpected_4xx_is_invalid_response(self):
        e = _make_response_error(418)  # I'm a teapot
        wfe = _translate_response_error(e, operation="observation")
        assert wfe.code is ErrorCode.UPSTREAM_INVALID_RESPONSE
        assert wfe.details["upstream_status"] == 418


class TestStationScopedSet:
    def test_contains_expected_operations(self):
        assert _STATION_SCOPED == frozenset({"station", "forecast", "observation"})


def _patch_get_text(effect):
    """Patch the transport boundary; `effect` is an exception or body text."""
    if isinstance(effect, BaseException):
        return patch("mcp_server_tempest.rest._get_text", AsyncMock(side_effect=effect))
    return patch("mcp_server_tempest.rest._get_text", AsyncMock(return_value=effect))


class TestErrorMapping:
    async def test_401_maps_to_auth_invalid(self):
        with _patch_get_text(_make_response_error(401)):
            with pytest.raises(WeatherFlowError) as excinfo:
                await api_get_stations("fake-token")
        assert excinfo.value.code is ErrorCode.AUTH_INVALID
        # The upstream cause is preserved via `from e` for server-log debugging.
        assert isinstance(excinfo.value.__cause__, aiohttp.ClientResponseError)
        assert excinfo.value.__cause__.status == 401

    async def test_clienterror_maps_to_upstream_unavailable(self):
        with _patch_get_text(aiohttp.ClientConnectionError("dns down")):
            with pytest.raises(WeatherFlowError) as excinfo:
                await api_get_stations("fake-token")
        assert excinfo.value.code is ErrorCode.UPSTREAM_UNAVAILABLE

    async def test_timeout_maps_to_upstream_unavailable(self):
        # The total-timeout path raises asyncio.TimeoutError (== builtins
        # TimeoutError on 3.11+), which is NOT an aiohttp.ClientError.
        with _patch_get_text(TimeoutError("too slow")):
            with pytest.raises(WeatherFlowError) as excinfo:
                await api_get_stations("fake-token")
        assert excinfo.value.code is ErrorCode.UPSTREAM_UNAVAILABLE
        assert excinfo.value.temporary is True

    async def test_json_decode_error_is_invalid_response(self):
        with _patch_get_text("{not json"):
            with pytest.raises(WeatherFlowError) as excinfo:
                await api_get_stations("fake-token")
        assert excinfo.value.code is ErrorCode.UPSTREAM_INVALID_RESPONSE
        assert excinfo.value.details["exception_type"] == "JSONDecodeError"

    async def test_transport_defect_propagates_to_dispatch(self):
        # Not a parse failure — a defect outside the decode step must NOT be
        # re-labelled upstream_invalid_response; _dispatch's internal_error
        # boundary handles it.
        with _patch_get_text(KeyError("internal lookup failed")):
            with pytest.raises(KeyError):
                await api_get_stations("fake-token")

    async def test_403_station_scoped_recommends_get_stations(self):
        with _patch_get_text(_make_response_error(403)):
            with pytest.raises(WeatherFlowError) as excinfo:
                await api_get_forecast(12345, "fake-token")
        assert excinfo.value.code is ErrorCode.AUTH_FORBIDDEN
        assert excinfo.value.repair == list_stations_repair(refresh=True)

    async def test_429_retry_after_header(self):
        with _patch_get_text(_make_response_error(429, headers={"Retry-After": "10"})):
            with pytest.raises(WeatherFlowError) as excinfo:
                await api_get_observation(12345, "fake-token")
        assert excinfo.value.code is ErrorCode.RATE_LIMITED
        assert excinfo.value.retry_after_ms == 10_000


class TestSessionLifecycle:
    """We own the aiohttp session: timeout-bound and always closed."""

    async def test_session_is_closed(self, upstream):
        upstream.set_json("stations", STATIONS_BODY)
        sessions = []
        real = aiohttp.ClientSession

        def track(*args, **kwargs):
            s = real(*args, **kwargs)
            sessions.append(s)
            return s

        with patch("mcp_server_tempest.rest.aiohttp.ClientSession", side_effect=track):
            await api_get_stations("fake-token")
        assert len(sessions) == 1
        assert sessions[0].closed
        assert sessions[0].timeout.total == rest._REQUEST_TIMEOUT_SECONDS
        # Nothing a response sets may persist: the token travels per request.
        assert isinstance(sessions[0].cookie_jar, aiohttp.DummyCookieJar)

    async def test_supplied_session_is_reused_and_left_open(self, upstream):
        upstream.set_json("stations", STATIONS_BODY)
        async with rest.new_session() as shared:
            with patch("mcp_server_tempest.rest.new_session") as opened:
                await api_get_stations("fake-token", session=shared)
                await api_get_stations("fake-token", session=shared)
            opened.assert_not_called()
            assert not shared.closed
        assert len(upstream.requests) == 2

    async def test_closed_session_falls_back_to_a_fresh_one(self, upstream):
        upstream.set_json("stations", STATIONS_BODY)
        shared = rest.new_session()
        await shared.close()
        await api_get_stations("fake-token", session=shared)
        assert len(upstream.requests) == 1
