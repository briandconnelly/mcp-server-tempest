"""End-to-end reliability tests: raw HTTP fixtures through the MCP handlers.

Covers partial observations (#147, #148), fetch results surviving cache
expiry/eviction (#150), and startup with an unusable disk cache (#151).
"""

import asyncio
import copy
import json
import logging
import os
import pathlib
from unittest.mock import AsyncMock, patch

import fastmcp
import pytest
from cachetools import TTLCache
from jsonschema import Draft202012Validator

import mcp_server_tempest.rest as rest
import mcp_server_tempest.server as server_module
from mcp_server_tempest.server import mcp

from .test_server import SAMPLE_OBSERVATION_DATA, SAMPLE_STATION_DATA
from .upstream import FakeUpstream, raw_forecast

OBS_PATH = "observations/station/12345"


def _raw_observation(**overrides) -> dict:
    """A raw upstream observation body; pass `field=...` to set, or
    `field=DROP` to remove a key entirely (an unreported reading)."""
    payload = copy.deepcopy(SAMPLE_OBSERVATION_DATA)
    obs = payload["obs"][0]
    for key, value in overrides.items():
        if value is DROP:
            obs.pop(key, None)
        else:
            obs[key] = value
    return payload


DROP = object()


def _raw_stations() -> dict:
    """SAMPLE_STATION_DATA plus keys a real upstream body carries."""
    payload = copy.deepcopy(SAMPLE_STATION_DATA)
    station = payload["stations"][0]
    station["station_meta"]["wifi_network_name"] = "home"
    for device in station["devices"]:
        device["device_meta"]["wifi_network_name"] = "home"
    return payload


def _raw_station(station_id: int) -> dict:
    payload = _raw_stations()
    payload["stations"][0]["station_id"] = station_id
    return payload


@pytest.fixture()
def fresh_caches(monkeypatch):
    monkeypatch.setattr(server_module, "cache", TTLCache(maxsize=100, ttl=300))
    monkeypatch.setattr(server_module, "_fetch_times", TTLCache(maxsize=100, ttl=300))
    monkeypatch.setattr(server_module, "disk_cache", None)
    monkeypatch.setattr(server_module, "_disk_cache_unavailable", False)


@pytest.fixture()
async def upstream(monkeypatch, fresh_caches):
    monkeypatch.setenv("WEATHERFLOW_API_TOKEN", "test-token")
    server = FakeUpstream()
    await server.start()
    monkeypatch.setattr(rest, "_BASE_URL", server.base_url)
    yield server
    await server.stop()


@pytest.fixture()
def no_disk_cache():
    with patch.object(server_module, "_get_disk_cache", return_value=None):
        yield


async def _call(tool: str, args: dict) -> dict:
    """Call a tool over MCP, assert success, and validate the structured result
    against the tool's published outputSchema."""
    async with fastmcp.Client(mcp) as c:
        schema = next(t for t in await c.list_tools() if t.name == tool).output_schema
        result = await c.call_tool(tool, args, raise_on_error=False)
    assert result.is_error is False, result.content[0].text
    Draft202012Validator(schema).validate(result.structured_content)
    return result.structured_content


# -- #147 / #148: partial observations ----------------------------------------


