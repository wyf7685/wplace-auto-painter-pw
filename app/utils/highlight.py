import datetime as dt
from enum import Enum
from typing import ClassVar
lazy import dataclasses
lazy from collections.abc import Iterable

from pydantic import BaseModel, SecretStr

lazy from app.log import escape_tag

_DATETIME_FIELDS = ("year", "month", "day", "hour", "minute", "second", "microsecond")


def _tag(tag: str, text: object, *, escape: bool = False) -> str:
    body = escape_tag(str(text)) if escape else str(text)
    return f"<{tag}>{body}</>"


def _italic_tag(tag: str, text: object) -> str:
    return f"<{tag}><i>{text}</></>"


class Highlight:
    exclude_value: ClassVar[tuple[object, ...]] = ()

    @classmethod
    def _kv(
        cls,
        items: Iterable[tuple[object, object]],
        separator: str,
        *,
        key_is_attr: bool,
    ) -> str:
        parts: list[str] = []
        for key, value in items:
            if value in cls.exclude_value:
                continue
            rendered_key = _italic_tag("y", key) if key_is_attr else _tag("i", cls.apply(key))
            parts.append(f"{rendered_key}{separator}{cls.apply(value)}")
        return ", ".join(parts)

    @classmethod
    def apply(cls, data: object, /) -> str:
        if isinstance(data, Enum):
            return f"<{_tag('g', type(data).__name__)}.{_tag('le', data.name)}: {cls.apply(data.value)}>"
        if isinstance(data, bool):
            return _tag("lg", data)
        if isinstance(data, int | float):
            return _italic_tag("lc", data)
        if isinstance(data, SecretStr):
            return escape_tag(repr(data))
        if isinstance(data, str):
            text = escape_tag(repr(data))
            return f"{text[0]}{_tag('c', text[1:-1])}{text[-1]}"
        if isinstance(data, dt.datetime):
            attrs = [cls.apply(getattr(data, name)) for name in _DATETIME_FIELDS]
            if data.tzinfo is not None:
                attrs.append(_tag("ly", data.tzinfo, escape=True))
            return f"{_tag('g', 'datetime')}({', '.join(attrs)})"
        if isinstance(data, BaseModel):
            model = type(data)
            items = ((name, getattr(data, name)) for name in model.model_fields)
            return f"{_tag('lg', model.__name__)}({cls._kv(items, '=', key_is_attr=True)})"
        if isinstance(data, dict):
            return f"{{{cls._kv(data.items(), ': ', key_is_attr=False)}}}"
        if isinstance(data, list):
            return f"[{', '.join(cls.apply(item) for item in data)}]"
        if isinstance(data, tuple):
            return f"({', '.join(cls.apply(item) for item in data)})"
        if isinstance(data, set):
            return f"{{{', '.join(cls.apply(item) for item in data)}}}"
        if dataclasses.is_dataclass(data) and not isinstance(data, type):
            items = ((field.name, getattr(data, field.name)) for field in dataclasses.fields(data))
            return f"{_tag('lg', type(data).__name__)}({cls._kv(items, '=', key_is_attr=True)})"
        return escape_tag(repr(data))
