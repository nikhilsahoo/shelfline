from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar
from urllib.parse import urlparse

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Header, Input, Static

from shelfline.catalog.models import AcquisitionLink, CatalogEntry, CatalogFeed
from shelfline.config import AppConfig, AppPreferences, CatalogConfig, ReaderPreferences
from shelfline.downloads import DownloadProgress
from shelfline.library import BookRecord, LibraryRepository, LibrarySearch
from shelfline.network import NetworkApprovalRequired, NetworkPolicyError, origin
from shelfline.reader import EpubPreview, ReaderError, extract_epub_preview
from shelfline.services import CatalogWorkflow
from shelfline.tui.layout import AppShell, KeyHintFooter, replace_region
from shelfline.tui.reader import EpubReaderScreen
from shelfline.tui.theme import BASIC_AUTH_LABEL, NO_AUTH_LABEL
from shelfline.tui.widgets import (
    BusyIndicator,
    CoverDisplay,
    CatalogEntryDetailView,
    CatalogList,
    EntryDetailView,
    FeedEntryList,
    LibraryBookList,
    LibraryDetailView,
    DownloadProgressDisplay,
    StatusLine,
)

T = TypeVar("T")


class NetworkConfirmation(ModalScreen[bool]):
    BINDINGS = [("y", "approve", "Approve"), ("n", "deny", "Deny"), ("escape", "deny", "Deny")]
    DEFAULT_CSS = """
    NetworkConfirmation {
        align: center middle;
        background: $background 70%;
    }
    NetworkConfirmation #network-confirmation {
        width: 80%;
        height: auto;
        padding: 1 2;
        background: $surface;
        border: solid $primary;
    }
    """

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Container(id="network-confirmation"):
            yield Static(self.message, markup=False)
            yield Button("Approve", id="network-approve")
            yield Button("Deny", id="network-deny")

    def action_approve(self) -> None:
        self.dismiss(True)

    def action_deny(self) -> None:
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "network-approve")


async def _confirm_network(screen: Screen, message: str) -> bool:
    result: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

    def completed(approved: bool | None) -> None:
        if not result.done():
            result.set_result(approved is True)

    await screen.app.push_screen(NetworkConfirmation(message), callback=completed)
    return await result


async def _with_network_approval(
    screen: Screen, workflow: CatalogWorkflow, action: Callable[[], Awaitable[T]]
) -> T:
    for _ in range(11):
        try:
            return await action()
        except NetworkApprovalRequired as exc:
            warning = (
                "\nWarning: credentials will be sent over unencrypted HTTP."
                if exc.operation == "http-auth" else ""
            )
            approved = await _confirm_network(
                screen,
                f"Allow {exc.operation} for catalog {exc.source} to {exc.target}?\n"
                f"This permission is saved until revoked.{warning}\nPress y or n.",
            )
            if not approved:
                raise NetworkPolicyError("Network access denied") from exc
            workflow.library.trust_origin(exc.source, exc.target, exc.operation)
    raise NetworkPolicyError("Too many approval requests")


class CatalogForm(Container):
    def __init__(self) -> None:
        super().__init__(id="catalog-form")

    def compose(self) -> ComposeResult:
        yield Input(placeholder="Catalog name", id="catalog-name")
        yield Input(placeholder="OPDS URL", id="catalog-url")
        yield Input(placeholder="Basic Auth username", id="catalog-username")
        yield Input(placeholder="Basic Auth password", password=True, id="catalog-password")
        yield Button("Add catalog", id="add-catalog")
        yield Button("Cancel", id="cancel-add-catalog")


def _catalog_form() -> CatalogForm:
    return CatalogForm()


class CatalogActions(Container):
    def __init__(self) -> None:
        super().__init__(id="catalog-actions")

    def compose(self) -> ComposeResult:
        yield Button("New catalog", id="show-add-catalog")


class SetupScreen(Screen[None]):
    KEY_HINT = "Keys: tab focus | enter save | q quit"

    def compose(self) -> ComposeResult:
        yield Header()
        yield StatusLine("Library path", id="setup-title")
        yield Input(placeholder="Library path", id="library-path")
        yield Button("Save", id="save-library")
        yield StatusLine("Ready", id="status-line")
        yield KeyHintFooter(self.KEY_HINT)

    def validate_library_path(self, path: str | Path) -> str | None:
        if isinstance(path, str) and not path.strip():
            return "Library path is required"

        library_path = Path(path).expanduser()
        if not library_path.exists():
            return "Library path must exist"
        if not library_path.is_dir():
            return "Library path must be a directory"
        return None

    async def complete_setup(self) -> None:
        path_input = self.query_one("#library-path", Input)
        library_path = Path(path_input.value).expanduser()
        error = self.validate_library_path(path_input.value)
        if error is not None:
            self.query_one("#status-line", StatusLine).set_message(error)
            return
        await self.app.complete_setup(library_path)  # type: ignore[attr-defined]

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save-library":
            await self.complete_setup()


