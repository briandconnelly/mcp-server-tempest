# ruff: noqa: F811 - pytest fixtures imported from test_reliability
"""Upstream response validation before caching (#159, #160, #161).

Every rejection must leave the memory and disk caches untouched, and a failed
refresh must not replace a valid entry.
"""

import copy

import fastmcp
import pytest

import mcp_server_tempest.server as server_module
from mcp_server_tempest.models import StationResponse, StationsResponse
from mcp_server_tempest.server import mcp

from .test_reliability import (  # noqa: F401 - pytest fixtures
    OBS_PATH,
    _call,
    _raw_station,
    _raw_stations,
    fresh_caches,
    upstream,
)
from .test_server import SAMPLE_OBSERVATION_DATA
from .upstream import raw_forecast

FAILED = {"status_code": 42, "status_message": "FAILED"}
IMPERIAL = {
    "units_temp": "f",
    "units_wind": "mph",
    "units_pressure": "inhg",
    "units_precip": "in",
    "units_distance": "mi",
    "units_direction": "cardinal",
    "units_other": "imperial",
}


def _observation(**top) -> dict:
    payload = copy.deepcopy(SAMPLE_OBSERVATION_DATA)
    payload.update(top)
    return payload


def _forecast(**top) -> dict:
    payload = raw_forecast()
    payload.update(top)
    return payload


def _stations(**top) -> dict:
    payload = _raw_stations()
    payload.update(top)
    return payload


async def _error(tool: str, args: dict) -> dict:
    async with fastmcp.Client(mcp) as c:
        result = await c.call_tool(tool, args, raise_on_error=False)
    assert result.is_error is True
    return result.structured_content


@pytest.fixture()
def disk(monkeypatch, tmp_path):
    """Enable the real disk cache under tmp_path; returns a lister of its files."""
    monkeypatch.setattr("mcp_server_tempest.cache.user_cache_dir", lambda _name: str(tmp_path))
    return lambda: sorted(p.name for d in tmp_path.iterdir() for p in d.iterdir())


# (tool, args, upstream path, valid body factory, memory cache key)
TOOLS = [
    ("tempest_get_stations", {}, "stations", _stations, "stations"),
    (
        "tempest_get_station_details",
        {"station_id": 12345},
        "stations/12345",
        lambda **top: {**_raw_station(12345), **top},
        "station_id_12345",
    ),
    (
        "tempest_get_forecast",
        {"station_id": 12345},
        "better_forecast",
        _forecast,
        "forecast_12345",
    ),
    ("tempest_get_observation", {"station_id": 12345}, OBS_PATH, _observation, "observation_12345"),
]


# -- #161: status envelope ----------------------------------------------------


@pytest.mark.parametrize(("tool", "args", "path", "body", "key"), TOOLS)
class TestStatusEnvelope:
    async def test_nonzero_status_is_rejected_and_not_cached(
        self, upstream, disk, tool, args, path, body, key
    ):
        upstream.set_json(path, body(status=FAILED))
        err = await _error(tool, args)
        assert err["code"] == "upstream_invalid_response"
        assert err["details"]["upstream_status_code"] == 42
        assert "FAILED" not in str(err)  # upstream text is not echoed
        assert key not in server_module.cache
        assert disk() == []

        # The next ordinary request fetches upstream again and recovers.
        upstream.set_json(path, body(status={"status_code": 0, "status_message": "SUCCESS"}))
        await _call(tool, args)
        assert len(upstream.requests) == 2

    @pytest.mark.parametrize(
        "status", [None, [], "SUCCESS", {}, {"status_code": False}, {"status_code": "0"}]
    )
    async def test_malformed_status_is_rejected(
        self, upstream, disk, tool, args, path, body, key, status
    ):
        upstream.set_json(path, body(status=status))
        err = await _error(tool, args)
        assert err["code"] == "upstream_invalid_response"
        assert key not in server_module.cache
        assert disk() == []


async def test_forecast_without_status_is_accepted(upstream):
    payload = raw_forecast()
    payload.pop("status", None)
    upstream.set_json("better_forecast", payload)
    await _call("tempest_get_forecast", {"station_id": 12345})


# -- #159: returned station must match the request ----------------------------


