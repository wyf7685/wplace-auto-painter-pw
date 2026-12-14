from typing import ClassVar, Final, Literal, get_args
lazy import json
lazy from collections.abc import Mapping

lazy from app.const import assets

type LanguageCode = Literal["zh_CN", "en_US"]
type Translations = Mapping[str, str]
_DEFAULT: Final[LanguageCode] = "zh_CN"
_SUPPORTED: Final[tuple[LanguageCode, ...]] = get_args(LanguageCode.__value__)


def _load(language: LanguageCode) -> Translations:
    try:
        d = json.loads((assets.locales / f"{language}.json").read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {k: v for k, v in d.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(d, dict) else {}


def field_text_key(path: tuple[str, ...], part: Literal["label", "help", "placeholder"]) -> str:
    return f"config.fields.{'.'.join(path)}.{part}"


class Lang:
    _translations: ClassVar[dict[LanguageCode, Translations]] = {}
    _current_language: LanguageCode = _DEFAULT

    def _tbl(self, lc: LanguageCode) -> Translations:
        if lc not in self._translations:
            self._translations[lc] = _load(lc)
        return self._translations[lc]

    def _lookup(self, key: str) -> str | None:
        return self._tbl(self._current_language).get(key) or self._tbl(_DEFAULT).get(key)

    def get_language(self) -> LanguageCode:
        return self._current_language

    def set_language(self, language: str | None) -> LanguageCode:
        self._current_language = language if language in _SUPPORTED else _DEFAULT
        self._tbl(self._current_language)
        return self._current_language

    def has_translation(self, key: str) -> bool:
        return bool(self._lookup(key))

    def translate(self, key: str, **kwargs: object) -> str:
        t = self._lookup(key) or key
        if not kwargs:
            return t
        try:
            return t.format(**kwargs)
        except Exception:
            return t


lang = Lang()
tr = lang.translate
