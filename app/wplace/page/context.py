import contextlib
import functools
import hashlib
import json
import time
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Self

lazy import anyio
lazy import anyio.to_thread
lazy from playwright.async_api import BrowserContext, Error, Page
lazy from pydantic import SecretStr

lazy from app.browser import get_persistent_context
lazy from app.config import UsersConfig
lazy from app.const import APP_NAME_HUMAN_READABLE, USER_CONTEXT_DIR, assets
lazy from app.exception import FetchFailed, TokenExpired
lazy from app.i18n import tr
lazy from app.log import escape_tag, user_logger
lazy from app.schemas import UserConfig, WplaceUserInfo
lazy from app.utils import toast

lazy from ..script_data import PaintBatch, ResolvedJs
lazy from .page import WplacePage
lazy from .window import paint_window, windows_chromium

if TYPE_CHECKING:
    from playwright._impl._api_structures import Cookie

    from app.schemas import WplaceCredentials

_USER_INFO_URL = "https://backend.wplace.live/me"


def _clearance_scope(cookie: Cookie) -> str:
    # Only expose known scopes for /me, never arbitrary paths or the partition key.
    domain = cookie.get("domain")
    if domain not in {".wplace.live", "wplace.live", ".backend.wplace.live", "backend.wplace.live"}:
        domain = "other"
    path = cookie.get("path")
    if path not in {"/", "/me"}:
        path = "other"
    return f"domain={domain}, path={path}, partitioned={bool(cookie.get('partitionKey'))}"


