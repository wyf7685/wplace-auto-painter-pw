import json
from string import Formatter

import pytest

from app.const import assets
from app.gui.config.fields import GLOBAL_FIELD_BY_PATH
from app.i18n import Lang, lang, tr_lazy
from app.schemas.errors import ValidationErrorCode


def _load_locale(language: str) -> dict[str, str]:
    loaded = json.loads((assets.locales / f"{language}.json").read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    assert all(isinstance(key, str) and isinstance(value, str) for key, value in loaded.items())
    return loaded


def _placeholders(template: str) -> set[str]:
    return {field_name for _, field_name, _, _ in Formatter().parse(template) if field_name is not None}


def test_lazy_translation_tracks_its_own_language_and_keeps_stable_identity() -> None:
    local = Lang()
    local.set_language("zh_CN")
    label = local.lazy_translate("config.fields.browser.label")
    message = local.lazy_translate("config.validation.unknown_choice", field=label)
    original = message.resolve()
    assert original == local.translate("config.validation.unknown_choice", field=local.translate(label.key))
    messages = {message: original}

    local.set_language("en_US")
    expected = local.translate("config.validation.unknown_choice", field=local.translate(label.key))
    assert original != expected
    assert str(message) == message.resolve() == expected
    assert messages[local.lazy_translate(message.key, field=local.lazy_translate(label.key))] == original


def test_nested_lazy_text_retains_independent_language() -> None:
    local = Lang()
    local.set_language("en_US" if lang.get_language() != "en_US" else "zh_CN")
    label = local.lazy_translate("config.fields.browser.label")
    message = tr_lazy("config.validation.unknown_choice", field=label)
    assert str(label) != lang.translate(label.key)
    assert f"{message}" == lang.translate(message.key, field=local.translate(label.key))


def test_supported_languages_match_config_choices_and_locale_files() -> None:
    assert GLOBAL_FIELD_BY_PATH[("language",)].choices == lang.supported_languages

    locales = {language: _load_locale(language) for language in lang.supported_languages}
    base = locales["zh_CN"]
    assert base
    for language, translations in locales.items():
        assert translations.keys() == base.keys(), language
        for code in lang.supported_languages:
            choice_key = f"config.choice.language.{code.lower()}"
            assert translations[choice_key] == locales[code][choice_key], (language, choice_key)
        for key, base_value in base.items():
            value = translations[key]
            assert value.strip(), (language, key)
            assert _placeholders(value) == _placeholders(base_value), (language, key)


@pytest.mark.parametrize("language", lang.supported_languages)
def test_validation_errors_have_complete_messages(language: str) -> None:
    translations = _load_locale(language)
    for code in ValidationErrorCode:
        key = f"config.validation.{code.value}"
        template = translations[key]
        if code is ValidationErrorCode.IDENTIFIER_DUPLICATE:
            error = code.error(names="sample-user")
            assert "sample-user" in str(error)
            assert "sample-user" in template.format(identifier="sample-user")
        else:
            error = code.error()
            assert template.format().strip(), key
        assert error.type == code.value
        assert str(error).strip(), code
        assert "{" not in str(error), code


@pytest.mark.parametrize(
    ("english", "chinese", "expected"),
    [
        ("English", "Fallback", "English"),
        ("", "Fallback", "Fallback"),
        (None, "Fallback", "Fallback"),
        (None, None, None),
    ],
)
def test_optional_translation_uses_the_same_fallback_as_visible_text(
    monkeypatch: pytest.MonkeyPatch, english: str | None, chinese: str | None, expected: str | None
) -> None:
    key = "config.fields.proxy.help"
    monkeypatch.setattr(lang, "_current_language", "en_US")
    monkeypatch.setattr(
        Lang,
        "_translations",
        {
            "en_US": {key: english} if english is not None else {},
            "zh_CN": {key: chinese} if chinese is not None else {},
        },
    )

    assert lang.has_translation(key) is (expected is not None)
    assert lang.translate(key) == (expected if expected is not None else key)
