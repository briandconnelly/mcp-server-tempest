"""#149: the real stdio server keeps stdout protocol-only on decoder failures.

Launches the packaged server over stdio (via a test launcher that points the
REST base URL at a loopback fixture server), feeds it a malformed upstream
body through an endpoint decoded by weatherflow4py, and checks that every
stdout line is a JSON-RPC message, the tool error is structured, and the
connection still serves a following call.
"""

import asyncio
import json
import os
import pathlib
import sys

import pytest

from .test_server import SAMPLE_OBSERVATION_DATA
from .upstream import FakeUpstream

LAUNCHER = pathlib.Path(__file__).with_name("_stdio_launcher.py")
PROTOCOL = "2025-11-25"


@pytest.fixture()
async def upstream():
    server = FakeUpstream()
    await server.start()
    yield server
    await server.stop()


class StdioSession:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        self.stdout_lines: list[bytes] = []
        self._next_id = 0

    async def send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message).encode() + b"\n")
        await self.proc.stdin.drain()

    async def request(self, method: str, params: dict) -> dict:
        self._next_id += 1
        rid = self._next_id
        await self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        assert self.proc.stdout is not None
        while True:
            line = await asyncio.wait_for(self.proc.stdout.readline(), 20)
            assert line, "server closed stdout"
            self.stdout_lines.append(line)
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue  # non-protocol output; reported by the caller
            if message.get("id") == rid:
                return message


async def test_malformed_upstream_keeps_stdout_protocol_only(upstream, tmp_path):
    upstream.set_text("stations", "{not json")
    upstream.set_json("observations/station/12345", SAMPLE_OBSERVATION_DATA)

    env = {
        **os.environ,
        "WEATHERFLOW_API_TOKEN": "test-token",
        # Isolate the disk cache from the developer's real cache directory.
        "XDG_CACHE_HOME": str(tmp_path),
        "HOME": str(tmp_path),
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(LAUNCHER),
        upstream.base_url,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    session = StdioSession(proc)
    responses: dict[str, dict] = {}
    try:
        responses["init"] = await session.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "stdio-test", "version": "0"},
            },
        )
        await session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        responses["bad"] = await session.request(
            "tools/call", {"name": "tempest_get_stations", "arguments": {}}
        )
        responses["good"] = await session.request(
            "tools/call",
            {"name": "tempest_get_observation", "arguments": {"station_id": 12345}},
        )
    finally:
        assert proc.stdin is not None
        proc.stdin.close()
        try:
            remaining, _ = await asyncio.wait_for(proc.communicate(), 10)
        except TimeoutError:
            proc.kill()
            remaining, _ = await proc.communicate()

    # Check stdout first, including output flushed only at exit: a print()
    # to a piped stdout is block-buffered and may surface after the responses.
    for line in [*session.stdout_lines, *remaining.splitlines()]:
        if line.strip():
            assert json.loads(line).get("jsonrpc") == "2.0", line

    assert "result" in responses["init"]
    bad = responses["bad"]["result"]
    assert bad["isError"] is True
    assert bad["structuredContent"]["code"] == "upstream_invalid_response"
    good = responses["good"]["result"]
    assert good.get("isError") is not True
    assert good["structuredContent"]["station_id"] == 12345
