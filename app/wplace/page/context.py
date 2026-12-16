import contextlib
lazy import functools
lazy import hashlib
lazy import json
lazy from collections.abc import AsyncGenerator
lazy from pathlib import Path
lazy from typing import Self

lazy import anyio
lazy import anyio.to_thread
lazy from playwright.async_api import BrowserContext, Page
lazy from pydantic import SecretStr

lazy from app.browser import get_persistent_context
lazy from app.config import UsersConfig
lazy from app.const import APP_NAME_HUMAN_READABLE, USER_CONTEXT_DIR, assets
lazy from app.exception import FetchFailed, TokenExpired
lazy from app.i18n import tr
lazy from app.log import escape_tag
lazy from app.schemas import UserConfig, WplaceCredentials, WplaceUserInfo
lazy from app.utils import logger_wrapper, toast
lazy from app.wplace.script_data import ScriptData

lazy from .page import WplacePage


@contextlib.asynccontextmanager
async def _headless_context(user_data_dir: Path, credentials: WplaceCredentials) -> AsyncGenerator[BrowserContext]:
    async with get_persistent_context(
        user_data_dir=user_data_dir,
        viewport={"width": 1920, "height": 1080},
        headless=True,
    ) as context:
        await context.add_init_script(assets.page_init())
        await context.add_cookies(credentials.to_pw_cookies())
        yield context


class UserContext:
    def __init__(self, user: UserConfig) -> None:
        self.user = user
        self.log = logger_wrapper(self.user.identifier)
        self._context: BrowserContext | None = None
        self._stack = contextlib.AsyncExitStack()
        self._context_lock = anyio.Lock()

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
            await context.add_cookies(self.user.credentials.to_pw_cookies())
            self.log.success("Browser context created")
            self._context = context

        return self._context

    @contextlib.asynccontextmanager
    async def new_page(self, close_others: bool = True) -> AsyncGenerator[Page]:
        context = await self.get_context()
        page = await context.new_page()
        self.log.debug("New page created")

        if close_others:
            for other in context.pages:
                if other is not page:
                    with contextlib.suppress(Exception):
                        await other.close()

        try:
            yield page
        finally:
            with anyio.CancelScope(shield=True):
                if close_others:
                    # Keep one page alive so closing the last tab does not destroy the persistent context.
                    with contextlib.suppress(Exception):
                        await context.new_page()
                with contextlib.suppress(Exception):
                    await page.close()

    @contextlib.asynccontextmanager
    async def new_background_page(self) -> AsyncGenerator[tuple[BrowserContext, Page]]:
        """Use the active browser context, or a temporary headless persistent context."""
        credentials = self.user.credentials
        async with (
            _headless_context(self.user_data_dir, credentials)
            if self._context is None
            else contextlib.nullcontext(self._context) as context,
            await context.new_page() as page,
        ):
            yield context, page

    async def fetch_user_info(self) -> WplaceUserInfo:
        credentials = self.user.credentials

        async with self.new_background_page() as (context, page):
            resp = await page.goto("https://backend.wplace.live/me", wait_until="networkidle")
            if not resp:
                raise FetchFailed("Failed to fetch user info")
            text = await resp.text()
            cookies = await context.cookies()

        expected = credentials
        credentials = expected.model_copy()
        update = False
        for ck in cookies:
            domain = ck.get("domain", "").lower()
            if domain != "wplace.live" and not domain.endswith(".wplace.live"):
                continue
            match ck:
                case {"name": "j", "value": str(ck_val)} if ck_val != credentials.token.get_secret_value():
                    credentials.token = SecretStr(ck_val)
                    update = True
                case {"name": "cf_clearance", "value": str(ck_val)} if (
                    credentials.cf_clearance is None or ck_val != credentials.cf_clearance.get_secret_value()
                ):
                    credentials.cf_clearance = SecretStr(ck_val)
                    update = True

        if update and UsersConfig.update_credentials(self.user.identifier, credentials, expected=expected):
            self.user.credentials = credentials
            self.log.info("Updated credentials from fetched cookies")

        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            self.log.warning(f"Invalid user info response ({len(text)} characters)")
            raise FetchFailed("Failed to decode user info") from e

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
        except ValueError as e:
            self.log.warning("Failed to parse user info")
            raise FetchFailed("Failed to parse user info") from e

    def open_user_page(self, script_data: ScriptData) -> contextlib.AbstractAsyncContextManager[WplacePage]:
        return WplacePage.create(self, script_data)