class CatalogsScreen(Screen[None]):
    KEY_HINT = "Keys: enter open | j/k select | a add | u revoke trust | l library"
    BINDINGS = [
        Binding("enter", "open_selected", "Open", priority=True),
        Binding("a", "toggle_add_catalog", "Add Catalog", priority=True),
        Binding("j", "cursor_down", "Down", priority=True),
        Binding("down", "cursor_down", "Down", priority=True),
        Binding("k", "cursor_up", "Up", priority=True),
        Binding("up", "cursor_up", "Up", priority=True),
        Binding("u", "revoke_trust", "Revoke trust"),
    ]

    def __init__(
        self,
        config: AppConfig,
        *,
        workflow: CatalogWorkflow | None = None,
        show_add_form: bool = False,
        **kwargs: object,
    ) -> None:
        super().__init__(**kwargs)
        self.config = config
        self.workflow = workflow
        self.show_add_form = show_add_form
        self.selected_index = 0

    def compose(self) -> ComposeResult:
        yield AppShell(area="Catalogs", key_hints=self.KEY_HINT)

    def on_mount(self) -> None:
        replace_region(
            self.query_one("#main-region"),
            CatalogList(self.config.catalogs, selected_index=self.selected_index),
            BusyIndicator(id="busy-indicator"),
            _catalog_form(),
            CatalogActions(),
        )
        replace_region(
            self.query_one("#detail-region"),
            StatusLine(self._selected_catalog_detail(), id="status-line"),
        )
        self.query_one("#catalog-form", Container).display = self.show_add_form
        self.app.set_focus(None)
        self.call_after_refresh(lambda: self.app.set_focus(None))

    def begin_outgoing_call(self, message: str) -> None:
        self.query_one("#busy-indicator", BusyIndicator).start(message)
        self.query_one("#status-line", StatusLine).set_message(message)

    def finish_outgoing_call(self, message: str = "Ready") -> None:
        self.query_one("#busy-indicator", BusyIndicator).stop()
        self.query_one("#status-line", StatusLine).set_message(message)

    async def open_catalog(self, index: int = 0) -> None:
        if self.workflow is None:
            self.finish_outgoing_call("Catalog workflow is not available")
            return
        if index < 0 or index >= len(self.config.catalogs):
            self.finish_outgoing_call("Catalog is not available")
            return

        self.selected_index = index
        catalog = self.config.catalogs[index]
        try:
            feed = await _with_network_approval(
                self, self.workflow, lambda: self.workflow.fetch_catalog(
                    catalog,
                    on_status=lambda message: self.begin_outgoing_call(message),
                )
            )
        except Exception as exc:
            self.finish_outgoing_call(f"Catalog failed: {_error_message(exc)}")
            return
        self.finish_outgoing_call("Catalog loaded")
        await self.app.push_screen(FeedScreen(feed, catalog=catalog, workflow=self.workflow))

    async def action_open_selected(self) -> None:
        await self.open_catalog(self.selected_index)

    async def action_revoke_trust(self) -> None:
        if self.workflow is None or not self.config.catalogs:
            self.finish_outgoing_call("No catalog selected")
            return
        try:
            source = origin(self.config.catalogs[self.selected_index].url)
            if await _confirm_network(self, f"Revoke all saved external permissions for {source}?"):
                count = self.workflow.library.revoke_origins(source)
                self.finish_outgoing_call(f"Revoked {count} permissions")
        except Exception as exc:
            self.finish_outgoing_call(f"Could not revoke trust: {_error_message(exc)}")

    def action_cursor_down(self) -> None:
        self._move_selection(1)

    def action_cursor_up(self) -> None:
        self._move_selection(-1)

    def _move_selection(self, delta: int) -> None:
        if not self.config.catalogs:
            return
        self.selected_index = max(0, min(len(self.config.catalogs) - 1, self.selected_index + delta))
        self.query_one("#catalog-list", CatalogList).set_selected_index(self.selected_index)
        self.query_one("#status-line", StatusLine).set_message(self._selected_catalog_detail())

    def add_catalog_from_inputs(self) -> None:
        name = self.query_one("#catalog-name", Input).value.strip()
        url = self.query_one("#catalog-url", Input).value.strip()
        username = self.query_one("#catalog-username", Input).value
        password = self.query_one("#catalog-password", Input).value
        error = self._validate_catalog_input(name, url)
        if error is not None:
            self.query_one("#status-line", StatusLine).set_message(error)
            return

        auth = None
        if username or password:
            if not username or not password:
                self.query_one("#status-line", StatusLine).set_message(
                    "Basic Auth requires both username and password"
                )
                return
            auth = {"username": username, "password": password}

        catalog = CatalogConfig(name=name, url=url, auth=auth)
        self.app.add_catalog(catalog)  # type: ignore[attr-defined]
        if getattr(self.app, "config", None) is not None:
            self.config = self.app.config  # type: ignore[assignment]
        self.selected_index = len(self.config.catalogs) - 1
        self.query_one("#catalog-list", CatalogList).set_catalogs(
            self.config.catalogs,
            self.selected_index,
        )
        self.query_one("#status-line", StatusLine).set_message(
            self._selected_catalog_detail("Catalog added")
        )
        self.query_one("#catalog-name", Input).value = ""
        self.query_one("#catalog-url", Input).value = ""
        self.query_one("#catalog-username", Input).value = ""
        self.query_one("#catalog-password", Input).value = ""
        self.query_one("#catalog-form", Container).display = False

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "show-add-catalog":
            self.action_toggle_add_catalog()
            return
        if event.button.id == "add-catalog":
            self.add_catalog_from_inputs()
            return
        if event.button.id == "cancel-add-catalog":
            self.dismiss_add_catalog_form()

    def dismiss_add_catalog_form(self) -> None:
        self.query_one("#catalog-form", Container).display = False
        self.query_one("#status-line", StatusLine).set_message(
            self._selected_catalog_detail("Add catalog form hidden")
        )

    def action_toggle_add_catalog(self) -> None:
        form = self.query_one("#catalog-form", Container)
        form.display = not form.display
        self.query_one("#status-line", StatusLine).set_message(
            self._selected_catalog_detail(
                "Add catalog form shown" if form.display else "Add catalog form hidden"
            )
        )

    def _validate_catalog_input(self, name: str, url: str) -> str | None:
        if not name:
            return "Catalog name is required"
        if any(catalog.name == name for catalog in self.config.catalogs):
            return f"Duplicate catalog name: {name}"
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return "Catalog URL must be http or https"
        return None

    def _catalog_text(self) -> str:
        return CatalogList.render_text(self.config.catalogs, self.selected_index)

    def _selected_catalog_detail(self, hint: str = "Press Enter to open") -> str:
        if not self.config.catalogs:
            empty_hint = hint if hint != "Press Enter to open" else "Press a to add a catalog"
            return f"No catalog selected\n{empty_hint}"
        catalog = self.config.catalogs[self.selected_index]
        auth_status = (
            f"{BASIC_AUTH_LABEL.text} configured"
            if catalog.auth
            else f"{NO_AUTH_LABEL.text} configured"
        )
        return (
            f"{catalog.name}\n"
            f"{catalog.url}\n"
            f"{auth_status}\n"
            f"{hint}"
        )