@pytest.mark.usefixtures("no_disk_cache")
@pytest.mark.parametrize("detailed", [False, True])
class TestPartialObservations:
    @pytest.mark.parametrize("field", ["lightning_strike_count_last_1hr", "precip_accum_last_1hr"])
    @pytest.mark.parametrize("absence", ["missing", "null"])
    async def test_absent_counter_is_omitted_not_zero(self, upstream, detailed, field, absence):
        upstream.set_json(
            OBS_PATH, _raw_observation(**{field: DROP if absence == "missing" else None})
        )
        result = await _call("tempest_get_observation", {"station_id": 12345, "detailed": detailed})
        assert field not in result["obs"][0]
        # Other readings are still reported.
        assert result["obs"][0]["air_temperature"] == 22.2

    @pytest.mark.parametrize("field", ["lightning_strike_count_last_1hr", "precip_accum_last_1hr"])
    async def test_measured_zero_is_preserved(self, upstream, detailed, field):
        upstream.set_json(OBS_PATH, _raw_observation(**{field: 0}))
        result = await _call("tempest_get_observation", {"station_id": 12345, "detailed": detailed})
        assert result["obs"][0][field] == 0

    async def test_missing_brightness_returns_other_readings(self, upstream, detailed):
        upstream.set_json(OBS_PATH, _raw_observation(brightness=DROP))
        result = await _call("tempest_get_observation", {"station_id": 12345, "detailed": detailed})
        obs = result["obs"][0]
        assert "brightness" not in obs
        assert obs["air_temperature"] == 22.2
        assert obs["sea_level_pressure"] == 1019.2
        assert obs["wind_avg"] == 2.2

    async def test_missing_wind_sensor(self, upstream, detailed):
        upstream.set_json(
            OBS_PATH,
            _raw_observation(wind_avg=DROP, wind_direction=DROP, wind_gust=DROP, wind_lull=DROP),
        )
        result = await _call("tempest_get_observation", {"station_id": 12345, "detailed": detailed})
        obs = result["obs"][0]
        for key in ("wind_avg", "wind_direction", "wind_direction_cardinal"):
            assert key not in obs
        assert obs["air_temperature"] == 22.2

    async def test_wind_direction_zero_is_north(self, upstream, detailed):
        upstream.set_json(OBS_PATH, _raw_observation(wind_direction=0))
        result = await _call("tempest_get_observation", {"station_id": 12345, "detailed": detailed})
        assert result["obs"][0]["wind_direction"] == 0
        assert result["obs"][0]["wind_direction_cardinal"] == "N"

    async def test_fractional_integer_readings_are_truncated(self, upstream, detailed):
        upstream.set_json(
            OBS_PATH,
            _raw_observation(relative_humidity=58.5, lightning_strike_last_distance=5.25),
        )
        result = await _call("tempest_get_observation", {"station_id": 12345, "detailed": detailed})
        assert result["obs"][0]["relative_humidity"] == 58
        if detailed:
            assert result["obs"][0]["lightning_strike_last_distance"] == 5

    async def test_fractional_timestamp_is_truncated(self, upstream, detailed):
        upstream.set_json(OBS_PATH, _raw_observation(timestamp=1700000000.75))
        result = await _call("tempest_get_observation", {"station_id": 12345, "detailed": detailed})
        assert result["obs"][0]["timestamp"] == 1700000000

    @pytest.mark.parametrize("field", ["timestamp", "lightning_strike_last_epoch"])
    async def test_out_of_range_epoch_is_upstream_invalid(self, upstream, detailed, field):
        upstream.set_json(OBS_PATH, _raw_observation(**{field: 1e30}))
        async with fastmcp.Client(mcp) as c:
            result = await c.call_tool(
                "tempest_get_observation",
                {"station_id": 12345, "detailed": detailed},
                raise_on_error=False,
            )
        assert result.is_error is True
        assert result.structured_content["code"] == "upstream_invalid_response"

    async def test_timestamp_only_observation(self, upstream, detailed):
        payload = copy.deepcopy(SAMPLE_OBSERVATION_DATA)
        payload["obs"] = [{"timestamp": 1700000000}]
        upstream.set_json(OBS_PATH, payload)
        result = await _call("tempest_get_observation", {"station_id": 12345, "detailed": detailed})
        assert result["obs"][0]["timestamp"] == 1700000000

    async def test_constraint_violation_is_upstream_invalid(self, upstream, detailed):
        upstream.set_json(OBS_PATH, _raw_observation(relative_humidity=250))
        async with fastmcp.Client(mcp) as c:
            result = await c.call_tool(
                "tempest_get_observation",
                {"station_id": 12345, "detailed": detailed},
                raise_on_error=False,
            )
        assert result.is_error is True
        assert result.structured_content["code"] == "upstream_invalid_response"


# -- #150: results survive cache eviction / expiry ------------------------------


def _gated_ctx(release: asyncio.Event, blocked: asyncio.Event) -> AsyncMock:
    """A Context whose completion progress notification blocks until released,
    holding the fetch between its cache write and its return."""
    ctx = AsyncMock()

    async def report_progress(progress, total):
        if progress == total:
            blocked.set()
            await release.wait()

    ctx.report_progress.side_effect = report_progress
    return ctx


