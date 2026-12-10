"""Loopback WeatherFlow REST fixture server for raw-HTTP tests.

Serves canned bodies over real HTTP so tests exercise the server's own
transport and decode path (including weatherflow4py's decoders) rather than
mocks of them. Point the REST layer at it by patching
``mcp_server_tempest.rest._BASE_URL`` to :attr:`FakeUpstream.base_url`.
"""

import copy
import json
from typing import Any

from aiohttp import web


class FakeUpstream:
    def __init__(self) -> None:
        # path (relative to the REST base, e.g. "stations/1") -> (status, body)
        self.routes: dict[str, tuple[int, str]] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []
        self._runner: web.AppRunner | None = None
        self.base_url = ""

    def set_json(self, path: str, payload: Any, status: int = 200) -> None:
        self.routes[path] = (status, json.dumps(payload))

    def set_text(self, path: str, body: str, status: int = 200) -> None:
        self.routes[path] = (status, body)

    async def _handle(self, request: web.Request) -> web.Response:
        path = request.match_info["tail"]
        self.requests.append((path, dict(request.query)))
        status, body = self.routes.get(path, (404, "{}"))
        return web.Response(status=status, text=body, content_type="application/json")

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/swd/rest/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}/swd/rest"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


def raw_forecast() -> dict:
    """SAMPLE_FORECAST_DATA plus the keys weatherflow4py's forecast decoder
    requires of a real upstream body."""
    from .test_server import SAMPLE_FORECAST_DATA

    payload = copy.deepcopy(SAMPLE_FORECAST_DATA)
    payload["units"].update(
        units_air_density="kg/m3", units_brightness="lux", units_solar_radiation="w/m2"
    )
    payload["current_conditions"]["is_precip_local_day_rain_check"] = False
    for hour in payload["forecast"]["hourly"]:
        hour["precip_type"] = "rain"  # the decoder can't re-serialize null
    return payload
