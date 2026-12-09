"""种子下载：每一跳发出前校验 URL，禁止先跟随再事后检查。"""
import asyncio
from unittest.mock import AsyncMock, patch

import httpx

from services.scraper import MTeamAPI


def _run_download(handler, token_url: str):
    requested = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return handler(request)

    async def run():
        transport = httpx.MockTransport(wrapped)
        async with httpx.AsyncClient(transport=transport) as client:
            api = MTeamAPI("plain-api-key")
            with patch("services.scraper.get_mteam_http_client", return_value=client):
                with patch.object(
                    api,
                    "gen_download_token",
                    new=AsyncMock(return_value={"success": True, "data": token_url}),
                ):
                    content = await api.download_torrent("12345")
        return content

    return asyncio.run(run()), requested


def test_download_aborts_before_requesting_metadata_hop():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host and "m-team.cc" in request.url.host:
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data"},
                request=request,
            )
        return httpx.Response(200, content=b"IMDS", request=request)

    content, requested = _run_download(handler, "https://api.m-team.cc/dl?token=1")
    assert content is None
    assert requested == ["https://api.m-team.cc/dl?token=1"]
    assert all("169.254" not in url for url in requested)


def test_download_allows_mteam_cdn_redirect():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.m-team.cc":
            return httpx.Response(
                302,
                headers={"Location": "https://fr1.halomt.com/file.torrent"},
                request=request,
            )
        return httpx.Response(200, content=b"d8:announce", request=request)

    content, requested = _run_download(handler, "https://api.m-team.cc/dl?token=1")
    assert content == b"d8:announce"
    assert requested == [
        "https://api.m-team.cc/dl?token=1",
        "https://fr1.halomt.com/file.torrent",
    ]


def test_download_allows_mteam_to_mteam_redirect():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.m-team.cc":
            return httpx.Response(
                302,
                headers={"Location": "https://kp.m-team.cc/file.torrent"},
                request=request,
            )
        return httpx.Response(200, content=b"d8:announce", request=request)

    content, requested = _run_download(handler, "https://api.m-team.cc/dl?token=1")
    assert content == b"d8:announce"
    assert requested == [
        "https://api.m-team.cc/dl?token=1",
        "https://kp.m-team.cc/file.torrent",
    ]