def _named_obs(station_id: int, name: str) -> dict:
    payload = copy.deepcopy(SAMPLE_OBSERVATION_DATA)
    payload["station_id"] = station_id
    payload["station_name"] = name
    return payload


@pytest.mark.usefixtures("no_disk_cache")
class TestFetchSurvivesCacheChurn:
    async def _overlap(self, monkeypatch, first, second):
        """Run `first` until it blocks after its cache write, run `second` to
        completion, then release `first`. Returns both results."""
        ticks = iter(range(1000, 2000))
        monkeypatch.setattr(server_module, "_now", lambda: float(next(ticks)))
        release, blocked = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(first(_gated_ctx(release, blocked)))
        await asyncio.wait_for(blocked.wait(), 5)
        second_result = await second()
        release.set()
        return await asyncio.wait_for(task, 5), second_result

    @pytest.mark.parametrize(
        ("fetch", "key"),
        [
            (lambda sid, ctx: server_module._get_observation_data(sid, ctx), "observation_{}"),
            (lambda sid, ctx: server_module._get_forecast_data(sid, ctx), "forecast_{}"),
            (
                lambda sid, ctx: server_module._get_station_details_data(sid, ctx),
                "station_id_{}",
            ),
        ],
    )
    async def test_eviction_by_other_key(self, upstream, monkeypatch, fetch, key):
        from .test_server import SAMPLE_FORECAST_DATA

        # The forecast decoder needs a full upstream payload; the defect under
        # test is in the handler, so stub forecast at the REST boundary.
        monkeypatch.setattr(
            server_module, "api_get_forecast", AsyncMock(return_value=SAMPLE_FORECAST_DATA)
        )
        monkeypatch.setattr(server_module, "cache", TTLCache(maxsize=1, ttl=300))
        monkeypatch.setattr(server_module, "_fetch_times", TTLCache(maxsize=1, ttl=300))
        for sid in (1, 2):
            upstream.set_json(f"observations/station/{sid}", _named_obs(sid, f"s{sid}"))
            upstream.set_json(f"stations/{sid}", _raw_station(sid))

        first, second = await self._overlap(
            monkeypatch,
            lambda ctx: fetch(1, ctx),
            lambda: fetch(2, None),
        )
        # The second request evicted the first's entries mid-flight.
        assert key.format(1) not in server_module.cache
        assert first.cache == "miss"
        assert first.ts_epoch == 1000.0
        assert second.ts_epoch == 1001.0
        assert first.data.station_id == 1
        assert second.data.station_id == 2

    async def test_stations_eviction(self, upstream, monkeypatch):
        monkeypatch.setattr(server_module, "cache", TTLCache(maxsize=1, ttl=300))
        monkeypatch.setattr(server_module, "_fetch_times", TTLCache(maxsize=1, ttl=300))
        upstream.set_json("stations", _raw_stations())
        upstream.set_json(OBS_PATH, SAMPLE_OBSERVATION_DATA)
        first, _ = await self._overlap(
            monkeypatch,
            lambda ctx: server_module._get_stations_data(ctx),
            lambda: server_module._get_observation_data(12345, None),
        )
        assert "stations" not in server_module.cache
        assert first.data.stations[0].station_id == 12345
        assert first.ts_epoch == 1000.0

    async def test_same_key_refresh_keeps_own_payload(self, upstream, monkeypatch):
        upstream.set_json(OBS_PATH, _named_obs(12345, "first"))

        async def second():
            upstream.set_json(OBS_PATH, _named_obs(12345, "second"))
            return await server_module._get_observation_data(12345, None, use_cache=False)

        first, second_result = await self._overlap(
            monkeypatch,
            lambda ctx: server_module._get_observation_data(12345, ctx, use_cache=False),
            second,
        )
        assert first.data.station_name == "first"
        assert first.ts_epoch == 1000.0
        assert second_result.data.station_name == "second"
        assert second_result.ts_epoch == 1001.0

    async def test_zero_ttl_disables_memory_cache(self, upstream, monkeypatch):
        monkeypatch.setattr(server_module, "cache", TTLCache(maxsize=100, ttl=0))
        monkeypatch.setattr(server_module, "_fetch_times", TTLCache(maxsize=100, ttl=0))
        upstream.set_json(OBS_PATH, SAMPLE_OBSERVATION_DATA)
        for _ in range(2):
            result = await _call("tempest_get_observation", {"station_id": 12345})
            assert "retrieved_at" in result
        assert [p for p, _ in upstream.requests] == [OBS_PATH, OBS_PATH]


