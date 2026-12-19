from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from shelfline.app import ShelflineApp
from shelfline.config import AppConfig, CatalogConfig
from shelfline.downloads import DownloadProgress
from shelfline.library import BookRecord, LibraryRepository
from shelfline.tui.screens import CatalogsScreen, LibraryScreen, SetupScreen
from shelfline.tui.theme import BASIC_AUTH_LABEL, NO_AUTH_LABEL
from shelfline.tui.widgets import CatalogList, CatalogRow, CoverDisplay, DownloadProgressDisplay


@pytest.mark.asyncio
async def test_app_opens_setup_screen_without_config() -> None:
    app = ShelflineApp(config=None)

    async with app.run_test():
        assert isinstance(app.screen, SetupScreen)
        assert "Library path" in str(app.screen.query_one("#setup-title").renderable)


@pytest.mark.asyncio
async def test_app_opens_catalog_screen_with_config_and_no_catalogs(tmp_path: Path) -> None:
    config = AppConfig(library_path=tmp_path, catalogs=[])
    app = ShelflineApp(config=config)

    async with app.run_test():
        assert isinstance(app.screen, CatalogsScreen)


@pytest.mark.asyncio
async def test_app_opens_catalog_screen_with_config_catalogs_and_empty_library(tmp_path: Path) -> None:
    repo = LibraryRepository(tmp_path / "state.db")
    repo.initialize()
    config = AppConfig(
        library_path=tmp_path,
        catalogs=[CatalogConfig(name="Standard Ebooks", url="https://standardebooks.org/opds")],
    )
    app = ShelflineApp(config=config, library=repo)

    async with app.run_test():
        assert isinstance(app.screen, CatalogsScreen)


@pytest.mark.asyncio
async def test_app_opens_library_screen_with_config_catalogs_and_books(tmp_path: Path) -> None:
    repo = LibraryRepository(tmp_path / "state.db")
    repo.initialize()
    repo.add_book(
        BookRecord(
            title="Interesting Book",
            authors=["Ada Lovelace"],
            identifiers=["urn:book:interesting"],
            source_catalog="Standard Ebooks",
            source_entry_url="https://standardebooks.org/opds/book",
            acquisition_url="https://standardebooks.org/books/interesting.epub",
            media_type="application/epub+zip",
            cover_image_url=None,
            cover_image_path=None,
            local_file_path=tmp_path / "Interesting Book.epub",
        )
    )
    config = AppConfig(
        library_path=tmp_path,
        catalogs=[CatalogConfig(name="Standard Ebooks", url="https://standardebooks.org/opds")],
    )
    app = ShelflineApp(config=config, library=repo)

    async with app.run_test():
        assert isinstance(app.screen, LibraryScreen)


@pytest.mark.asyncio
async def test_app_opens_catalog_screen_when_library_check_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = LibraryRepository(tmp_path / "state.db")
    repo.initialize()

    def fail_list_books() -> list[BookRecord]:
        raise OSError("database unavailable")

    monkeypatch.setattr(repo, "list_books", fail_list_books)
    config = AppConfig(
        library_path=tmp_path,
        catalogs=[CatalogConfig(name="Standard Ebooks", url="https://standardebooks.org/opds")],
    )
    app = ShelflineApp(config=config, library=repo)

    async with app.run_test():
        assert isinstance(app.screen, CatalogsScreen)


@pytest.mark.asyncio
async def test_catalog_screen_renders_saved_catalogs(tmp_path: Path) -> None:
    config = AppConfig(
        library_path=tmp_path,
        catalogs=[
            CatalogConfig(name="Standard Ebooks", url="https://standardebooks.org/opds"),
            CatalogConfig(
                name="Feedbooks",
                url="https://example.com/opds",
                auth={"username": "reader", "password": "secret"},
            ),
        ],
    )
    app = ShelflineApp(config=config)

    async with app.run_test():
        catalog_list = app.screen.query_one("#catalog-list")
        rows = list(app.screen.query("#catalog-list .catalog-row"))
        text = catalog_list.renderable

    assert isinstance(catalog_list, CatalogList)
    assert all(isinstance(row, CatalogRow) for row in rows)
    assert [row.id for row in rows] == ["catalog-row-0", "catalog-row-1"]
    assert rows[0].has_class("selected")
    assert not rows[1].has_class("selected")
    assert "Standard Ebooks" in str(text)
    assert "Feedbooks" in str(text)
    assert "https://standardebooks.org/opds" in str(text)
    assert NO_AUTH_LABEL.text in str(text)
    assert BASIC_AUTH_LABEL.text in str(text)


