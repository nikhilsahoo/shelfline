from __future__ import annotations

import httpx

from shelfline.config import CatalogConfig
from shelfline.network import NetworkPolicy


class CatalogFetchError(RuntimeError):
    pass


MAX_FEED_BYTES = 10 * 1024 * 1024


class CatalogClient:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(timeout=20.0, follow_redirects=True)

    async def fetch_feed(
        self, catalog: CatalogConfig, url: str | None = None, *, policy: NetworkPolicy | None = None
    ) -> str:
        target_url = url or catalog.url
        try:
            request = (
                self._client.stream("GET", target_url, auth=_auth_tuple(catalog))
                if policy is None
                else policy.stream(self._client, target_url, _auth_tuple(catalog))
            )
            async with request as response:
                response.raise_for_status()
                length = response.headers.get("content-length", "")
                if length.isdigit() and int(length) > MAX_FEED_BYTES:
                    raise CatalogFetchError("Catalog exceeds the size limit")
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > MAX_FEED_BYTES:
                        raise CatalogFetchError("Catalog exceeds the size limit")
                    content.extend(chunk)
                return bytes(content).decode(response.encoding or "utf-8", errors="replace")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {401, 403}:
                raise CatalogFetchError(f"Authentication failed for catalog {catalog.name}") from None
            raise CatalogFetchError(f"Failed to fetch catalog {catalog.name}: HTTP {exc.response.status_code}") from None
        except httpx.HTTPError as exc:
            raise CatalogFetchError(f"Failed to fetch catalog {catalog.name}: {exc.__class__.__name__}") from None
    async def aclose(self) -> None:
        await self._client.aclose()


def _auth_tuple(catalog: CatalogConfig) -> tuple[str, str] | None:
    if catalog.auth is None:
        return None
    return catalog.auth["username"], catalog.auth["password"]