class TestCacheTtlConfig:
    def test_zero_is_accepted(self, monkeypatch):
        monkeypatch.setenv("WEATHERFLOW_CACHE_TTL", "0")
        assert server_module._cache_ttl() == 0

    def test_negative_falls_back_with_warning(self, monkeypatch, caplog):
        monkeypatch.setenv("WEATHERFLOW_CACHE_TTL", "-5")
        with caplog.at_level(logging.WARNING):
            assert server_module._cache_ttl() == 300
        assert "negative" in caplog.text


# -- #151: startup with an unusable disk cache ----------------------------------


class TestDiskCacheUnavailable:
    async def test_server_starts_and_serves_memory_only(
        self, upstream, monkeypatch, tmp_path, caplog
    ):
        cache_root = tmp_path / "unwritable"
        monkeypatch.setattr(
            "mcp_server_tempest.cache.user_cache_dir", lambda _name: str(cache_root)
        )
        real_mkdir = pathlib.Path.mkdir
        attempts = []

        def deny(self, *args, **kwargs):
            if str(self).startswith(str(cache_root)):
                attempts.append(self)
                raise PermissionError(13, "Permission denied", str(self))
            return real_mkdir(self, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "mkdir", deny)
        upstream.set_json("stations", _raw_stations())
        upstream.set_json(OBS_PATH, SAMPLE_OBSERVATION_DATA)

        with caplog.at_level(logging.WARNING, logger="mcp_server_tempest.server"):
            # Lifespan runs on connect and initializes the disk cache.
            stations = await _call("tempest_get_stations", {})
            obs = await _call("tempest_get_observation", {"station_id": 12345})

        assert stations["stations"][0]["station_id"] == 12345
        assert obs["obs"][0]["air_temperature"] == 22.2
        assert len(attempts) == 1
        warnings = [r for r in caplog.records if "disk cache unavailable" in r.getMessage()]
        assert len(warnings) == 1
        assert server_module.disk_cache is None

    async def test_writable_cache_still_persists(self, upstream, monkeypatch, tmp_path):
        monkeypatch.setattr("mcp_server_tempest.cache.user_cache_dir", lambda _name: str(tmp_path))
        upstream.set_json("stations", _raw_stations())
        await _call("tempest_get_stations", {})
        files = [p.name for d in tmp_path.iterdir() for p in d.iterdir()]
        assert files == ["stations.json"]
        assert os.environ["WEATHERFLOW_API_TOKEN"] == "test-token"


# -- review-neon N1: upstream JSON reaches our models undecoded ----------------


async def _tool_error(tool: str, args: dict) -> dict:
    async with fastmcp.Client(mcp) as c:
        result = await c.call_tool(tool, args, raise_on_error=False)
    assert result.is_error is True
    return result.structured_content


