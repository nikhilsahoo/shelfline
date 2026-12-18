import asyncio
from pathlib import Path

import httpx
import pytest

from shelfline.config import AppConfig, CatalogConfig
from shelfline.library import LibraryRepository
from shelfline.network import NetworkApprovalRequired, NetworkPolicy, NetworkPolicyError, origin
from shelfline.services import CatalogWorkflow
from shelfline.catalog.models import AcquisitionLink, CatalogEntry, CatalogFeed
from shelfline.app import ShelflineApp
from shelfline.tui.screens import CatalogsScreen, FeedScreen, NetworkConfirmation


def repository(tmp_path: Path) -> LibraryRepository:
    library = LibraryRepository(tmp_path / "state.db")
    library.initialize()
    return library


def test_origin_normalizes_ports_and_ipv6() -> None:
    assert origin("https://EXAMPLE.test:443/path") == "https://example.test"
    assert origin("http://[::1]:8080/x") == "http://[::1]:8080"
    with pytest.raises(NetworkPolicyError):
        origin("file:///etc/passwd")
    with pytest.raises(NetworkPolicyError):
        origin("https://user:pass@example.test/")


@pytest.mark.asyncio
async def test_redirect_is_checked_before_request_and_auth_not_forwarded(tmp_path: Path) -> None:
    library = repository(tmp_path)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("authorization")))
        if request.url.host == "catalog.test":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/private"})
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        policy = NetworkPolicy(library, "https://catalog.test/opds", "navigation")
        with pytest.raises(NetworkApprovalRequired) as exc:
            async with policy.stream(client, "https://catalog.test/opds", ("user", "secret")):
                pass
        assert exc.value.target == "http://127.0.0.1"
        assert len(seen) == 1
        library.trust_origin(exc.value.source, exc.value.target, exc.value.operation)
        async with policy.stream(client, "https://catalog.test/opds", ("user", "secret")) as response:
            assert response.status_code == 200
        assert seen[-1] == ("http://127.0.0.1/private", None)
    assert library.revoke_origins("https://catalog.test") == 1
    assert not library.is_origin_trusted("https://catalog.test", "http://127.0.0.1", "navigation")


@pytest.mark.asyncio
async def test_http_credentials_require_approval_but_local_anonymous_does_not(tmp_path: Path) -> None:
    library = repository(tmp_path)
    seen = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: seen.append(req) or httpx.Response(200))
    ) as client:
        policy = NetworkPolicy(library, "http://192.168.1.5/opds", "navigation")
        async with policy.stream(client, "http://192.168.1.5/opds") as response:
            assert response.status_code == 200
        with pytest.raises(NetworkApprovalRequired) as exc:
            async with policy.stream(client, "http://192.168.1.5/opds", ("user", "secret")):
                pass
        assert exc.value.operation == "http-auth"
        assert len(seen) == 1
        library.trust_origin(exc.value.source, exc.value.target, exc.value.operation)
        async with policy.stream(client, "http://192.168.1.5/opds", ("user", "secret")):
            pass
        assert seen[-1].headers["authorization"].startswith("Basic ")


@pytest.mark.asyncio
async def test_cover_request_is_blocked_until_specific_approval(tmp_path: Path) -> None:
    requests = []
    catalog = CatalogConfig(name="Local", url="http://localhost:8080/opds")
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: requests.append(str(req.url))
            or httpx.Response(200, headers={"content-type": "image/png"}, content=b"image")
        )
    )
    workflow = CatalogWorkflow(AppConfig(tmp_path, [catalog]), tmp_path / "state.db", client)
    entry = CatalogEntry(
        title="Book", identifier=None, updated=None, cover_image_url="http://127.0.0.1/cover"
    )
    with pytest.raises(NetworkApprovalRequired) as exc:
        await workflow.cache_catalog_entry_cover(catalog, entry)
    assert requests == []
    workflow.library.trust_origin(exc.value.source, exc.value.target, "navigation")
    with pytest.raises(NetworkApprovalRequired):
        await workflow.cache_catalog_entry_cover(catalog, entry)
    workflow.library.trust_origin(exc.value.source, exc.value.target, "cover")
    assert await workflow.cache_catalog_entry_cover(catalog, entry) is not None
    assert requests == ["http://127.0.0.1/cover"]
    await workflow.aclose()


