import anyio
import pytest
from playwright.async_api import async_playwright

from app.wplace.album.hold import hold_house


def test_house_monitor_in_open_shadow_tree() -> None:
    async def run() -> None:
        async with async_playwright() as playwright:
            executable = playwright.chromium.executable_path
            if not await anyio.Path(executable).is_file():
                pytest.skip("Playwright Chromium is not installed")
            browser = await playwright.chromium.launch(executable_path=executable)
            try:
                page = await browser.new_page(offline=True)
                await page.set_content("""
                    <button id="entry">Album</button>
                    <div id="christmas-album"></div>
                    <script>
                      document.querySelector('#christmas-album').attachShadow({mode: 'open'}).innerHTML = `
                        <div id="map" class="hot"><div class="cell mine">
                          <button class="building"><span>House</span></button>
                          <span id="energy" class="empty">0</span>
                        </div></div>`;
                    </script>
                """)
                await page.locator("#entry").click()
                house = page.locator(".mine .building")
                async with hold_house(page, house, "about:blank") as hold:
                    await hold.press()
                    assert await house.evaluate("house => house.matches(':focus')")
                    assert await hold.status() == ""
                    await page.evaluate("window.dispatchEvent(new Event('blur'))")
                    assert await hold.status() == "blur"
                    await hold.release()
                    await hold.press()
                    await page.mouse.move(200, 200)
                    assert await hold.status() == "pointermove"
                    await hold.release()
                    await hold.press()
                    assert await hold.status() == ""
                    await hold.release()
                    assert await hold.status() == "pointerup"
                    await page.locator("#map").evaluate("map => map.classList.remove('hot')")
                    assert await hold.status() == "empty"
                    await page.locator("#energy").evaluate("energy => energy.hidden = true")
                    assert await hold.status() == "pointerup"
            finally:
                await browser.close()

    anyio.run(run)