class TestForecastKeepsUpstreamValues:
    """The weatherflow4py decode step that used to sit in front of the models
    rounded, defaulted and renamed values before validation."""

    FORECAST = {"station_id": 12345, "detailed": True}

    async def test_fractional_precipitation_is_not_truncated(self, upstream):
        payload = raw_forecast()
        payload["current_conditions"].update(
            precip_accum_local_day=1.9, precip_accum_local_yesterday=0.4, precip_accum_last_1hr=0.2
        )
        upstream.set_json("better_forecast", payload)
        cc = (await _call("tempest_get_forecast", self.FORECAST))["current_conditions"]
        assert cc["precip_accum_local_day"] == 1.9
        assert cc["precip_accum_local_yesterday"] == 0.4
        # Declared by the model but dropped by the old decoder, so always null.
        assert cc["precip_accum_last_1hr"] == 0.2

    async def test_absent_lightning_readings_are_not_reported_as_zero(self, upstream):
        payload = raw_forecast()
        for key in [k for k in payload["current_conditions"] if k.startswith("lightning_")]:
            del payload["current_conditions"][key]
        upstream.set_json("better_forecast", payload)
        detailed = (await _call("tempest_get_forecast", self.FORECAST))["current_conditions"]
        for key in (
            "lightning_strike_count_last_1hr",
            "lightning_strike_count_last_3hr",
            "lightning_strike_last_distance",
        ):
            assert detailed[key] is None, key
        server_module.cache.clear()
        summary = (await _call("tempest_get_forecast", {"station_id": 12345}))["current_conditions"]
        assert not [k for k in summary if k.startswith("lightning_")]

    async def test_measured_zero_and_reported_count_are_kept(self, upstream):
        payload = raw_forecast()
        payload["current_conditions"].update(
            lightning_strike_count=7, lightning_strike_count_last_1hr=0
        )
        upstream.set_json("better_forecast", payload)
        cc = (await _call("tempest_get_forecast", {"station_id": 12345}))["current_conditions"]
        assert cc["lightning_strike_count"] == 7
        assert cc["lightning_strike_count_last_1hr"] == 0

    async def test_precip_type_and_conditions_pass_through(self, upstream):
        # The decoder mapped an unrecognized precip_type to "none" and failed
        # the whole forecast on a condition string it did not know.
        payload = raw_forecast()
        payload["current_conditions"]["conditions"] = "Raining Frogs"
        payload["forecast"]["hourly"][0]["precip_type"] = "mixed_winter_precip"
        payload["forecast"]["daily"][0].pop("precip_type", None)
        upstream.set_json("better_forecast", payload)
        result = await _call("tempest_get_forecast", self.FORECAST)
        assert result["current_conditions"]["conditions"] == "Raining Frogs"
        assert result["forecast"]["hourly"][0]["precip_type"] == "mixed_winter_precip"
        assert result["forecast"]["daily"][0]["precip_type"] is None

    async def test_fractional_integer_reading_is_truncated_not_rejected(self, upstream):
        payload = raw_forecast()
        payload["current_conditions"]["relative_humidity"] = 58.5
        payload["forecast"]["hourly"][0]["precip_probability"] = 12.0
        upstream.set_json("better_forecast", payload)
        result = await _call("tempest_get_forecast", self.FORECAST)
        assert result["current_conditions"]["relative_humidity"] == 58
        assert result["forecast"]["hourly"][0]["precip_probability"] == 12
        # A measurement that can be fractional keeps its fraction.
        payload["forecast"]["hourly"][0]["uv"] = 3.7
        payload["current_conditions"]["uv"] = 2.4
        server_module.cache.clear()
        upstream.set_json("better_forecast", payload)
        result = await _call("tempest_get_forecast", self.FORECAST)
        assert result["forecast"]["hourly"][0]["uv"] == 3.7
        assert result["current_conditions"]["uv"] == 2.4

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda p: p.clear(),
            lambda p: p["current_conditions"].update(time=10**20),
            lambda p: p["forecast"]["daily"][0].update(sunrise=10**20),
            lambda p: p["forecast"]["hourly"][0].update(time=10**20),
            lambda p: p["forecast"].update(hourly="x"),
        ],
        ids=["empty-object", "cc-epoch", "daily-epoch", "hourly-epoch", "hourly-not-array"],
    )
    async def test_malformed_forecast_is_invalid_response_and_not_cached(self, upstream, mutate):
        payload = raw_forecast()
        mutate(payload)
        upstream.set_json("better_forecast", payload)
        err = await _tool_error("tempest_get_forecast", {"station_id": 12345})
        assert err["code"] == "upstream_invalid_response"
        assert "forecast_12345" not in server_module.cache


