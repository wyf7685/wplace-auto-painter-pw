from typing import TYPE_CHECKING

from .common import switch_color, take_short_break
lazy from ..page import WplacePage
lazy from ..page.panel import PaintPanel
lazy from .common import Pixel

if TYPE_CHECKING:
    import loguru


async def paint_pixels(pixels: list[Pixel], page: WplacePage, paint: PaintPanel, log: loguru.Logger) -> None:
    previous = pixels[0]
    for current in pixels:
        await switch_color(paint, previous.color, current.color, log)
        await page.move_by_pixel(current.x - previous.x, current.y - previous.y)
        await page.click_current_pixel()
        previous = current
        await take_short_break(log)
