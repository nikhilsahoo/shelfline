from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path, PurePath

import httpx

from shelfline.network import NetworkPolicy


class DownloadError(RuntimeError):
    """Raised when a download cannot be completed."""


@dataclass(frozen=True)
class DownloadProgress:
    bytes_received: int
    total_bytes: int | None

    @property
    def percent(self) -> float | None:
        if not self.total_bytes:
            return None
        return round((self.bytes_received / self.total_bytes) * 100, 2)


ProgressCallback = Callable[[DownloadProgress], None]
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024


def partial_download_path(destination_dir: Path | PurePath, filename: str) -> Path | PurePath:
    return destination_dir / f"{filename}.part"


def safe_replace(partial_path: Path, final_path: Path) -> None:
    os.link(partial_path, final_path)
    partial_path.unlink()


def _content_length(response: httpx.Response) -> int | None:
    value = response.headers.get("Content-Length")
    if value is None or not value.isdigit():
        return None

    return int(value)


class DownloadService:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(timeout=60.0, follow_redirects=True)
        self._active = False

    async def download(
        self,
        *,
        url: str,
        destination_dir: Path,
        filename: str,
        auth: httpx.AuthTypes | None = None,
        on_progress: ProgressCallback | None = None,
        policy: NetworkPolicy | None = None,
    ) -> Path:
        if self._active:
            raise DownloadError("A download is already active")
        if not filename or filename in {".", ".."} or any(c in filename for c in "/\\:"):
            raise DownloadError("Invalid download filename")

        self._active = True
        final_path = destination_dir / filename
        partial_path = partial_download_path(destination_dir, filename)
        partial_created = False

        try:
            destination_dir.mkdir(parents=True, exist_ok=True)
            if final_path.exists():
                raise DownloadError(f"Download destination already exists: {final_path}")

            try:
                request = (
                    policy.stream(self._client, url, auth)
                    if policy is not None
                    else self._client.stream("GET", url, auth=auth)
                )
                async with request as response:
                    if 300 <= response.status_code < 400:
                        raise DownloadError(f"HTTP {response.status_code}")
                    if response.status_code >= 400:
                        raise DownloadError(f"HTTP {response.status_code}")

                    total_bytes = _content_length(response)
                    if total_bytes is not None and total_bytes > MAX_DOWNLOAD_BYTES:
                        raise DownloadError("Download exceeds the size limit")
                    bytes_received = 0
                    with partial_path.open("xb") as partial_file:
                        partial_created = True
                        async for chunk in response.aiter_bytes():
                            if not chunk:
                                continue
                            if bytes_received + len(chunk) > MAX_DOWNLOAD_BYTES:
                                raise DownloadError("Download exceeds the size limit")
                            partial_file.write(chunk)
                            bytes_received += len(chunk)
                            if on_progress is not None:
                                on_progress(
                                    DownloadProgress(
                                        bytes_received=bytes_received,
                                        total_bytes=total_bytes,
                                    )
                                )

                    try:
                        safe_replace(partial_path, final_path)
                    except FileExistsError:
                        raise DownloadError(f"Download destination already exists: {final_path}") from None
                    return final_path
            except httpx.HTTPError as exc:
                raise DownloadError(f"Network error: {type(exc).__name__}") from None
        except BaseException:
            if partial_created and partial_path.exists():
                partial_path.unlink()
            raise
        finally:
            self._active = False

    async def aclose(self) -> None:
        await self._client.aclose()
