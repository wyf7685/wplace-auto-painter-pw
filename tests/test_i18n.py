import json

import pytest

from app.const import assets
from app.i18n import Lang, lang
from app.schemas.errors import ValidationErrorCode


@pytest.mark.parametrize("language", lang.supported_languages)
def test_validation_errors_have_complete_messages(language: str) -> None:
    translations = json.loads((assets.locales / f"{language}.json").read_text(encoding="utf-8"))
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