class FeedScreen(Screen[None]):
    KEY_HINT = "Keys: enter open | d download | v cover | j/k select | b back | c catalogs | l library"
    BINDINGS = [
        ("enter", "open_selected", "Open"),
        ("d", "download_selected", "Download"),
        ("v", "approve_cover", "Load external cover"),
        ("b", "go_back", "Back"),
        ("j", "cursor_down", "Down"),
        ("down", "cursor_down", "Down"),
        ("k", "cursor_up", "Up"),
        ("up", "cursor_up", "Up"),
    ]

    def __init__(
        self,
        feed: CatalogFeed,
        *,
        catalog: CatalogConfig | None = None,
        workflow: CatalogWorkflow | None = None,
        breadcrumbs: list[str] | None = None,
        **kwargs: object,
    ) -> None:
        super().__init__(**kwargs)
        self.feed = feed
        self.catalog = catalog
        self.workflow = workflow
        self.breadcrumbs = list(breadcrumbs) if breadcrumbs is not None else ["Catalog", feed.title]
        self.selected_index = 0

    def compose(self) -> ComposeResult:
        yield AppShell(area="Catalog", key_hints=self.KEY_HINT)

    def on_mount(self) -> None:
        replace_region(
            self.query_one("#main-region"),
            FeedEntryList(
                breadcrumbs=self.breadcrumbs,
                source_url=self.feed.source_url,
                updated=self.feed.updated,
                entries=self.feed.entries,
                selected_index=self.selected_index,
            ),
            BusyIndicator(id="busy-indicator"),
        )
        replace_region(
            self.query_one("#detail-region"),
            self._detail_view(),
            StatusLine("Ready", id="status-line"),
        )
        self._start_selected_cover_fetch()

    def begin_fetch(self, message: str = "Fetching feed") -> None:
        self._begin_outgoing_call(message)

    def begin_refresh(self, message: str = "Refreshing feed") -> None:
        self._begin_outgoing_call(message)

    def begin_navigation(self, message: str = "Opening catalog link") -> None:
        self._begin_outgoing_call(message)

    def finish_outgoing_call(self, message: str = "Ready") -> None:
        self.query_one("#busy-indicator", BusyIndicator).stop()
        self.query_one("#status-line", StatusLine).set_message(message)

    async def open_entry(self, index: int = 0) -> None:
        if index < 0 or index >= len(self.feed.entries):
            self.finish_outgoing_call("Entry is not available")
            return
        entry = self._select_entry(index)
        if entry.navigation_url is not None:
            if self.workflow is None or self.catalog is None:
                self.finish_outgoing_call("Catalog workflow is not available")
                return
            try:
                feed = await _with_network_approval(
                    self, self.workflow, lambda: self.workflow.fetch_catalog(
                        self.catalog,
                        url=entry.navigation_url,
                        on_status=lambda message: self._begin_outgoing_call(message),
                    )
                )
            except Exception as exc:
                self.finish_outgoing_call(f"Catalog navigation failed: {_error_message(exc)}")
                return
            self.finish_outgoing_call("Catalog loaded")
            await self.app.push_screen(
                FeedScreen(
                    feed,
                    catalog=self.catalog,
                    workflow=self.workflow,
                    breadcrumbs=[*self.breadcrumbs, feed.title],
                )
            )
            return

        self.finish_outgoing_call("Use d to download this book")

    async def action_open_selected(self) -> None:
        await self.open_entry(self.selected_index)

    async def download_selected_entry(self) -> None:
        if self.workflow is None or self.catalog is None:
            self.finish_outgoing_call("Download workflow is not available")
            return
        entry = self.selected_entry
        link = self._selected_download_link()
        if entry is None or link is None:
            self.finish_outgoing_call("Selected entry has no downloads")
            return

        status_screen = DownloadStatusScreen(status="Starting download...")
        await self.app.push_screen(status_screen)
        try:
            await _with_network_approval(
                self, self.workflow, lambda: self.workflow.download_acquisition(
                    self.catalog,
                    entry,
                    link=link,
                    on_status=status_screen.set_status,
                    on_progress=lambda progress: status_screen.update_progress(progress),
                )
            )
        except Exception as exc:
            status_screen.set_status(f"Download failed: {_error_message(exc)}")
            return
        status_screen.set_status("Download complete")

    async def action_download_selected(self) -> None:
        await self.download_selected_entry()

    def action_go_back(self) -> None:
        if len(self.app.screen_stack) <= 1:
            self.finish_outgoing_call("No parent feed")
            return
        self.app.pop_screen()

    def action_cursor_down(self) -> None:
        self._move_selection(1)

    def action_cursor_up(self) -> None:
        self._move_selection(-1)

    def _move_selection(self, delta: int) -> None:
        if not self.feed.entries:
            return
        self._select_entry(max(0, min(len(self.feed.entries) - 1, self.selected_index + delta)))

    def _select_entry(self, index: int) -> CatalogEntry:
        if index == self.selected_index:
            return self.feed.entries[self.selected_index]
        self.selected_index = index
        self.query_one("#feed-body", FeedEntryList).set_selected_index(self.selected_index)
        self._refresh_detail()
        entry = self.feed.entries[self.selected_index]
        self.query_one("#status-line", StatusLine).set_message(f"Selected {entry.title}")
        self._start_selected_cover_fetch()
        return entry

    @property
    def selected_entry(self) -> CatalogEntry | None:
        if not self.feed.entries:
            return None
        index = min(self.selected_index, len(self.feed.entries) - 1)
        return self.feed.entries[index]

    def _selected_download_link(self) -> AcquisitionLink | None:
        entry = self.selected_entry
        if entry is None:
            return None
        return entry.best_epub_link() or (
            entry.acquisition_links[0] if entry.acquisition_links else None
        )

    def _detail_view(self) -> CatalogEntryDetailView:
        return CatalogEntryDetailView(
            self.selected_entry,
            terminal_graphics=_cover_terminal_graphics(getattr(self.app, "config", None)),
            display_mode=_cover_display_mode(getattr(self.app, "config", None)),
            renderer=_cover_renderer(getattr(self.app, "config", None)),
            source=self.catalog.name if self.catalog is not None else None,
        )

    def _refresh_detail(self) -> None:
        detail = self.query_one("#catalog-entry-detail", CatalogEntryDetailView)
        detail.set_entry(
            self.selected_entry,
            cover_path=None,
            cover_status=None,
            terminal_graphics=_cover_terminal_graphics(getattr(self.app, "config", None)),
            display_mode=_cover_display_mode(getattr(self.app, "config", None)),
            renderer=_cover_renderer(getattr(self.app, "config", None)),
            source=self.catalog.name if self.catalog is not None else None,
        )

    def _selected_entry_cover_url(self) -> str | None:
        entry = self.selected_entry
        if entry is None or entry.navigation_url is not None:
            return None
        return entry.cover_image_url or entry.thumbnail_url

    def _start_selected_cover_fetch(self) -> None:
        if self.workflow is None or self.catalog is None:
            return
        if self._selected_entry_cover_url() is None:
            return
        if _cover_display_mode(getattr(self.app, "config", None)) == "off":
            return
        self.run_worker(
            self._cache_selected_cover(self.selected_index),
            name="feed-cover",
            exclusive=True,
        )

    async def action_approve_cover(self) -> None:
        await self._cache_selected_cover(self.selected_index, interactive=True)

    async def _cache_selected_cover(self, index: int, interactive: bool = False) -> None:
        if self.workflow is None or self.catalog is None:
            return
        if index < 0 or index >= len(self.feed.entries):
            return

        entry = self.feed.entries[index]
        if entry.navigation_url is not None:
            return
        if entry.cover_image_url is None and entry.thumbnail_url is None:
            return

        try:
            if interactive:
                cover_path = await _with_network_approval(
                    self, self.workflow,
                    lambda: self.workflow.cache_catalog_entry_cover(self.catalog, entry),
                )
            else:
                cover_path = await self.workflow.cache_catalog_entry_cover(self.catalog, entry)
        except Exception:
            if interactive:
                self.finish_outgoing_call("Cover not loaded")
            return
        if cover_path is None or not self.is_mounted:
            return
        if index != self.selected_index or self.selected_entry is not entry:
            return

        detail = self.query_one("#catalog-entry-detail", CatalogEntryDetailView)
        terminal_graphics = _cover_terminal_graphics(getattr(self.app, "config", None))
        display_mode = _cover_display_mode(getattr(self.app, "config", None))
        renderer = _cover_renderer(getattr(self.app, "config", None))
        source = self.catalog.name if self.catalog is not None else None

        def apply_cover() -> None:
            if not self.is_mounted:
                return
            if index != self.selected_index or self.selected_entry is not entry:
                return
            detail.update_cover(
                entry,
                cover_path=cover_path,
                cover_status="cached",
                terminal_graphics=terminal_graphics,
                display_mode=display_mode,
                renderer=renderer,
                source=source,
            )

        apply_cover()
        self.call_after_refresh(apply_cover)

    def _begin_outgoing_call(self, message: str) -> None:
        self.query_one("#busy-indicator", BusyIndicator).start(message)
        self.query_one("#status-line", StatusLine).set_message(message)

    def _feed_text(self) -> str:
        return FeedEntryList.render_text(
            self.breadcrumbs,
            self.feed.source_url,
            self.feed.updated,
            self.feed.entries,
            self.selected_index,
        )