class TestStationsKeepUpstreamValues:
    async def test_station_item_without_device_id_is_null_not_minus_one(
        self, upstream, no_disk_cache
    ):
        payload = _raw_stations()
        payload["stations"][0]["station_items"] = [
            {
                "item": "wind",
                "station_id": 12345,
                "station_item_id": 1,
                "location_id": 2,
                "location_item_id": 3,
            }
        ]
        upstream.set_json("stations", payload)
        upstream.set_json("stations/12345", payload)
        stations = await _call("tempest_get_stations", {})
        assert stations["stations"][0]["station_items"][0]["device_id"] is None
        details = await _call("tempest_get_station_details", {"station_id": 12345})
        assert details["station_items"][0]["device_id"] is None

    async def test_optional_upstream_keys_may_be_absent(self, upstream, no_disk_cache):
        # The old decoder raised on a missing wifi_network_name / serial_number.
        payload = copy.deepcopy(SAMPLE_STATION_DATA)
        for device in payload["stations"][0]["devices"]:
            device.pop("serial_number", None)
            device["device_meta"].pop("wifi_network_name", None)
        upstream.set_json("stations", payload)
        await _call("tempest_get_stations", {})


# -- review-neon N2: one cache read per lookup --------------------------------


class _ExpiresAfterMembershipTest(TTLCache):
    """A TTL cache whose clock jumps past the TTL right after any membership
    test: an entry that is live for `key in cache` is expired by the next
    read. That is the boundary a check-then-index lookup can straddle."""

    def __init__(self, ttl: float = 300):
        self.now = [1000.0]
        super().__init__(maxsize=100, ttl=ttl, timer=lambda: self.now[0])

    def __contains__(self, key):
        found = super().__contains__(key)
        self.now[0] += self.ttl + 1
        return found


def test_expiring_cache_fixture_reproduces_the_race():
    # Positive control: check-then-index really does fail on this cache, so
    # the tests below would catch a reintroduced double read.
    racy = _ExpiresAfterMembershipTest()
    racy["k"] = "v"
    assert "k" in racy
    with pytest.raises(KeyError):
        racy["k"]
    # A single get() reads against one frozen clock value.
    fresh = _ExpiresAfterMembershipTest()
    fresh["k"] = "v"
    assert fresh.get("k") == "v"


class TestCacheEntryExpiringMidLookup:
    @pytest.mark.parametrize(
        ("tool", "args", "key"),
        [
            ("tempest_get_stations", {}, "stations"),
            ("tempest_get_station_details", {"station_id": 12345}, "station_id_12345"),
            ("tempest_get_forecast", {"station_id": 12345}, "forecast_12345"),
            ("tempest_get_observation", {"station_id": 12345}, "observation_12345"),
        ],
    )
    async def test_entry_expiring_mid_lookup_never_errors(
        self, upstream, no_disk_cache, monkeypatch, tool, args, key
    ):
        upstream.set_json("stations", _raw_stations())
        upstream.set_json("stations/12345", _raw_stations())
        upstream.set_json("better_forecast", raw_forecast())
        upstream.set_json(OBS_PATH, SAMPLE_OBSERVATION_DATA)
        racy = _ExpiresAfterMembershipTest()
        monkeypatch.setattr(server_module, "cache", racy)
        await _call(tool, args)  # miss: fetch and cache
        assert len(upstream.requests) == 1
        # The entry is live at the start of this lookup and expires during it.
        await _call(tool, args)
        await _call(tool, args)

    async def test_entry_expires_between_tool_calls(self, upstream, monkeypatch):
        # Ordinary expiry on a controllable clock, for contrast with the
        # mid-lookup case above: live within the TTL, refetched after it.
        now = [1000.0]
        monkeypatch.setattr(
            server_module, "cache", TTLCache(maxsize=100, ttl=300, timer=lambda: now[0])
        )
        upstream.set_json("better_forecast", raw_forecast())
        await _call("tempest_get_forecast", {"station_id": 12345})
        now[0] += 299
        await _call("tempest_get_forecast", {"station_id": 12345})
        assert len(upstream.requests) == 1  # still cached
        now[0] += 2
        await _call("tempest_get_forecast", {"station_id": 12345})
        assert len(upstream.requests) == 2  # expired: refetched, no error


# -- review-neon N3: the lifespan owns one shared HTTP session ----------------


