import base64
import gzip
import traceback

import httpx
import pytest
from pytest_httpx import HTTPXMock

from shelfline.catalog.client import CatalogClient, CatalogFetchError
from shelfline.config import CatalogConfig


@pytest.mark.asyncio
async def test_fetch_feed_without_auth(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url="https://example.test/opds", text="<feed><title>Hi</title></feed>")
    client = CatalogClient(httpx.AsyncClient())

    text = await client.fetch_feed(CatalogConfig(name="Public", url="https://example.test/opds"))

    assert "<title>Hi</title>" in text


@pytest.mark.asyncio
async def test_fetch_feed_with_basic_auth(httpx_mock: HTTPXMock) -> None:
    expected = "Basic " + base64.b64encode(b"alice:secret").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == expected
        return httpx.Response(200, text="<feed><title>Private</title></feed>")

    httpx_mock.add_callback(handler, url="https://example.test/private")
    client = CatalogClient(httpx.AsyncClient())

    text = await client.fetch_feed(
        CatalogConfig(
            name="Private",
            url="https://example.test/private",
            auth={"username": "alice", "password": "secret"},
        )
    )

    assert "Private" in text


@pytest.mark.asyncio
async def test_fetch_feed_redacts_password_on_error(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url="https://example.test/private", status_code=401)
    client = CatalogClient(httpx.AsyncClient())

    with pytest.raises(CatalogFetchError) as exc:
        await client.fetch_feed(
            CatalogConfig(
                name="Private",
                url="https://example.test/private",
                auth={"username": "alice", "password": "secret"},
            )
        )

    assert "secret" not in str(exc.value)
    assert "Authentication failed for catalog Private" in str(exc.value)


@pytest.mark.asyncio
async def test_fetch_feed_does_not_expose_query_in_traceback(httpx_mock: HTTPXMock) -> None:
    url = "https://example.test/private?token=secret"
    httpx_mock.add_response(url=url, status_code=500)
    async with httpx.AsyncClient() as http_client:
        with pytest.raises(CatalogFetchError) as error:
            await CatalogClient(http_client).fetch_feed(CatalogConfig("Private", url))
    assert "secret" not in "".join(traceback.format_exception(error.value))


@pytest.mark.asyncio
async def test_fetch_feed_limits_stream_without_content_length(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shelfline.catalog.client.MAX_FEED_BYTES", 3)
    httpx_mock.add_response(stream=httpx.ByteStream(b"large"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(CatalogFetchError, match="size limit"):
            await CatalogClient(client).fetch_feed(CatalogConfig("Test", "https://example.test"))


@pytest.mark.asyncio
async def test_fetch_feed_decodes_gzip_once(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        stream=httpx.ByteStream(gzip.compress(b"<feed>hello</feed>")),
        headers={"content-encoding": "gzip"},
    )
    async with httpx.AsyncClient() as client:
        body = await CatalogClient(client).fetch_feed(CatalogConfig("Test", "https://example.test"))
    assert body == "<feed>hello</feed>"
