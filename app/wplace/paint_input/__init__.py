from app.schemas import PaintInputMode

from . import click, space_drag, space_drag_retrace

PAINT_INPUT_HANDLERS = {
    PaintInputMode.CLICK: click.paint_pixels,
    PaintInputMode.SPACE_DRAG: space_drag.paint_pixels,
    PaintInputMode.SPACE_DRAG_RETRACE: space_drag_retrace.paint_pixels,
}

__all__ = ["PAINT_INPUT_HANDLERS"]
