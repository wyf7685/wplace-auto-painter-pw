import json
from pathlib import Path
from string import Formatter
from typing import LiteralString

import pytest

from app.const import assets
from app.gui.config.fields import GLOBAL_FIELD_BY_PATH
from app.i18n import Lang, lang
from app.schemas.errors import ValidationErrorCode


def _load_locale(language: str) -> dict[str, str]:
    loaded = json.loads((assets.locales / f"{language}.json").read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    assert all(isinstance(key, str) and isinstance(value, str) for key, value in loaded.items())
    return loaded


def _placeholders(template: str) -> set[str]:
    return {field_name for _, field_name, _, _ in Formatter().parse(template) if field_name is not None}


@pytest.fixture
def local_lang(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Lang:
    locales = {
        "zh_CN": {
            "label": "Default",
            "message": "Default: {field}",
            "fallback": "Fallback",
            "empty": "Default value",
            "empty_fallback": "",
        },
        "en_US": {"label": "English", "message": "English: {field}", "empty": ""},
        "lzh": {"label": "Classic"},
    }
    for code, translations in locales.items():
        (tmp_path / f"{code}.json").write_text(json.dumps(translations), encoding="utf-8")
    monkeypatch.setattr(assets, "locales", tmp_path)
    local = Lang()
    local.set_language(None)
    return local


def test_lazy_translation_tracks_its_own_language_and_keeps_stable_identity(local_lang: Lang) -> None:
    label = local_lang.lazy_translate("label")
    message = local_lang.lazy_translate("message", field=label)
    assert message.resolve() == "Default: Default"
    messages = {message: message.resolve()}

    local_lang.set_language("en_US")
    assert str(message) == message.resolve() == "English: English"
    equivalent = local_lang.lazy_translate("message", field=local_lang.lazy_translate("label"))
    assert messages[equivalent] == "Default: Default"


def test_nested_lazy_text_retains_independent_language(local_lang: Lang) -> None:
    inner = Lang()
    inner.set_language("en_US")
    message = local_lang.lazy_translate("message", field=inner.lazy_translate("label"))
    assert str(message) == "Default: English"
    inner.set_language("lzh")
    assert str(message) == "Default: Classic"
    local_lang.set_language("en_US")
    assert str(message) == "English: Classic"


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("label", "English"),
        ("empty", ""),
        ("fallback", "Fallback"),
        ("empty_fallback", ""),
        ("unknown", None),
    ],
)
def test_optional_translation_uses_the_same_fallback_as_visible_text(
    local_lang: Lang, key: LiteralString, expected: str | None
) -> None:
    local_lang.set_language("en_US")
    assert local_lang.has_translation(key) is (expected is not None)
    assert local_lang.translate(key) == (expected if expected is not None else key)


@pytest.mark.parametrize("content", [None, "{", "[]"])
def test_unavailable_locale_uses_default_language(local_lang: Lang, tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "en_US.json"
    if content is None:
        path.unlink()
    else:
        path.write_text(content, encoding="utf-8")
    local_lang.set_language("en_US")
    assert local_lang.translate("label") == "Default"


def test_locale_ignores_only_non_string_values(local_lang: Lang, tmp_path: Path) -> None:
    translations = {"label": "English", "fallback": 42}
    (tmp_path / "en_US.json").write_text(json.dumps(translations), encoding="utf-8")
    local_lang.set_language("en_US")
    assert local_lang.translate("label") == "English"
    assert local_lang.translate("fallback") == "Fallback"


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
