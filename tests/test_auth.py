"""Tests for how Homevolt sends the device password."""

from __future__ import annotations

import asyncio
import warnings

from aiohttp import web
from aiohttp.test_utils import TestServer

from homevolt import Homevolt


async def _request_with_password(password: str | None) -> list[str | None]:
    """Make one GET and one POST against a local server and return the headers."""
    received: list[str | None] = []

    async def handler(request: web.Request) -> web.Response:
        received.append(request.headers.get("Authorization"))
        return web.json_response({})

    app = web.Application()
    app.router.add_get("/ems.json", handler)
    app.router.add_post("/console.json", handler)
    async with TestServer(app, host="127.0.0.1") as server:
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            async with Homevolt(f"127.0.0.1:{server.port}", password) as client:
                await client._get_json(f"{client.base_url}/ems.json")
                await client._post(f"{client.base_url}/console.json", {"cmd": "x"})
    return received


def test_password_is_sent_as_basic_auth_header() -> None:
    """Send the password without the auth argument aiohttp 3.14 deprecates."""
    received = asyncio.run(_request_with_password("secret"))

    assert received == ["Basic YWRtaW46c2VjcmV0"] * 2


def test_no_password_sends_no_auth_header() -> None:
    """Send no Authorization header when no password is configured."""
    received = asyncio.run(_request_with_password(None))

    assert received == [None, None]
