from typing import Any, overload
lazy from collections import OrderedDict
lazy from pathlib import Path

lazy from app.const import TEMPLATES_DIR
lazy from app.log import logger


@overload
def deep_ordered[V](data: dict[str, V]) -> OrderedDict[str, V]: ...
@overload
def deep_ordered[V](data: list[dict[str, V]]) -> list[OrderedDict[str, V]]: ...
@overload
def deep_ordered[T](data: T) -> T: ...


def deep_ordered(
    data: dict[str, Any] | list[dict[str, Any]] | Any,
) -> OrderedDict[str, Any] | list[OrderedDict[str, Any]] | Any:
    if isinstance(data, dict):
        return OrderedDict((k, deep_ordered(v)) for k, v in sorted(data.items()))
    if isinstance(data, list):
        return [deep_ordered(v) for v in data]
    return data


def default_user(identifier: str) -> OrderedDict[str, Any]:
    user = {
        "identifier": identifier,
        "credentials": {"token": "", "cf_clearance": ""},
        "template": {
            "file_id": "",
            "coords": "(Tl X: 0, Tl Y: 0, Px X: 0, Px Y: 0)",
        },
        "preferred_colors": [],
        "selected_area": None,
        "auto_purchase": None,
        "paint_input_mode": "click",
        "min_paint_charges": 30,
        "max_paint_charges": None,
        "_template_source": "",
    }
    return deep_ordered(user)


def normalize_user(user: dict[str, Any]) -> OrderedDict[str, Any]:
    result = default_user(user.get("identifier") or "user")
    result["identifier"] = user.get("identifier") or result["identifier"]

    creds = user.get("credentials")
    if not isinstance(creds, dict):
        creds = {}
    result["credentials"] = {
        "token": str(creds.get("token") or ""),
        "cf_clearance": str(creds.get("cf_clearance") or ""),
    }

    template = user.get("template")
    if not isinstance(template, dict):
        template = {}

    coords = template.get("coords")
    coords_text = ""
    if isinstance(coords, dict):
        try:
            coords_text = (
                f"(Tl X: {int(coords['tlx'])}, Tl Y: {int(coords['tly'])}, "
                f"Px X: {int(coords['pxx'])}, Px Y: {int(coords['pxy'])})"
            )
        except Exception:
            logger.exception(
                "Failed to normalize template coordinates; user={!r}, template_file_id={!r}, coords={!r}; "
                "clearing coordinate draft",
                result["identifier"],
                template.get("file_id"),
                coords,
            )
            coords_text = ""
    elif isinstance(coords, str):
        coords_text = coords

    result["template"] = {
        "file_id": str(template.get("file_id") or ""),
        "coords": coords_text,
    }

    selected_area = user.get("selected_area")
    if isinstance(selected_area, (list, tuple)) and len(selected_area) == 4:
        try:
            result["selected_area"] = tuple(int(v) for v in selected_area)
        except Exception:
            logger.exception(
                "Failed to normalize selected area; user={!r}, selected_area={!r}; clearing selected area draft",
                result["identifier"],
                selected_area,
            )
            result["selected_area"] = None

    preferred = user.get("preferred_colors")
    if isinstance(preferred, list):
        result["preferred_colors"] = [str(v) for v in preferred if str(v).strip()]

    auto_purchase = user.get("auto_purchase")
    if isinstance(auto_purchase, dict):
        result["auto_purchase"] = auto_purchase
    paint_input_mode = user.get("paint_input_mode")
    if paint_input_mode in {"click", "space_drag", "space_drag_retrace"}:
        result["paint_input_mode"] = paint_input_mode

    min_charges = user.get("min_paint_charges")
    if isinstance(min_charges, int):
        result["min_paint_charges"] = min_charges

    max_charges = user.get("max_paint_charges")
    if isinstance(max_charges, int):
        result["max_paint_charges"] = max_charges

    return deep_ordered(result)


def format_selected_area(selected_area: tuple[int, int, int, int] | None) -> str:
    if selected_area is None:
        return ""
    return ",".join(str(v) for v in selected_area)


def parse_selected_area(raw: str) -> tuple[int, int, int, int] | None:
    text = raw.strip()
    if not text:
        return None

    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 4:
        raise ValueError("selected_area must be x,y,w,h")

    return int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])


def resolve_template_image(file_id: str) -> Path | None:
    if not file_id.strip():
        return None

    path = TEMPLATES_DIR / f"{file_id}.png"
    if path.is_file():
        return path
    return None