class EntryScreen(Screen[None]):
    KEY_HINT = "Keys: d download | j/k select | b back | c catalogs | l library"
    BINDINGS = [
        ("d", "download_selected", "Download"),
        ("b", "go_back", "Back"),
        ("j", "cursor_down", "Down"),
        ("down", "cursor_down", "Down"),
        ("k", "cursor_up", "Up"),
        ("up", "cursor_up", "Up"),
    ]

    def __init__(
        self,
        entry: CatalogEntry,
        *,
        catalog: CatalogConfig | None = None,
        workflow: CatalogWorkflow | None = None,
        **kwargs: object,
    ) -> None:
        super().__init__(**kwargs)
        self.entry = entry
        self.catalog = catalog
        self.workflow = workflow
        self.selected_index = 0

    def compose(self) -> ComposeResult:
        yield Header()
        yield self._cover_display()
        yield EntryDetailView(self.entry, selected_index=self.selected_index)
        yield BusyIndicator(id="busy-indicator")
        yield StatusLine("Ready", id="status-line")
        yield KeyHintFooter(self.KEY_HINT)

    def on_mount(self) -> None:
        return None

    def begin_download(self, message: str = "Starting download") -> None:
        self.query_one("#busy-indicator", BusyIndicator).start(message)
        self.query_one("#status-line", StatusLine).set_message(message)

    def finish_download(self, message: str = "Ready") -> None:
        self.query_one("#busy-indicator", BusyIndicator).stop()
        self.query_one("#status-line", StatusLine).set_message(message)

    async def download_acquisition(self, index: int = 0) -> None:
        if self.workflow is None or self.catalog is None:
            self.finish_download("Download workflow is not available")
            return
        if index < 0 or index >= len(self.entry.acquisition_links):
            self.finish_download("Acquisition is not available")
            return

        status_screen = DownloadStatusScreen(status="Starting download...")
        await self.app.push_screen(status_screen)
        self.selected_index = index
        try:
            await _with_network_approval(
                self, self.workflow, lambda: self.workflow.download_acquisition(
                    self.catalog,
                    self.entry,
                    link=self.entry.acquisition_links[index],
                    on_status=status_screen.set_status,
                    on_progress=lambda progress: status_screen.update_progress(progress),
                )
            )
        except Exception as exc:
            status_screen.set_status(f"Download failed: {_error_message(exc)}")
            return
        status_screen.set_status("Download complete")

    async def action_download_selected(self) -> None:
        await self.download_acquisition(self.selected_index)

    def action_go_back(self) -> None:
        self.app.pop_screen()

    def action_cursor_down(self) -> None:
        self._move_selection(1)

    def action_cursor_up(self) -> None:
        self._move_selection(-1)

    def _move_selection(self, delta: int) -> None:
        if not self.entry.acquisition_links:
            return
        self.selected_index = max(0, min(len(self.entry.acquisition_links) - 1, self.selected_index + delta))
        self.query_one("#entry-body", EntryDetailView).set_selected_index(self.selected_index)
        self._update_cover_display()
        link = self.entry.acquisition_links[self.selected_index]
        label = link.title or link.media_type
        self.query_one("#status-line", StatusLine).set_message(f"Selected {label}")

    def _entry_text(self) -> str:
        return EntryDetailView.render_text(self.entry, self.selected_index)

    def _cover_display(self) -> CoverDisplay:
        return CoverDisplay(
            title=self.entry.title,
            authors=self.entry.authors,
            image_path=None,
            terminal_graphics=_cover_terminal_graphics(getattr(self.app, "config", None)),
            display_mode=_cover_display_mode(getattr(self.app, "config", None)),
            renderer=_cover_renderer(getattr(self.app, "config", None)),
            media_type=self._selected_media_type(),
            source=self.catalog.name if self.catalog is not None else None,
            cache_status=None,
            cover_url=self._entry_cover_url(),
            id="cover-display",
        )

    def _update_cover_display(self) -> None:
        cover = self.query_one("#cover-display", CoverDisplay)
        cover.update_cover(
            title=self.entry.title,
            authors=self.entry.authors,
            image_path=None,
            terminal_graphics=_cover_terminal_graphics(getattr(self.app, "config", None)),
            display_mode=_cover_display_mode(getattr(self.app, "config", None)),
            renderer=_cover_renderer(getattr(self.app, "config", None)),
            media_type=self._selected_media_type(),
            source=self.catalog.name if self.catalog is not None else None,
            cache_status=None,
            cover_url=self._entry_cover_url(),
        )

    def _selected_media_type(self) -> str | None:
        if not self.entry.acquisition_links:
            return None
        index = min(self.selected_index, len(self.entry.acquisition_links) - 1)
        return self.entry.acquisition_links[index].media_type

    def _entry_cover_url(self) -> str | None:
        return self.entry.cover_image_url or self.entry.thumbnail_url

    def _start_cover_fetch(self) -> None:
        if self.workflow is None or self.catalog is None:
            return
        if self._entry_cover_url() is None:
            return
        if _cover_display_mode(getattr(self.app, "config", None)) == "off":
            return
        self.run_worker(self._cache_entry_cover(), name="entry-cover", exclusive=True)

    async def _cache_entry_cover(self) -> None:
        if self.workflow is None or self.catalog is None:
            return
        try:
            cover_path = await self.workflow.cache_catalog_entry_cover(self.catalog, self.entry)
        except Exception:
            return
        if cover_path is None or not self.is_mounted:
            return
        cover = self.query_one("#cover-display", CoverDisplay)
        cover.update_cover(
            title=self.entry.title,
            authors=self.entry.authors,
            image_path=cover_path,
            terminal_graphics=_cover_terminal_graphics(getattr(self.app, "config", None)),
            display_mode=_cover_display_mode(getattr(self.app, "config", None)),
            renderer=_cover_renderer(getattr(self.app, "config", None)),
            media_type=self._selected_media_type(),
            source=self.catalog.name if self.catalog is not None else None,
            cache_status="cached",
            cover_url=self._entry_cover_url(),
        )