class UserContext:
    def __init__(self, user: UserConfig) -> None:
        self.user = user
        self.log = user_logger(user.identifier)
        self.on_login: Callable[[int], None] | None = None
        self._context: BrowserContext | None = None
        self._stack = contextlib.AsyncExitStack()
        self._context_lock = anyio.Lock()
        self._paint_page: tuple[Page, ResolvedJs] | None = None
        self._request_tab: Page | None = None
        self._clearance_digest: bytes | None = None

    @property
    def user_data_dir(self) -> Path:
        return USER_CONTEXT_DIR / hashlib.sha256(self.user.identifier.encode()).hexdigest()[:16]

    @classmethod
    @contextlib.asynccontextmanager
    async def create(cls, user: UserConfig) -> AsyncGenerator[Self]:
        self = cls(user)
        try:
            async with self._stack:
                yield self
        finally:
            self.log.debug("Closing browser context...")
            self._paint_page = None
            self._request_tab = None
            self._context = None

    async def notify_open_browser(self) -> None:
        self.log.debug("Sending notification for opening browser...")
        clicked = await anyio.to_thread.run_sync(
            functools.partial(
                toast.notify_with_button,
                APP_NAME_HUMAN_READABLE,
                tr("notification.open_browser.body"),
                button=tr("notification.open_browser.confirm"),
            ),
            abandon_on_cancel=True,
        )
        if not clicked:
            self.log.info("Toast timed out or dismissed, proceeding to open browser.")

    def _check_clearance(self, cookies: list[Cookie], *, before_setup: bool = False) -> Cookie | None:
        stage = "before setup" if before_setup else "after /me"
        configured = self.user.credentials.cf_clearance
        now = time.time()
        for cookie in cookies:
            if cookie.get("name") != "cf_clearance":
                continue
            expires = cookie.get("expires", -1)
            if not cookie.get("value"):
                reason = "empty value"
            elif cookie.get("path") != "/":
                reason = "non-root path"
            elif expires != -1 and expires <= now:
                reason = "expired"
            else:
                selected = cookie
                lifetime = "session" if expires == -1 else f"expires_in={int(expires - now)}s"
                match = configured is not None and cookie["value"] == configured.get_secret_value()
                details = (
                    f"browser={lifetime}, configured={bool(configured)}, matches={match}, {_clearance_scope(cookie)}"
                )
                break
            self.log.debug(f"cf_clearance {stage}: ignored={reason}, {_clearance_scope(cookie)}")
        else:
            selected = None
            details = f"browser=missing, configured={bool(configured)}"

        # Compare browser observations independently of config refreshes, without retaining the cookie value.
        digest = hashlib.sha256(selected["value"].encode()).digest() if selected else None
        if before_setup:
            source = "profile" if selected else "config" if configured else "none"
            observation = f"setup_source={source}"
        elif digest == self._clearance_digest:
            observation = "value_change=unchanged"
        elif digest is None:
            observation = "value_change=removed"
        elif self._clearance_digest is None:
            observation = "value_change=appeared"
        else:
            observation = "value_change=changed"
        self._clearance_digest = digest
        self.log.debug(f"cf_clearance {stage}: {details}, {observation}")
        return selected

    async def get_context(self) -> BrowserContext:
        async with self._context_lock:
            if self._context is not None:
                return self._context

            await self.notify_open_browser()
            cm = get_persistent_context(
                user_data_dir=self.user_data_dir,
                viewport={"width": 1280, "height": 720},
                headless=False,
            )
            context = await self._stack.enter_async_context(cm)
            await context.add_init_script(assets.page_init())
            # Replacing a profile cookie with a configured value would discard its lifetime and attributes.
            clearance = self._check_clearance(await context.cookies(_USER_INFO_URL), before_setup=True)
            await context.add_cookies(self.user.credentials.to_pw_cookies(include_clearance=clearance is None))
            # Opening a new tab (even with CDP background=true) restores minimized Chromium.
            # Keep the startup blank for requests between consecutive paint batches.
            if windows_chromium(context) is not None:
                self._request_tab = next((tab for tab in context.pages if tab.url == "about:blank"), None)
            self.log.success("Headed browser context created")
            self._context = context

        return self._context

    async def _create_page(self, *, close_others: bool, painting: bool = False) -> Page:
        context = await self.get_context()
        page = await context.new_page()
        self.log.debug("New page created")

        if close_others:
            for other in context.pages:
                if other is not page and not (painting and other is self._request_tab):
                    with contextlib.suppress(Exception):
                        await other.close()

        return page

    @contextlib.asynccontextmanager
    async def new_page(self, close_others: bool = True) -> AsyncGenerator[Page]:
        page = await self._create_page(close_others=close_others)
        try:
            yield page
        finally:
            await self._close_page(page)

    @contextlib.asynccontextmanager
    async def request_page(self) -> AsyncGenerator[Page]:
        """Run a short browser request without selecting a new tab over the cached map."""
        tab = self._request_tab
        if self._paint_page is None or tab is None or tab.is_closed() or tab.url != "about:blank":
            async with self.new_page(close_others=False) as page:
                yield page
            return

        try:
            yield tab
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await tab.goto("about:blank", wait_until="commit", timeout=5_000)
                except Error:
                    self._request_tab = None
                    await self._close_page(tab)

    async def _close_page(self, page: Page) -> None:
        if page.is_closed():
            return
        with anyio.CancelScope(shield=True):
            if len(page.context.pages) == 1:
                # Keep one page alive so closing the last tab does not destroy the persistent context.
                with contextlib.suppress(Exception):
                    await page.context.new_page()
            with contextlib.suppress(Exception):
                await page.close()

    def _parse_user_info(self, text: str) -> WplaceUserInfo:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            self.log.warning(f"Invalid user info response ({len(text)} characters)")
            raise FetchFailed("Failed to decode user info") from exc

        if not isinstance(data, dict):
            raise FetchFailed(f"Invalid user info response format: {type(data)!r}")
        if data.get("status") == 401:  # {'error': 'Unauthorized', 'status': 401}
            self.log.error("Unauthorized response when fetching user info")
            raise TokenExpired("Authentication token has expired")
        if error := data.get("error"):
            error_msg = str(error)[:256]
            self.log.error(f"Unrecognized error response when fetching user info: <y>{escape_tag(error_msg)}</>")
            raise TokenExpired("Unrecognized error response when fetching user info")

        try:
            return WplaceUserInfo.model_validate(data)
        except ValueError as exc:
            self.log.warning("Failed to parse user info")
            raise FetchFailed("Failed to parse user info") from exc

    async def fetch_user_info(self) -> WplaceUserInfo:
        expected = self.user.credentials
        async with self.request_page() as page:
            resp = await page.goto(_USER_INFO_URL, wait_until="networkidle")
            if not resp:
                raise FetchFailed("Failed to fetch user info")
            return await self.consume_user_info(page, await resp.text(), expected)

    async def consume_user_info(self, page: Page, text: str, expected: WplaceCredentials) -> WplaceUserInfo:
        cookies = await page.context.cookies(_USER_INFO_URL)

        clearance = self._check_clearance(cookies)
        try:
            user_info = self._parse_user_info(text)
        except FetchFailed, TokenExpired:
            self.log.debug("cf_clearance writeback skipped: invalid /me response")
            raise

        # Identity is confirmed even if the subsequent credential write fails.
        if self.on_login is not None:
            self.on_login(user_info.id)
        self._refresh_credentials(cookies, clearance, expected)
        return user_info

    def _refresh_credentials(
        self, cookies: list[Cookie], clearance: Cookie | None, expected: WplaceCredentials
    ) -> None:
        updates: dict[str, SecretStr] = {}
        for ck in cookies:
            if ck.get("name") == "j" and (value := ck.get("value")) and value != expected.token.get_secret_value():
                updates["token"] = SecretStr(value)
        # The configuration can only represent a shared, unpartitioned site cookie.
        if clearance is None:
            self.log.debug("cf_clearance writeback skipped: no eligible cookie")
        elif clearance.get("domain") != ".wplace.live":
            self.log.debug("cf_clearance writeback skipped: domain is not .wplace.live")
        elif clearance.get("partitionKey"):
            self.log.debug("cf_clearance writeback skipped: partitioned cookie")
        elif expected.cf_clearance and clearance["value"] == expected.cf_clearance.get_secret_value():
            self.log.debug("cf_clearance writeback skipped: matches configuration")
        else:
            updates["cf_clearance"] = SecretStr(clearance["value"])
        if not updates:
            return

        credentials = expected.model_copy(update=updates)
        try:
            saved = UsersConfig.update_credentials(self.user.identifier, credentials, expected=expected)
        except OSError:
            if "cf_clearance" in updates:
                self.log.warning("cf_clearance writeback failed: storage error")
            raise
        if saved:
            self.user.credentials = credentials
            self.log.info("Updated credentials from fetched cookies")
        if "cf_clearance" in updates:
            outcome = "saved" if saved else "skipped: user removed or credentials changed"
            self.log.debug(f"cf_clearance writeback {outcome}")

    @contextlib.asynccontextmanager
    async def open_user_page(self, batch: PaintBatch, resolved_js: ResolvedJs) -> AsyncGenerator[WplacePage]:
        # UserSession runs batches serially. Only return a tab to the cache after successful cleanup.
        cached, self._paint_page = self._paint_page, None
        if (
            cached is not None
            and not cached[0].is_closed()
            and cached[0].url.startswith("https://wplace.live/")
            # Build metadata is diagnostic; only the injected patch and imports affect reuse.
            and cached[1].patch_version == resolved_js.patch_version
            and cached[1].modules == resolved_js.modules
        ):
            page = cached[0]
            reuse = True
        else:
            page = await self._create_page(close_others=True, painting=True)
            reuse = False

        try:
            activate = reuse and any(tab is not page and tab is not self._request_tab for tab in page.context.pages)
            async with (
                paint_window(page, self.log, activate=activate),
                WplacePage.create(self, page, batch, resolved_js, reuse=reuse) as paint_page,
            ):
                yield paint_page
            if paint_page.reusable:
                self._paint_page = page, resolved_js
        finally:
            if self._paint_page is None:
                await self._close_page(page)