class TestSharedHttpSession:
    async def test_tool_calls_share_the_lifespan_session(self, upstream, no_disk_cache):
        upstream.set_json("stations", _raw_stations())
        upstream.set_json(OBS_PATH, SAMPLE_OBSERVATION_DATA)
        opened: list = []
        real = rest.new_session

        def track():
            session = real()
            opened.append(session)
            return session

        with (
            patch.object(server_module, "new_session", side_effect=track),
            patch.object(rest, "new_session", side_effect=track),
        ):
            async with fastmcp.Client(mcp) as c:
                await c.call_tool("tempest_get_stations", {})
                await c.call_tool("tempest_get_observation", {"station_id": 12345})
                assert len(opened) == 1 and not opened[0].closed
        assert len(upstream.requests) == 2
        # Closed deterministically when the server's lifespan ends.
        assert opened[0].closed

    async def test_direct_call_without_lifespan_opens_and_closes_its_own(self, upstream):
        upstream.set_json("better_forecast", raw_forecast())
        opened: list = []
        real = rest.new_session

        def track():
            session = real()
            opened.append(session)
            return session

        with patch.object(rest, "new_session", side_effect=track):
            await server_module._get_forecast_data(12345, None)
        assert len(opened) == 1 and opened[0].closed


# -- Raw-payload edge cases the removed decoder used to absorb -----------------


class TestRawPayloadEdges:
    @pytest.mark.parametrize("stations", [None, []], ids=["one-station", "no-stations"])
    @pytest.mark.parametrize(
        ("tool", "args", "path"),
        [
            ("tempest_get_stations", {}, "stations"),
            ("tempest_get_station_details", {"station_id": 12345}, "stations/12345"),
        ],
    )
    async def test_station_body_without_status_is_invalid(
        self, upstream, no_disk_cache, tool, args, path, stations
    ):
        # The station endpoints always send a status envelope; a body without
        # one is not a WeatherFlow response, populated or empty.
        payload = _raw_stations()
        del payload["status"]
        if stations is not None:
            payload["stations"] = stations
        upstream.set_json(path, payload)
        err = await _tool_error(tool, args)
        assert err["code"] == "upstream_invalid_response"
        assert not server_module.cache

    @pytest.mark.parametrize("literal", ["1e400", "-1e400", "NaN", "Infinity"])
    @pytest.mark.parametrize(
        ("tool", "path", "needle"),
        [
            ("tempest_get_forecast", "better_forecast", '"air_temperature": 72.0'),
            ("tempest_get_observation", OBS_PATH, '"air_temperature": 22.2'),
        ],
    )
    async def test_non_finite_number_is_invalid_and_not_cached(
        self, upstream, tool, path, needle, literal
    ):
        # JSON has no infinity or NaN, but Python's decoder yields them for
        # an overflowing literal and for the bare tokens. Such a value cannot
        # be serialized back out, so it must be refused before it is cached.
        source = raw_forecast() if path == "better_forecast" else SAMPLE_OBSERVATION_DATA
        text = json.dumps(source)
        assert text.count(needle) >= 1, "fixture no longer has the reading this test edits"
        upstream.set_text(path, text.replace(needle, f'"air_temperature": {literal}', 1))
        args = {"station_id": 12345}
        assert (await _tool_error(tool, args))["code"] == "upstream_invalid_response"
        assert not server_module.cache
        # Nothing was cached, so a good response is fetched and served next.
        upstream.set_text(path, text)
        await _call(tool, args)
        assert len(upstream.requests) == 2

    async def test_numeric_device_revision_is_accepted_as_text(self, upstream, no_disk_cache):
        payload = _raw_stations()
        device = payload["stations"][0]["devices"][0]
        device["firmware_revision"] = 174
        device["hardware_revision"] = 1
        upstream.set_json("stations", payload)
        result = await _call("tempest_get_stations", {})
        out = result["stations"][0]["devices"][0]
        assert out["firmware_revision"] == "174"
        assert out["hardware_revision"] == "1"

    async def test_unknown_forecast_unit_is_invalid_response(self, upstream):
        # A unit we cannot name would mislabel every value it describes.
        payload = raw_forecast()
        payload["units"]["units_direction"] = "furlongs"
        upstream.set_json("better_forecast", payload)
        err = await _tool_error("tempest_get_forecast", {"station_id": 12345})
        assert err["code"] == "upstream_invalid_response"