@pytest.mark.asyncio
async def test_catalog_screen_uses_bottom_action_area(tmp_path: Path) -> None:
    config = AppConfig(library_path=tmp_path, catalogs=[])
    app = ShelflineApp(config=config)

    async with app.run_test():
        action_area = app.screen.query_one("#catalog-actions")
        button = app.screen.query_one("#show-add-catalog")
        assert button.parent is action_area
        assert action_area.parent.id == "main-region"


@pytest.mark.asyncio
async def test_catalog_screen_adds_catalog_to_config_file(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    config = AppConfig(
        library_path=tmp_path / "books",
        catalogs=[],
        preferences={
            "reader": {"width": "wide"},
            "covers": {"display": "text"},
            "theme": "textual-dark",
        },
    )
    app = ShelflineApp(config=config, config_path=config_path)

    async with app.run_test():
        screen = app.screen
        assert isinstance(screen, CatalogsScreen)
        screen.query_one("#catalog-name").value = "Example"
        screen.query_one("#catalog-url").value = "https://example.test/opds"

        screen.add_catalog_from_inputs()

        assert app.config is not None
        assert app.config.catalogs[0].name == "Example"
        assert app.config.preferences.reader.width == "wide"
        assert app.config.preferences.covers.display == "text"
        assert app.config.preferences.extra == {"theme": "textual-dark"}
        assert "Example" in str(screen.query_one("#catalog-list").renderable)

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["catalogs"] == [{"name": "Example", "url": "https://example.test/opds"}]
    assert saved["preferences"]["reader"]["width"] == "wide"
    assert saved["preferences"]["covers"]["display"] == "text"
    assert saved["preferences"]["theme"] == "textual-dark"


def test_setup_screen_validates_library_path(tmp_path: Path) -> None:
    screen = SetupScreen()

    assert screen.validate_library_path(tmp_path) is None
    assert screen.validate_library_path(tmp_path / "missing") == "Library path must exist"


def test_setup_screen_rejects_blank_library_path() -> None:
    screen = SetupScreen()

    assert screen.validate_library_path("") == "Library path is required"
    assert screen.validate_library_path("   ") == "Library path is required"


@pytest.mark.asyncio
async def test_setup_screen_saves_library_path_and_opens_catalogs(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    library_path = tmp_path / "books"
    library_path.mkdir()
    app = ShelflineApp(config=None, config_path=config_path)

    async with app.run_test() as pilot:
        screen = app.screen
        assert isinstance(screen, SetupScreen)
        screen.query_one("#library-path").value = str(library_path)

        await screen.complete_setup()
        await pilot.pause()

        assert isinstance(app.screen, CatalogsScreen)
        assert app.config is not None
        assert app.config.library_path == library_path
        assert app.config.preferences.reader.width == "medium"
        assert app.workflow is not None
        assert app.library is app.workflow.library

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["library_path"] == str(library_path)


@pytest.mark.asyncio
async def test_catalog_screen_busy_indicator_for_outgoing_call(tmp_path: Path) -> None:
    config = AppConfig(library_path=tmp_path)
    app = ShelflineApp(config=config)

    async with app.run_test():
        screen = app.screen
        assert isinstance(screen, CatalogsScreen)

        screen.begin_outgoing_call("Loading catalog")
        assert "Loading catalog" in str(screen.query_one("#busy-indicator").renderable)
        assert "Loading catalog" in str(screen.query_one("#status-line").renderable)

        screen.finish_outgoing_call()
        assert "Ready" in str(screen.query_one("#status-line").renderable)
        assert str(screen.query_one("#busy-indicator").renderable) == ""


def test_download_progress_display_known_total() -> None:
    display = DownloadProgressDisplay()

    display.update_progress(DownloadProgress(bytes_received=25, total_bytes=100))

    assert "25%" in str(display.renderable)


def test_download_progress_display_unknown_total() -> None:
    display = DownloadProgressDisplay()

    display.update_progress(DownloadProgress(bytes_received=2048, total_bytes=None))

    rendered = str(display.renderable)
    assert "2048 bytes" in rendered
    assert "indeterminate" in rendered


def test_cover_display_falls_back_without_terminal_graphics() -> None:
    display = CoverDisplay(title="Example Book", authors=["Ada Lovelace"], image_path=None)

    rendered = str(display.renderable)

    assert "Example Book" in rendered
    assert "Ada Lovelace" in rendered


def test_cover_display_falls_back_when_terminal_graphics_requested(tmp_path: Path) -> None:
    image_path = tmp_path / "cover.jpg"
    image_path.write_bytes(b"not a real image")

    display = CoverDisplay(
        title="Example Book",
        authors=["Ada Lovelace"],
        image_path=image_path,
        terminal_graphics=True,
    )

    rendered = str(display.renderable)

    assert "Example Book" in rendered
    assert "Ada Lovelace" in rendered
    assert str(image_path) not in rendered


@pytest.mark.parametrize(
    ("renderer", "expected_class"),
    [
        ("auto", "Image"),
        ("tgp", "TGPImage"),
        ("sixel", "SixelImage"),
        ("halfcell", "HalfcellImage"),
        ("unicode", "UnicodeImage"),
    ],
)
def test_cover_display_uses_configured_textual_image_renderer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renderer: str,
    expected_class: str,
) -> None:
    pillow = pytest.importorskip("PIL.Image")
    image_path = tmp_path / "cover.png"
    pillow.new("RGB", (1, 1)).save(image_path)
    calls: list[tuple[str, str]] = []

    class FakeImage:
        _Renderable = object

        def __init__(self, path: str) -> None:
            calls.append((self.__class__.__name__, path))

        def add_class(self, _class_name: str) -> None:
            return None

    fake_module = types.ModuleType("textual_image.widget")
    for class_name in ["Image", "TGPImage", "SixelImage", "HalfcellImage", "UnicodeImage"]:
        setattr(fake_module, class_name, type(class_name, (FakeImage,), {}))
    fake_package = types.ModuleType("textual_image")
    fake_package.widget = fake_module
    monkeypatch.setitem(sys.modules, "textual_image", fake_package)
    monkeypatch.setitem(sys.modules, "textual_image.widget", fake_module)

    display = CoverDisplay(
        title="Renderer Book",
        authors=["Ada Lovelace"],
        image_path=image_path,
        terminal_graphics=True,
        display_mode="auto",
        renderer=renderer,
    )

    widget = display._image_widget()

    assert widget is not None
    assert calls == [(expected_class, str(image_path))]


def test_cover_display_rejects_excessive_pixel_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pillow = pytest.importorskip("PIL.Image")
    image_path = tmp_path / "cover.png"
    pillow.new("RGB", (2, 2)).save(image_path)
    monkeypatch.setattr("shelfline.tui.widgets.MAX_COVER_PIXELS", 3)
    calls: list[str] = []
    image_widgets = types.ModuleType("textual_image.widget")

    class FakeImage:
        def __init__(self, path: str) -> None:
            calls.append(path)

    for name in ("Image", "TGPImage", "SixelImage", "HalfcellImage", "UnicodeImage"):
        setattr(image_widgets, name, FakeImage)
    package = types.ModuleType("textual_image")
    package.widget = image_widgets
    monkeypatch.setitem(sys.modules, "textual_image", package)
    monkeypatch.setitem(sys.modules, "textual_image.widget", image_widgets)
    display = CoverDisplay(
        title="Cover", image_path=image_path, terminal_graphics=True, display_mode="auto"
    )
    assert display._image_widget() is None
    assert not calls
    monkeypatch.setattr("shelfline.tui.widgets.MAX_COVER_PIXELS", 4)
    assert display._image_widget() is not None
    assert calls == [str(image_path)]


@pytest.mark.parametrize("renderer", ["halfcell", "unicode"])
def test_cover_display_falls_back_for_flattening_renderers_without_pillow_support(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renderer: str,
) -> None:
    PILImage = pytest.importorskip("PIL.Image")
    image_path = tmp_path / "cover.png"
    PILImage.new("RGB", (1, 1), color="white").save(image_path)
    monkeypatch.delattr(PILImage.Image, "get_flattened_data", raising=False)
    calls: list[str] = []

    class FakeHalfcellRenderable:
        pass

    class FakeUnicodeRenderable:
        pass

    class FakeImage:
        _Renderable = object

        def __init__(self, _path: str) -> None:
            calls.append(self.__class__.__name__)

    fake_widget_module = types.ModuleType("textual_image.widget")
    fake_widget_module.Image = type("Image", (FakeImage,), {})
    fake_widget_module.TGPImage = type("TGPImage", (FakeImage,), {})
    fake_widget_module.SixelImage = type("SixelImage", (FakeImage,), {})
    fake_widget_module.HalfcellImage = type(
        "HalfcellImage",
        (FakeImage,),
        {"_Renderable": FakeHalfcellRenderable},
    )
    fake_widget_module.UnicodeImage = type(
        "UnicodeImage",
        (FakeImage,),
        {"_Renderable": FakeUnicodeRenderable},
    )
    monkeypatch.setitem(sys.modules, "textual_image.widget", fake_widget_module)

    fake_halfcell_module = types.ModuleType("textual_image.renderable.halfcell")
    fake_halfcell_module.Image = FakeHalfcellRenderable
    monkeypatch.setitem(sys.modules, "textual_image.renderable.halfcell", fake_halfcell_module)
    fake_unicode_module = types.ModuleType("textual_image.renderable.unicode")
    fake_unicode_module.Image = FakeUnicodeRenderable
    monkeypatch.setitem(sys.modules, "textual_image.renderable.unicode", fake_unicode_module)

    display = CoverDisplay(
        title="Flattening Renderer Book",
        authors=["Ada Lovelace"],
        image_path=image_path,
        terminal_graphics=True,
        display_mode="auto",
        renderer=renderer,
    )

    assert display._image_widget() is None
    assert calls == []
    assert "Flattening Renderer Book" in str(display.renderable)


def test_cover_display_auto_falls_back_when_selected_renderer_requires_missing_pillow_support(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    PILImage = pytest.importorskip("PIL.Image")
    image_path = tmp_path / "cover.png"
    PILImage.new("RGB", (1, 1), color="white").save(image_path)
    monkeypatch.delattr(PILImage.Image, "get_flattened_data", raising=False)
    calls: list[str] = []

    class FakeHalfcellRenderable:
        pass

    class FakeAutoImage:
        _Renderable = FakeHalfcellRenderable

        def __init__(self, _path: str) -> None:
            calls.append("Image")

    fake_widget_module = types.ModuleType("textual_image.widget")
    fake_widget_module.Image = FakeAutoImage
    fake_widget_module.TGPImage = type("TGPImage", (), {"_Renderable": object})
    fake_widget_module.SixelImage = type("SixelImage", (), {"_Renderable": object})
    fake_widget_module.HalfcellImage = type("HalfcellImage", (), {"_Renderable": FakeHalfcellRenderable})
    fake_widget_module.UnicodeImage = type("UnicodeImage", (), {"_Renderable": object})
    monkeypatch.setitem(sys.modules, "textual_image.widget", fake_widget_module)

    fake_halfcell_module = types.ModuleType("textual_image.renderable.halfcell")
    fake_halfcell_module.Image = FakeHalfcellRenderable
    monkeypatch.setitem(sys.modules, "textual_image.renderable.halfcell", fake_halfcell_module)

    display = CoverDisplay(
        title="Auto Renderer Book",
        authors=["Ada Lovelace"],
        image_path=image_path,
        terminal_graphics=True,
        display_mode="auto",
        renderer="auto",
    )

    assert display._image_widget() is None
    assert calls == []
    assert "Auto Renderer Book" in str(display.renderable)


def test_cover_display_text_renderer_does_not_import_textual_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_path = tmp_path / "cover.jpg"
    image_path.write_bytes(b"fake image")
    monkeypatch.delitem(sys.modules, "textual_image.widget", raising=False)

    display = CoverDisplay(
        title="Text Renderer Book",
        authors=["Ada Lovelace"],
        image_path=image_path,
        terminal_graphics=True,
        display_mode="auto",
        renderer="text",
    )

    assert display._image_widget() is None
    assert "textual_image.widget" not in sys.modules


def test_cover_display_update_cover_updates_renderer(tmp_path: Path) -> None:
    image_path = tmp_path / "cover.jpg"
    image_path.write_bytes(b"fake image")
    display = CoverDisplay(
        title="Renderer Book",
        authors=["Ada Lovelace"],
        image_path=image_path,
        terminal_graphics=True,
        display_mode="auto",
        renderer="auto",
    )

    display.update_cover(
        title="Renderer Book",
        authors=["Ada Lovelace"],
        image_path=image_path,
        display_mode="auto",
        renderer="sixel",
        media_type="application/epub+zip",
        source="Example",
        cache_status="cached",
    )

    assert display.renderer == "sixel"


@pytest.mark.asyncio
async def test_cover_display_auto_mode_does_not_expose_image_path_when_rendering_fails(
    tmp_path: Path,
) -> None:
    image_path = tmp_path / "cover.jpg"
    image_path.write_bytes(b"not a real image")

    app = ShelflineApp()

    async with app.run_test():
        display = CoverDisplay(
            title="Dune",
            authors=["Frank Herbert"],
            image_path=image_path,
            terminal_graphics=True,
            display_mode="auto",
            cache_status="cached",
        )
        await app.mount(display)
        fallback = display.query_one(".cover-fallback")

    rendered = str(fallback.render())
    assert "Dune" in rendered
    assert str(image_path) not in rendered


@pytest.mark.asyncio
async def test_cover_display_refreshes_mounted_fallback_text() -> None:
    app = ShelflineApp()

    async with app.run_test():
        display = CoverDisplay(
            title="First Book",
            authors=["Ada Lovelace"],
            image_path=None,
            display_mode="text",
        )
        await app.mount(display)
        fallback = display.query_one(".cover-fallback")

        display.update_cover(
            title="Second Book",
            authors=["Mary Shelley"],
            image_path=None,
            display_mode="text",
            media_type="application/pdf",
            source="Example",
            cache_status=None,
        )

        rendered = str(fallback.render())

    assert "Second Book" in rendered
    assert "Mary Shelley" in rendered
    assert "application/pdf" in rendered
    assert "First Book" not in rendered
    assert "Ada Lovelace" not in rendered


@pytest.mark.asyncio
async def test_cover_display_can_suppress_mounted_fallback_metadata() -> None:
    app = ShelflineApp()

    async with app.run_test():
        normal_display = CoverDisplay(
            title="Normal Book",
            authors=["Ada Lovelace"],
            image_path=None,
        )
        compact_display = CoverDisplay(
            title="Compact Book",
            authors=["Mary Shelley"],
            image_path=None,
            show_fallback=False,
        )
        await app.mount(normal_display)
        await app.mount(compact_display)

        normal_fallbacks = list(normal_display.query(".cover-fallback"))
        compact_fallbacks = list(compact_display.query(".cover-fallback"))
        compact_rendered = str(compact_display.render())

    assert len(normal_fallbacks) == 1
    assert compact_fallbacks == []
    assert "Compact Book" not in compact_rendered
    assert "Mary Shelley" not in compact_rendered


def test_cover_display_text_mode_shows_polished_metadata(tmp_path: Path) -> None:
    image_path = tmp_path / "cover.jpg"
    image_path.write_bytes(b"not a real image")

    display = CoverDisplay(
        title="Polished Book",
        authors=["Ada Lovelace", "Mary Shelley"],
        image_path=image_path,
        display_mode="text",
        media_type="application/epub+zip",
        source="Standard Ebooks",
        cache_status="cached",
    )

    rendered = str(display.renderable)

    assert "Polished Book" in rendered
    assert "Ada Lovelace, Mary Shelley" in rendered
    assert "application/epub+zip" in rendered
    assert "Standard Ebooks" in rendered
    assert "Cover cached" in rendered
    assert str(image_path) not in rendered


def test_cover_display_reports_cached_status_when_cached_path_is_known(tmp_path: Path) -> None:
    image_path = tmp_path / "missing-cover.jpg"

    display = CoverDisplay(
        title="Cached Book",
        authors=["Ada Lovelace"],
        image_path=image_path,
        cache_status="cached",
    )

    rendered = str(display.renderable)

    assert "Cover cached" in rendered
    assert "Cover unavailable" not in rendered


def test_cover_display_reports_cached_status_when_image_path_exists(tmp_path: Path) -> None:
    image_path = tmp_path / "cover.jpg"
    image_path.write_bytes(b"not a real image")

    display = CoverDisplay(
        title="Existing Cover Book",
        authors=["Ada Lovelace"],
        image_path=image_path,
    )

    rendered = str(display.renderable)

    assert "Cover cached" in rendered
    assert "Cover unavailable" not in rendered


def test_cover_display_reports_available_status_when_remote_cover_is_known() -> None:
    display = CoverDisplay(
        title="Remote Cover Book",
        authors=["Ada Lovelace"],
        cover_url="https://example.test/covers/remote.jpg",
    )

    rendered = str(display.renderable)

    assert "Cover available" in rendered
    assert "Cover unavailable" not in rendered


def test_cover_display_off_mode_hides_cover_block(tmp_path: Path) -> None:
    image_path = tmp_path / "cover.jpg"
    image_path.write_bytes(b"not a real image")

    display = CoverDisplay(
        title="Hidden Book",
        authors=["Ada Lovelace"],
        image_path=image_path,
        display_mode="off",
        media_type="application/epub+zip",
        source="Standard Ebooks",
        cache_status="cached",
    )

    assert str(display.renderable) == ""
