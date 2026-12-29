"""Translate application text using the shared ``lang`` instance.

Use ``tr`` for a string to display now. Use ``tr_lazy`` for a message that
may outlive a language change, including any translatable arguments::

    message = tr_lazy("config.validation.unknown_choice", field=tr_lazy("config.fields.browser.label"))
    label.setText(message.resolve())

Repeat the display step in ``retranslate()``. Changing the language does not
update strings already passed to widgets.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar, Final, LiteralString, cast, override

lazy from app.const import assets

type Translations = Mapping[str, str]
type TranslationParam = str | int | LocalizedText


class TranslatableEnum(StrEnum):
    """Declare a top-level enum with keys independent of the active language.

    Inherit directly and pass a nonempty ``tr_prefix`` in the class header.
    The primary ``tr_key`` and any ``*_tr_key`` methods must be side-effect-free
    instance methods taking only ``self``.
    Return a nonempty LiteralString, or None for an inapplicable secondary key.
    """

    __tr_prefix: ClassVar[LiteralString]

    def __init_subclass__(cls, *, tr_prefix: LiteralString) -> None:
        super().__init_subclass__()
        if TranslatableEnum not in cls.__bases__:
            raise TypeError(f"{cls.__qualname__} must inherit directly from TranslatableEnum")
        if not isinstance(tr_prefix, str) or not tr_prefix.strip():
            raise TypeError(f"{cls.__qualname__} requires a nonempty string tr_prefix")
        cls.__tr_prefix = tr_prefix

    def tr_key(self) -> LiteralString:
        # Only enum members and their declared namespace contribute to the key.
        return cast("LiteralString", f"{self.__tr_prefix}.{self.value}")


class LanguageCode(TranslatableEnum, tr_prefix="config.choice.language"):
    ZH_CN = "zh_CN"
    EN_US = "en_US"
    LZH = "lzh"

    @override
    def tr_key(self) -> LiteralString:
        return super().tr_key().lower()


_DEFAULT_LANGUAGE: Final = LanguageCode.ZH_CN
_SUPPORTED_LANGUAGES: Final = tuple(LanguageCode)


def _load_language(language: LanguageCode) -> Translations:
    locale_file = assets.locales.joinpath(f"{language}.json")
    if not locale_file.is_file():
        return {}
    try:
        loaded = json.loads(locale_file.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {key: value for key, value in loaded.items() if isinstance(key, str) and isinstance(value, str)}


class StackedTranslations:
    def __init__(self, *translations: Translations) -> None:
        self._translations = tuple({id(translation): translation for translation in translations}.values())

    def __getitem__(self, key: LiteralString) -> str:
        for translation in self._translations:
            if key in translation:
                return translation[key]
        return key

    def __contains__(self, key: object) -> bool:
        return any(key in translation for translation in self._translations)


class Lang:
    def __init__(self) -> None:
        self._translations: dict[LanguageCode, Translations] = {}
        self._current_language: LanguageCode = _DEFAULT_LANGUAGE
        self._current_translations = StackedTranslations()

    def _ensure_loaded(self, language: LanguageCode) -> None:
        if language not in self._translations:
            self._translations[language] = _load_language(language)

    @property
    def supported_languages(self) -> tuple[LanguageCode, ...]:
        return _SUPPORTED_LANGUAGES

    def get_language(self) -> LanguageCode:
        return self._current_language

    def set_language(self, language: str | None) -> LanguageCode:
        target = LanguageCode(language) if language in LanguageCode else _DEFAULT_LANGUAGE
        self._ensure_loaded(target)
        if target != _DEFAULT_LANGUAGE:
            self._ensure_loaded(_DEFAULT_LANGUAGE)
        self._current_language = target
        self._current_translations = StackedTranslations(
            self._translations[target], self._translations[_DEFAULT_LANGUAGE]
        )
        return self._current_language

    def has_translation(self, key: LiteralString) -> bool:
        """Whether the key exists in the current language or the default language."""
        return key in self._current_translations

    def translate(self, key: LiteralString, **kwargs: object) -> str:
        """Return a string in the current language, falling back to zh_CN and then the key.

        Missing arguments or formatting errors leave the template unformatted.
        """
        text = self._current_translations[key]
        if not kwargs:
            return text
        try:
            return text.format(**kwargs)
        except Exception:
            return text

    def lazy_translate(self, key: LiteralString, **kwargs: TranslationParam) -> LocalizedText:
        """Bind the key and arguments to this instance without fixing the language.

        Pass strings and integers for literal values and LocalizedText for labels
        that should follow their own Lang instance when the message is rendered.
        """
        return LocalizedText(self, key, tuple(kwargs.items()))


@dataclass(frozen=True, slots=True)
class LocalizedText:
    """Immutable message created by ``tr_lazy`` or ``Lang.lazy_translate``.

    Equality and hashing use the bound instance, key and argument tuple, not the
    rendered text. Use ``resolve()`` or ``str(message)`` where a string is required.
    """

    _lang: Lang
    key: LiteralString
    params: tuple[tuple[str, TranslationParam], ...]

    @property
    def available(self) -> bool:
        return self._lang.has_translation(self.key)

    def resolve(self) -> str:
        """Render using the bound instance's current language on every call."""
        if not self.params:
            return self._lang.translate(self.key)
        return self._lang.translate(self.key, **dict(self.params))

    @override
    def __str__(self) -> str:
        return self.resolve()


lang = Lang()
tr = lang.translate
tr_lazy = lang.lazy_translate
