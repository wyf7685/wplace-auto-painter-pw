from typing import Self

lazy from bot7685_ext.wplace.consts import COLORS_NAME
lazy from playwright.async_api import Error as PlaywrightError

lazy from app.browser import pw_timeout_error
lazy from app.const import APP_NAME_HUMAN_READABLE
lazy from app.exception import ElementNotFound
lazy from app.i18n import tr
lazy from app.utils import toast

lazy from .page import WplacePage


class PaintPanel:
    def __init__(self, wplace_page: WplacePage) -> None:
        self.wplace_page = wplace_page
        self.page = wplace_page.page
        self.log = wplace_page.log
        self.bridge = self.page.locator(wplace_page.submit_bridge_selector)

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        if exc_type is not None:
            return
        # Once committed, cleanup only determines whether the next batch may reuse the tab.
        self.wplace_page.ensure_submit_succeeded()
        if self.wplace_page.document_replaced:
            return
        try:
            await self.close()
        except PlaywrightError, ElementNotFound:
            self.log.opt(exception=True).warning("Paint succeeded but panel cleanup failed; discarding page")
        else:
            self.wplace_page.reusable = not self.wplace_page.document_replaced

    async def open(self) -> None:
        paint_open_btn = await self.wplace_page.find_paint_open_button()
        self.log.debug("Found paint opener")
        self.wplace_page.check_document()
        await paint_open_btn.click()
        self.log.info("Clicked paint opener")

        try:
            await self.wplace_page.wait_for_control(self.wplace_page.submit_bridge_selector, "attached")
        except pw_timeout_error() as exc:
            raise ElementNotFound("Submit bridge not found after opening the paint panel") from exc

    async def close(self) -> None:
        close_btn = self.page.locator(".paint-panel .paint-layout-dismiss > button.paint-panel-action")
        if await close_btn.count():
            # Locator.click is strict: ambiguous candidates must never be clicked.
            await close_btn.click(timeout=10_000)
        # The site clears its preview asynchronously before returning to the map.
        await self.page.locator(".paint-panel").wait_for(state="detached", timeout=10_000)
        await self.wplace_page.find_paint_open_button()
        self.log.info("Closed paint panel")

    async def select_color(self, color_id: int) -> None:
        self.wplace_page.check_document()
        color_btn = self.page.locator(f"#color-{color_id}")
        try:
            await color_btn.click(timeout=5_000)
        except pw_timeout_error() as exc:
            raise ElementNotFound(f"Color button with ID {color_id} not found on the page") from exc
        self.log.debug(f"Selected color <g>{COLORS_NAME[color_id]}</>(id=<c>{color_id}</>)")

    async def _await_bridge_detached(self, *, timeout_ms: int, timeout_warning: str) -> bool:
        try:
            await self.bridge.wait_for(timeout=timeout_ms, state="detached")
        except pw_timeout_error():
            self.log.warning(timeout_warning)
            detached = False
        else:
            detached = True
        await self.wplace_page.wait_for_paint_responses()
        self.wplace_page.raise_for_paint_error()
        return detached

    async def submit(self) -> None:
        if not await self.bridge.count():
            raise ElementNotFound("Submit bridge not found, is the injected script broken?")
        await self.wplace_page.trigger_submit(self.bridge)
        self.log.info("Triggered submit bridge")

        self.log.debug("Waiting for submit to complete...")
        if await self._await_bridge_detached(
            timeout_ms=10_000, timeout_warning="Submit bridge still present after timeout"
        ):
            self.wplace_page.ensure_submit_succeeded()
            self.log.info("Submit completed")
            return

        await self.check_captcha()
        self.log.debug("Checking submit result after challenge flow ended...")
        detached = await self._await_bridge_detached(
            timeout_ms=5_000,
            timeout_warning="Submit bridge still present after challenge flow ended",
        )
        self.wplace_page.ensure_submit_succeeded()
        if detached:
            self.log.info("Submit completed after challenge")

    async def check_captcha(self) -> None:
        if not self.wplace_page.has_captcha:
            return
        self.log.warning("Captcha detected after triggering submit, manual intervention is required")
        self.log.debug("Notifying user to resolve captcha...")
        toast.notify(
            APP_NAME_HUMAN_READABLE,
            tr("notification.captcha.body"),
            duration=toast.Duration.Long,
        )
        self.log.info("Waiting for challenge flow to finish...")
        await self.wplace_page.challenge_finished.wait()
