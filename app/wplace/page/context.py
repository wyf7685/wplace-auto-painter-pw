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
lazy from app.exception import FetchFailed, RetryableError, TokenExpired
lazy from app.i18n import tr
lazy from app.log import escape_tag, user_logger
lazy from app.schemas import UserConfig, WplaceUserInfo
lazy from app.utils import toast

lazy from ..script_data import PaintBatch, ResolvedJs, SiteResponse
lazy from .page import WplacePage
lazy from .window import paint_window

if TYPE_CHECKING:
    from playwright._impl._api_structures import Cookie

    from app.schemas import WplaceCredentials

_APP_URL = "https://wplace.live/"
_USER_INFO_URL = "https://backend.wplace.live/me"
_PURCHASE_URL = "https://backend.wplace.live/purchase"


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
        self._page: Page | None = None
        self._patch_version: str | None = None
        self._loaded_map: ResolvedJs | None = None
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
            if self._page is not None:
                self._page.remove_listener("domcontentloaded", self._invalidate_map)
            self._page = None
            self._patch_version = None
            self._loaded_map = None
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
            self.log.success("Headed browser context created")
            self._context = context

        return self._context

    async def get_page(self) -> Page:
        """Borrow the account's main tab for one of UserSession's serial operations."""
        if self._page is None:
            context = await self.get_context()
            # Creating a tab restores a minimized Chromium window, even with CDP background=true.
            page = next((tab for tab in context.pages if tab.url == "about:blank"), None)
            self._page = page or await context.new_page()
            self._page.on("domcontentloaded", self._invalidate_map)
        if self._page.is_closed():
            # A persistent context may already be shutting down after losing its last tab.
            raise RetryableError("Main tab closed; restarting browser context", retry_at=time.monotonic() + 1)
        return self._page

    def _invalidate_map(self, _page: Page) -> None:
        self._loaded_map = None

    @contextlib.asynccontextmanager
    async def new_page(self) -> AsyncGenerator[Page]:
        """Open an independent temporary tab without navigating the main tab."""
        context = await self.get_context()
        page = await context.new_page()
        try:
            yield page
        finally:
            with anyio.CancelScope(shield=True), contextlib.suppress(Error):
                await page.close()

    async def _ensure_site(self, page: Page) -> None:
        if not page.url.startswith(_APP_URL):
            await page.goto(_APP_URL, timeout=60_000, wait_until="domcontentloaded")
            if not page.url.startswith(_APP_URL):
                raise FetchFailed("Failed to open WPlace")

    async def post_purchase(self, product_id: int, amount: int) -> None:
        page = await self.get_page()
        await self._ensure_site(page)
        await self._site_request(page, product={"id": product_id, "amount": amount})

    async def _site_request(self, page: Page, *, product: dict[str, int] | None = None) -> str:
        operation = "purchase" if product is not None else "user info"
        payload = {"url": _PURCHASE_URL, "product": product} if product is not None else {"url": _USER_INFO_URL}
        try:
            result = await page.evaluate(assets.site_request(), payload)
            response = SiteResponse.model_validate(result, strict=True)
        except (Error, ValueError) as exc:
            if product is not None:
                raise FetchFailed("Purchase result unknown; refresh user info before purchasing again") from exc
            raise FetchFailed("User info request failed") from exc
        if response.status == 401:
            raise TokenExpired(f"Authentication token expired during {operation}")
        if response.cf_mitigated and response.cf_mitigated.lower() == "challenge":
            raise FetchFailed(f"WPlace {operation} request was challenged by Cloudflare")
        if response.status != 200:
            raise FetchFailed(f"WPlace {operation} request failed with HTTP {response.status}")
        return response.body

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
        page = await self.get_page()
        if page.url.startswith(_APP_URL):
            text = await self._site_request(page)
        else:
            # A low-charge account should not have to initialize the map just to check its balance.
            resp = await page.goto(_USER_INFO_URL, wait_until="domcontentloaded")
            if resp is None:
                raise FetchFailed("Failed to fetch user info")
            if resp.status == 401:
                raise TokenExpired("Authentication token expired during user info request")
            if resp.status != 200:
                raise FetchFailed(f"User info request failed with HTTP {resp.status}")
            text = await resp.text()
        return await self.consume_user_info(page, text, expected)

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
        page = await self.get_page()
        if self._patch_version != resolved_js.patch_version:
            # Playwright 1.55 cannot remove an init script. Update its per-tab override before reloading.
            if self._patch_version is None:
                await page.add_init_script(assets.paint_init(resolved_js.patch_version))
            else:
                await self._ensure_site(page)
                await page.evaluate(
                    "version => sessionStorage.setItem('wap:patch', version)",
                    resolved_js.patch_version,
                )
            self._patch_version = resolved_js.patch_version

        async with paint_window(page, self.log, activate=len(page.context.pages) > 1):
            # Navigation during window setup can invalidate the map even if the URL stays the same.
            cached, self._loaded_map = self._loaded_map, None
            reuse = (
                cached is not None
                and page.url.startswith(_APP_URL)
                and cached.patch_version == resolved_js.patch_version
                and cached.modules == resolved_js.modules
            )
            async with WplacePage.create(self, page, batch, resolved_js, reuse=reuse) as paint_page:
                yield paint_page
            if paint_page.reusable:
                self._loaded_map = resolved_js