class DownloadStatusScreen(Screen[None]):
    KEY_HINT = "Keys: b back | l library | c catalogs"
    BINDINGS = [
        ("b", "go_back", "Back"),
    ]

    def __init__(
        self,
        progress: DownloadProgress | None = None,
        *,
        status: str = "No download active",
        **kwargs: object,
    ) -> None:
        super().__init__(**kwargs)
        self.progress = progress
        self.status = status

    def compose(self) -> ComposeResult:
        yield Header()
        yield DownloadProgressDisplay(self.progress, id="download-progress")
        yield StatusLine(self.status, id="download-status")
        yield StatusLine("Ready", id="status-line")
        yield KeyHintFooter(self.KEY_HINT)

    def update_progress(self, progress: DownloadProgress, status: str | None = None) -> None:
        self.progress = progress
        if self.is_mounted:
            self.query_one("#download-progress", DownloadProgressDisplay).update_progress(progress)
        if status is not None:
            self.set_status(status)

    def set_status(self, status: str) -> None:
        self.status = status
        if self.is_mounted:
            self.query_one("#download-status", StatusLine).set_message(status)

    def action_go_back(self) -> None:
        if len(self.app.screen_stack) > 1:
            self.app.pop_screen()


class LibraryScreen(Screen[None]):
    KEY_HINT = "Keys: enter preview | j/k select | / search | r refresh | m read | x delete | c catalogs"
    BINDINGS = [
        ("enter", "open_selected", "Open"),
        ("/", "focus_search", "Search"),
        ("j", "cursor_down", "Down"),
        ("down", "cursor_down", "Down"),
        ("k", "cursor_up", "Up"),
        ("up", "cursor_up", "Up"),
        ("r", "refresh_library", "Refresh"),
    ]

    def __init__(
        self,
        *,
        library: LibraryRepository | None = None,
        workflow: CatalogWorkflow | None = None,
        books: list[BookRecord] | None = None,
        **kwargs: object,
    ) -> None:
        super().__init__(**kwargs)
        self.library = library
        self.workflow = workflow
        self.books = list(books) if books is not None else []
        self.selected_index = 0
        self.search_active = False
        self.current_search_query = ""
        self._cover_backfills: set[Path] = set()
        if self.library is not None:
            self.books = self.library.list_books()

    def compose(self) -> ComposeResult:
        yield AppShell(area="Library", key_hints=self.KEY_HINT)

    def on_mount(self) -> None:
        replace_region(
            self.query_one("#main-region"),
            Input(placeholder="Search library", disabled=True, id="library-search"),
            LibraryBookList(self.books, selected_index=self.selected_index),
        )
        replace_region(
            self.query_one("#detail-region"),
            self._cover_display(self.selected_book),
            LibraryDetailView(self.selected_book),
            StatusLine("Ready", id="status-line"),
        )
        self.app.set_focus(None)
        self.call_after_refresh(lambda: self.app.set_focus(None))
        self._start_selected_cover_backfill()

    def action_focus_search(self) -> None:
        search = self.query_one("#library-search", Input)
        search.disabled = False
        self.search_active = True
        self.app.set_focus(search)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "library-search":
            self.apply_search(event.value)
            event.input.disabled = True
            self.search_active = False
            self.app.set_focus(None)

    def apply_search(self, query: str) -> None:
        if self.library is None:
            self._set_status("Library is not available")
            return
        cleaned = query.strip()
        self.current_search_query = cleaned
        self.books = self.library.search_books(LibrarySearch(query=cleaned or None))
        self.selected_index = 0
        self._refresh_library_body()
        self._set_status(f"Search: {cleaned}" if cleaned else "Search cleared")

    def action_toggle_read(self) -> None:
        book = self.selected_book
        if book is None or self.library is None:
            self._set_status("No book selected")
            return

        self.library.mark_read(book.local_file_path, is_read=not book.is_read)
        self.refresh_books()
        self._set_status("Read status updated")

    def action_delete_book(self) -> None:
        book = self.selected_book
        if book is None or self.library is None:
            self._set_status("No book selected")
            return

        try:
            self.library.delete_book(book.local_file_path, remove_file=True)
        except Exception as exc:
            self._set_status(f"Delete failed: {_error_message(exc)}")
            return
        self.refresh_books()
        self._set_status("Book deleted")

    def open_preview(self) -> None:
        book = self.selected_book
        if book is None:
            self._set_status("No book selected")
            return
        if book.media_type != "application/epub+zip":
            self._set_status("Preview is not implemented for this format")
            return
        try:
            preview = extract_epub_preview(book.local_file_path)
        except (ReaderError, OSError) as exc:
            self._set_status(f"Preview failed: {_error_message(exc)}")
            return
        self.app.push_screen(
            EpubReaderScreen(
                preview,
                library=self.library,
                book_path=book.local_file_path,
                preferences=_reader_preferences(getattr(self.app, "config", None)),
            )
        )

    def action_open_selected(self) -> None:
        if self.search_active:
            search = self.query_one("#library-search", Input)
            self.apply_search(search.value)
            search.disabled = True
            self.search_active = False
            self.app.set_focus(None)
            return
        self.open_preview()

    def action_cursor_down(self) -> None:
        self._move_selection(1)

    def action_cursor_up(self) -> None:
        self._move_selection(-1)

    def action_refresh_library(self) -> None:
        self.refresh_books()
        self._set_status("Library refreshed")
        self._start_selected_cover_backfill()

    @property
    def selected_book(self) -> BookRecord | None:
        if not self.books:
            return None
        index = min(self.selected_index, len(self.books) - 1)
        return self.books[index]

    def refresh_books(self) -> None:
        if self.library is not None:
            if self.current_search_query:
                self.books = self.library.search_books(LibrarySearch(query=self.current_search_query))
            else:
                self.books = self.library.list_books()
        if self.selected_index >= len(self.books):
            self.selected_index = max(0, len(self.books) - 1)
        self._refresh_library_body()

    def _set_status(self, message: str) -> None:
        self.query_one("#status-line", StatusLine).set_message(message)
        self.query_one("#library-detail", LibraryDetailView).set_status(message)

    def _move_selection(self, delta: int) -> None:
        if not self.books:
            return
        self.selected_index = max(0, min(len(self.books) - 1, self.selected_index + delta))
        self.query_one("#library-body", LibraryBookList).set_selected_index(self.selected_index)
        self.query_one("#library-detail", LibraryDetailView).set_book(self.selected_book)
        self._update_cover_display(self.selected_book)
        self._set_status(f"Selected {self.books[self.selected_index].title}")
        self._start_selected_cover_backfill()

    def _refresh_library_body(self) -> None:
        self.query_one("#library-body", LibraryBookList).set_books(self.books, self.selected_index)
        self.query_one("#library-detail", LibraryDetailView).set_book(self.selected_book)
        self._update_cover_display(self.selected_book)
        self._start_selected_cover_backfill()

    def _library_text(self) -> str:
        return LibraryBookList.render_text(self.books, self.selected_index)

    def _cover_display(self, book: BookRecord | None) -> CoverDisplay:
        return CoverDisplay(
            title=book.title if book is not None else "",
            authors=book.authors if book is not None else [],
            image_path=book.cover_image_path if book is not None else None,
            terminal_graphics=_cover_terminal_graphics(getattr(self.app, "config", None)),
            display_mode=_cover_display_mode(getattr(self.app, "config", None)),
            renderer=_cover_renderer(getattr(self.app, "config", None)),
            media_type=book.media_type if book is not None else None,
            source=book.source_catalog if book is not None else None,
            cache_status=book.cover_cache_status if book is not None else None,
            cover_url=self._book_cover_url(book),
            id="cover-display",
        )

    def _update_cover_display(self, book: BookRecord | None) -> None:
        cover = self.query_one("#cover-display", CoverDisplay)
        if book is None:
            cover.display = False
            cover.update_cover(
                title="",
                authors=[],
                image_path=None,
                terminal_graphics=_cover_terminal_graphics(getattr(self.app, "config", None)),
                display_mode=_cover_display_mode(getattr(self.app, "config", None)),
                renderer=_cover_renderer(getattr(self.app, "config", None)),
                media_type=None,
                source=None,
                cache_status=None,
                cover_url=None,
            )
            cover.display = False
            return

        cover.update_cover(
            title=book.title,
            authors=book.authors,
            image_path=book.cover_image_path,
            terminal_graphics=_cover_terminal_graphics(getattr(self.app, "config", None)),
            display_mode=_cover_display_mode(getattr(self.app, "config", None)),
            renderer=_cover_renderer(getattr(self.app, "config", None)),
            media_type=book.media_type,
            source=book.source_catalog,
            cache_status=book.cover_cache_status,
            cover_url=self._book_cover_url(book),
        )

    def _book_cover_url(self, book: BookRecord | None) -> str | None:
        if book is None:
            return None
        return book.cover_image_url or book.thumbnail_url

    def _start_selected_cover_backfill(self) -> None:
        book = self.selected_book
        if self.workflow is None or book is None:
            return
        if book.cover_image_path is not None:
            return
        if self._book_cover_url(book) is None:
            return
        if _cover_display_mode(getattr(self.app, "config", None)) == "off":
            return
        if book.local_file_path in self._cover_backfills:
            return
        self._cover_backfills.add(book.local_file_path)
        self.run_worker(
            self._backfill_selected_cover(book),
            name=f"library-cover-{book.local_file_path}",
        )

    async def _backfill_selected_cover(self, book: BookRecord) -> None:
        try:
            await self.workflow.cache_book_remote_cover(book)  # type: ignore[union-attr]
        except Exception:
            return
        finally:
            self._cover_backfills.discard(book.local_file_path)
        if not self.is_mounted:
            return
        self.refresh_books()