@pytest.mark.asyncio
async def test_user_approval_is_persistent_and_revocable(tmp_path: Path) -> None:
    seen = []
    catalog = CatalogConfig(name="Local", url="http://localhost:8080/opds")
    config = AppConfig(tmp_path, [catalog])

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "localhost":
            return httpx.Response(302, headers={"location": "https://cdn.test/opds"})
        return httpx.Response(
            200,
            text='<feed xmlns="http://www.w3.org/2005/Atom"><title>Catalog</title></feed>',
        )

    workflow = CatalogWorkflow(
        config, tmp_path / "state.db", httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    app = ShelflineApp(config=config, workflow=workflow)
    async with app.run_test() as pilot:
        screen = app.screen
        assert isinstance(screen, CatalogsScreen)
        task = asyncio.create_task(screen.open_catalog())
        await pilot.pause()
        assert isinstance(app.screen, NetworkConfirmation)
        assert seen == ["http://localhost:8080/opds"]
        await pilot.press("n")
        await task
        assert seen == ["http://localhost:8080/opds"]
        task = asyncio.create_task(screen.open_catalog())
        await pilot.pause()
        assert isinstance(app.screen, NetworkConfirmation)
        await pilot.press("y")
        await task
        await pilot.pause()
        assert isinstance(app.screen, FeedScreen)
        reopened = repository(tmp_path)
        assert reopened.is_origin_trusted("http://localhost:8080", "https://cdn.test", "navigation")
        assert reopened.revoke_origins("http://localhost:8080") == 1
        assert not reopened.is_origin_trusted(
            "http://localhost:8080", "https://cdn.test", "navigation"
        )
    await workflow.aclose()


@pytest.mark.asyncio
async def test_denied_download_does_not_remove_existing_partial_file(tmp_path: Path) -> None:
    catalog = CatalogConfig(name="Local", url="http://localhost:8080/opds")
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    workflow = CatalogWorkflow(AppConfig(tmp_path, [catalog]), tmp_path / "state.db", client)
    partial = tmp_path / "Book.epub.part"
    partial.write_bytes(b"existing")
    entry = CatalogEntry(
        title="Book",
        identifier=None,
        updated=None,
        acquisition_links=[
            AcquisitionLink(
                href="https://elsewhere.test/book.epub",
                relation="http://opds-spec.org/acquisition",
                media_type="application/epub+zip",
            )
        ],
    )
    with pytest.raises(NetworkApprovalRequired):
        await workflow.download_acquisition(catalog, entry)
    assert partial.read_bytes() == b"existing"
    await workflow.aclose()


@pytest.mark.asyncio
async def test_external_cover_requires_explicit_user_approval(tmp_path: Path) -> None:
    seen = []
    catalog = CatalogConfig(name="Local", url="http://localhost:8080/opds")
    config = AppConfig(tmp_path, [catalog])
    entry = CatalogEntry(
        title="Book", identifier=None, updated=None, cover_image_url="https://cdn.test/cover.png"
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: seen.append(str(req.url))
            or httpx.Response(200, headers={"content-type": "image/png"}, content=b"image")
        )
    )
    workflow = CatalogWorkflow(config, tmp_path / "state.db", client)
    app = ShelflineApp(config=config, workflow=workflow)
    feed = CatalogFeed("Books", catalog.url, None, [entry])
    async with app.run_test() as pilot:
        screen = FeedScreen(feed, catalog=catalog, workflow=workflow)
        await app.push_screen(screen)
        await pilot.pause()
        assert seen == []
        task = asyncio.create_task(screen.action_approve_cover())
        await pilot.pause()
        assert isinstance(app.screen, NetworkConfirmation)
        await pilot.press("y")
        await task
        assert seen == ["https://cdn.test/cover.png"]
        assert workflow.library.is_origin_trusted(
            "http://localhost:8080", "https://cdn.test", "cover"
        )
    await workflow.aclose()