class TestStationMismatch:
    @pytest.mark.parametrize("returned", [True, 12345.0, 12345.9, "12345", None])
    async def test_observation_non_int_station_id_rejected(self, upstream, returned):
        upstream.set_json(OBS_PATH, _observation(station_id=returned))
        err = await _error("tempest_get_observation", {"station_id": 12345})
        assert err["code"] == "upstream_invalid_response"
        assert "observation_12345" not in server_module.cache

    async def test_observation_mismatch_not_cached(self, upstream):
        upstream.set_json(OBS_PATH, _observation(station_id=999))
        err = await _error("tempest_get_observation", {"station_id": 12345})
        assert err["code"] == "upstream_invalid_response"
        assert err["details"]["requested_station_id"] == 12345
        assert err["details"]["returned_station_id"] == 999
        assert "observation_12345" not in server_module.cache

        upstream.set_json(OBS_PATH, _observation())
        await _call("tempest_get_observation", {"station_id": 12345})
        assert len(upstream.requests) == 2

    @pytest.mark.parametrize("returned", [12345.9, 12345.0, True, "12345", None])
    async def test_station_details_non_int_station_id_rejected(self, upstream, disk, returned):
        payload = _raw_station(12345)
        payload["stations"][0]["station_id"] = returned
        upstream.set_json("stations/12345", payload)
        err = await _error("tempest_get_station_details", {"station_id": 12345})
        assert err["code"] == "upstream_invalid_response"
        assert "station_id_12345" not in server_module.cache
        assert disk() == []

    async def test_station_details_mismatch_not_cached(self, upstream, disk):
        upstream.set_json("stations/12345", _raw_station(999))
        err = await _error("tempest_get_station_details", {"station_id": 12345})
        assert err["code"] == "upstream_invalid_response"
        assert err["details"]["returned_station_id"] == 999
        assert "station_id_12345" not in server_module.cache
        assert disk() == []

        upstream.set_json("stations/12345", _raw_station(12345))
        await _call("tempest_get_station_details", {"station_id": 12345})
        assert len(upstream.requests) == 2

    async def test_failed_observation_refresh_keeps_valid_entry(self, upstream):
        upstream.set_json(OBS_PATH, _observation())
        await _call("tempest_get_observation", {"station_id": 12345})
        entry = server_module.cache["observation_12345"]
        fetched = server_module._fetch_times["observation_12345"]

        upstream.set_json(OBS_PATH, _observation(station_id=999))
        err = await _error("tempest_get_observation", {"station_id": 12345, "refresh": True})
        assert err["code"] == "upstream_invalid_response"
        assert server_module.cache["observation_12345"] is entry
        assert server_module._fetch_times["observation_12345"] == fetched

        # An ordinary call is still served from the surviving entry.
        result = await _call("tempest_get_observation", {"station_id": 12345})
        assert result["station_id"] == 12345
        assert len(upstream.requests) == 2

    async def test_failed_station_details_refresh_keeps_disk_entry(self, upstream, disk):
        upstream.set_json("stations/12345", _raw_station(12345))
        await _call("tempest_get_station_details", {"station_id": 12345})
        assert disk() == ["station_id_12345.json"]

        upstream.set_json("stations/12345", _raw_station(999))
        args = {"station_id": 12345, "refresh": True}
        assert (await _error("tempest_get_station_details", args))["code"] == (
            "upstream_invalid_response"
        )

        # Drop memory only: the disk entry must have survived the failed refresh.
        server_module.cache.clear()
        server_module._fetch_times.clear()
        result = await _call("tempest_get_station_details", {"station_id": 12345})
        assert result["station_id"] == 12345
        assert len(upstream.requests) == 2


@pytest.mark.parametrize("tier", ["memory", "disk"])
class TestPreexistingBadCacheEntries:
    """Entries written before these checks existed are treated as misses."""

    @staticmethod
    def _seed(tier: str, key: str, model) -> None:
        if tier == "memory":
            server_module.cache[key] = model
            server_module._fetch_times[key] = server_module._now()
        else:
            dc = server_module._get_disk_cache()
            assert dc is not None
            dc.set(key, model)

    async def test_cached_wrong_station_is_refetched(self, upstream, disk, tier):
        wrong = StationResponse.model_validate(_raw_station(999)["stations"][0])
        self._seed(tier, "station_id_12345", wrong)
        upstream.set_json("stations/12345", _raw_station(12345))
        result = await _call("tempest_get_station_details", {"station_id": 12345})
        assert result["station_id"] == 12345
        assert len(upstream.requests) == 1

    async def test_cached_failed_stations_is_refetched(self, upstream, disk, tier):
        failed = StationsResponse.model_validate(_stations(status=FAILED))
        self._seed(tier, "stations", failed)
        upstream.set_json("stations", _stations())
        await _call("tempest_get_stations", {})
        assert len(upstream.requests) == 1


# -- #160: observation units are server-derived --------------------------------

METRIC = {
    "units_temp": "c",
    "units_wind": "mps",
    "units_pressure": "mb",
    "units_precip": "mm",
    "units_distance": "km",
    "units_direction": "degrees",
    "units_other": "metric",
}


class TestObservationUnits:
    async def test_absent_units_are_metric(self, upstream):
        upstream.set_json(OBS_PATH, _observation())
        result = await _call("tempest_get_observation", {"station_id": 12345})
        assert result["units"] == METRIC

    async def test_matching_metric_units_accepted(self, upstream):
        upstream.set_json(OBS_PATH, _observation(units=METRIC))
        result = await _call("tempest_get_observation", {"station_id": 12345})
        assert result["units"] == METRIC

    @pytest.mark.parametrize("units", [IMPERIAL, None, {}, "metric"])
    async def test_conflicting_units_rejected_not_cached(self, upstream, units):
        upstream.set_json(OBS_PATH, _observation(units=units))
        err = await _error("tempest_get_observation", {"station_id": 12345})
        assert err["code"] == "upstream_invalid_response"
        assert "observation_12345" not in server_module.cache

    async def test_imperial_station_units_unaffected(self, upstream):
        upstream.set_json(OBS_PATH, _observation(station_units=IMPERIAL))
        result = await _call("tempest_get_observation", {"station_id": 12345})
        assert result["units"] == METRIC
        assert result["station_units"]["units_temp"] == "f"
        assert result["obs"][0]["air_temperature"] == 22.2
