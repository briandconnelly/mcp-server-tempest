"""End-to-end reliability tests: raw HTTP fixtures through the MCP handlers.

Covers partial observations (#147, #148), fetch results surviving cache
expiry/eviction (#150), and startup with an unusable disk cache (#151).
"""

import asyncio
import copy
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
from .upstream import FakeUpstream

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
    """SAMPLE_STATION_DATA plus the keys the real station decoder requires."""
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
