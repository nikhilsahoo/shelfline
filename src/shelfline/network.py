from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator
from urllib.parse import urljoin, urlsplit

import httpx

from shelfline.library import LibraryRepository


class NetworkPolicyError(RuntimeError):
    """A network request violates the catalog's trust policy."""


class NetworkApprovalRequired(NetworkPolicyError):
    def __init__(self, source: str, target: str, operation: str) -> None:
        self.source = source
        self.target = target
        self.operation = operation
        super().__init__(f"Approval required for {operation} from {source} to {target}")


def origin(url: str) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in url):
        raise NetworkPolicyError("Invalid URL")
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            raise ValueError("Invalid scheme or host")
        if parts.username is not None or parts.password is not None:
            raise ValueError("URL contains credentials")
        host = parts.hostname.encode("idna").decode("ascii").lower()
        if ":" in host:
            host = f"[{host}]"
        port = parts.port
        scheme = parts.scheme.lower()
        if port is not None and port != (443 if scheme == "https" else 80):
            host = f"{host}:{port}"
        return f"{scheme}://{host}"
    except (ValueError, UnicodeError) as exc:
        raise NetworkPolicyError("Invalid HTTP URL") from exc


class NetworkPolicy:
    def __init__(self, library: LibraryRepository, catalog_url: str, operation: str) -> None:
        self.library = library
        self.source = origin(catalog_url)
        self.operation = operation

    def check(self, url: str) -> str:
        target = origin(url)
        if target != self.source and not self.library.is_origin_trusted(
            self.source, target, self.operation
        ):
            raise NetworkApprovalRequired(self.source, target, self.operation)
        return target

    @asynccontextmanager
    async def stream(
        self,
        client: httpx.AsyncClient,
        url: str,
        auth: httpx.AuthTypes | None = None,
    ) -> AsyncIterator[httpx.Response]:
        current = url
        credentials = auth
        for _ in range(11):
            target = self.check(current)
            if target != self.source:
                credentials = None
            elif credentials is not None and target.startswith("http://"):
                if not self.library.is_origin_trusted(self.source, target, "http-auth"):
                    raise NetworkApprovalRequired(self.source, target, "http-auth")
            async with client.stream(
                "GET", current, auth=credentials, follow_redirects=False
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise NetworkPolicyError("Redirect has no destination")
                    current = urljoin(current, location)
                    continue
                yield response
                return
        raise NetworkPolicyError("Too many redirects")