def _error_message(error: Exception) -> str:
    return str(error) or error.__class__.__name__


def _cover_display_mode(config: AppConfig | None) -> str:
    preferences = getattr(config, "preferences", None)
    if isinstance(preferences, AppPreferences):
        return preferences.covers.display
    return "auto"


def _cover_renderer(config: AppConfig | None) -> str:
    preferences = getattr(config, "preferences", None)
    if isinstance(preferences, AppPreferences):
        return preferences.covers.renderer
    return "auto"


def _cover_terminal_graphics(config: AppConfig | None) -> bool:
    return _cover_display_mode(config) == "auto"


def _reader_preferences(config: AppConfig | None) -> ReaderPreferences | None:
    preferences = getattr(config, "preferences", None)
    if isinstance(preferences, AppPreferences):
        return preferences.reader
    return None


class EpubPreviewScreen(Screen[None]):
    KEY_HINT = "Keys: c catalogs | l library | q quit"

    def __init__(self, preview: EpubPreview, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.preview = preview

    def compose(self) -> ComposeResult:
        yield Header()
        yield StatusLine(self._preview_text(), id="preview-body")
        yield KeyHintFooter(self.KEY_HINT)

    def _preview_text(self) -> str:
        lines = [self.preview.title, "Outline:"]
        if not self.preview.outline:
            lines.append("No outline")
        for item in self.preview.outline:
            lines.append(f"- {item.title}")

        lines.append("Sections:")
        for section in self.preview.sections:
            lines.append(section.heading)
            lines.append(section.text)
        return "\n".join(lines)


class CatalogAuthScreen(Screen[None]):
    KEY_HINT = "Keys: c catalogs | l library | q quit"

    def __init__(self, catalog: object, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.catalog = catalog
        auth = getattr(catalog, "auth", None) or {}
        self.credentials = {
            "username": str(auth.get("username", "")),
            "password": str(auth.get("password", "")),
        }

    def compose(self) -> ComposeResult:
        yield Header()
        yield StatusLine(self._auth_text(), id="auth-body")
        yield KeyHintFooter(self.KEY_HINT)

    def _auth_text(self) -> str:
        name = getattr(self.catalog, "name", "Catalog")
        username = self.credentials["username"] or "(none)"
        password_text = "(set)" if self.credentials["password"] else "(none)"
        return f"{name}\nUsername: {username}\nPassword: {password_text}"
