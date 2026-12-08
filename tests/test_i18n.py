import pytest

from app.i18n import Lang, lang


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
