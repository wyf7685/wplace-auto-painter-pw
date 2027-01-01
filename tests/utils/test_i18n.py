import json
from pathlib import Path
from typing import LiteralString, cast

import pytest

from app import assets
from app.gui.config.fields import GLOBAL_FIELD_BY_PATH, GLOBAL_FIELD_GROUPS, USER_FIELD_BY_PATH, USER_FIELD_GROUPS
from app.gui.update import UPDATE_BUTTON_ACTION_MAP, UPDATE_TARGET_STATES, UpdateAction, UpdatePhase, UpdateState
from app.i18n import Lang, LanguageCode, TranslatableEnum, lang
from app.schemas.errors import ValidationErrorCode
from app.schemas.fields import FieldKind
from app.update import UpdateErrorCode
from tests.utils.i18n_keys import application_sources, check_coverage, placeholders

# Every other enum key must render without arguments.
_ENUM_ARGUMENTS = {
    "config.validation.identifier_duplicate": {"identifier"},
    "update.action.download": {"version"},
    "update.state.available": {"version"},
    "update.state.downloading": {"percent"},
    "update.state.ready": {"version"},
    "update.intermediate.available": {"version", "latest"},
    "update.intermediate.downloading": {"version", "latest", "percent"},
    "update.intermediate.verifying": {"version", "latest"},
    "update.intermediate.ready": {"version", "latest"},
    "update.intermediate.applying": {"version", "latest"},
    "update.error.http_status": {"status"},
    "update.error.insufficient_space": {"required", "available"},
}


def _load_locale(language: str) -> dict[str, str]:
    loaded = json.loads((assets.ROOT / assets.LOCALES / f"{language}.json").read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    assert all(isinstance(key, str) and isinstance(value, str) for key, value in loaded.items())
    return loaded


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
    monkeypatch.setattr(assets, "ROOT", tmp_path)
    directory = tmp_path / assets.LOCALES
    directory.mkdir()
    for code, translations in locales.items():
        (directory / f"{code}.json").write_text(json.dumps(translations), encoding="utf-8")

    local = Lang()
    local.set_language(None)
    return local


def test_lazy_translation_tracks_its_own_language_and_keeps_stable_identity(local_lang: Lang) -> None:
    label = local_lang.lazy_translate("label")
    message = local_lang.lazy_translate("message", field=label)
    assert message.resolve() == "Default: Default"
    messages = {message: message.resolve()}

    assert local_lang.set_language("en_US") is LanguageCode.EN_US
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
    path = tmp_path / assets.LOCALES / "en_US.json"
    if content is None:
        path.unlink()
    else:
        path.write_text(content, encoding="utf-8")
    local_lang.set_language("en_US")
    assert local_lang.translate("label") == "Default"


def test_locale_ignores_only_non_string_values(local_lang: Lang, tmp_path: Path) -> None:
    translations = {"label": "English", "fallback": 42}
    (tmp_path / assets.LOCALES / "en_US.json").write_text(json.dumps(translations), encoding="utf-8")
    local_lang.set_language("en_US")
    assert local_lang.translate("label") == "English"
    assert local_lang.translate("fallback") == "Fallback"


def test_translation_prefix_is_local_to_each_enum_with_a_shared_mixin() -> None:
    class Mixin:
        def title_tr_key(self) -> LiteralString:
            return "shared.title"

    class First(Mixin, TranslatableEnum, tr_prefix="first"):
        ITEM = "item"

    class Second(Mixin, TranslatableEnum, tr_prefix="second"):
        ITEM = "item"

    assert First.ITEM.tr_key() == "first.item"
    assert Second.ITEM.tr_key() == "second.item"
    assert First.ITEM.title_tr_key() == Second.ITEM.title_tr_key() == "shared.title"


@pytest.mark.parametrize("prefix", ["", "   ", 42])
def test_translation_enum_rejects_invalid_prefix(prefix: object) -> None:
    with pytest.raises(TypeError, match="InvalidPrefix requires a nonempty string tr_prefix"):

        class InvalidPrefix(TranslatableEnum, tr_prefix=cast("LiteralString", prefix)):
            ITEM = "item"


def test_intermediate_translation_enum_cannot_hide_members() -> None:
    class Base(TranslatableEnum, tr_prefix="base"):
        pass

    with pytest.raises(TypeError, match="must inherit directly"):

        class Indirect(Base, tr_prefix="indirect"):
            ITEM = "item"


def test_supported_languages_match_config_choices_and_locale_files() -> None:
    assert GLOBAL_FIELD_BY_PATH[("language",)].choices == tuple(code.value for code in lang.supported_languages)

    locales = {language: _load_locale(language) for language in lang.supported_languages}
    base = locales[LanguageCode.ZH_CN]
    assert base
    for language, translations in locales.items():
        assert translations.keys() == base.keys(), language
        for code in lang.supported_languages:
            choice_key = code.tr_key()
            assert translations[choice_key] == locales[code][choice_key], (language, choice_key)
        for key, base_value in base.items():
            value = translations[key]
            assert value.strip(), (language, key)
            assert placeholders(value) == placeholders(base_value), (language, key)


@pytest.fixture(params=lang.supported_languages)
def translations(request: pytest.FixtureRequest) -> dict[str, str]:
    return _load_locale(request.param)


def test_application_translation_coverage() -> None:
    required: set[str] = {
        spec.text_key("label") for spec in (*GLOBAL_FIELD_BY_PATH.values(), *USER_FIELD_BY_PATH.values())
    }
    optional: set[str] = set()
    for group in (*GLOBAL_FIELD_GROUPS.values(), *USER_FIELD_GROUPS.values()):
        for spec in group:
            optional.add(spec.text_key("help"))
            if spec.kind is FieldKind.PURCHASE:
                required.update(spec.choice_labels)
            elif spec.kind not in {FieldKind.BOOL, FieldKind.COLORS, FieldKind.ENUM}:
                optional.add(spec.text_key("placeholder"))

    purchase = USER_FIELD_BY_PATH[("auto_purchase",)]
    for name in ("target_max", "retain_droplets"):
        required.add(purchase.text_key("label", name))
        optional.add(purchase.text_key("help", name))
        optional.add(purchase.text_key("placeholder", name))

    errors = check_coverage(
        application_sources(),
        _load_locale("zh_CN"),
        required=required,
        optional=optional,
        enum_arguments=_ENUM_ARGUMENTS,
    )
    assert not errors, "\n".join(errors)


def test_field_labels_need_no_arguments(translations: dict[str, str]) -> None:
    for key, value in translations.items():
        if key.startswith(("config.fields.", "config.choice.")):
            assert not placeholders(value), key


def test_update_has_complete_messages(translations: dict[str, str]) -> None:
    assert set(UPDATE_BUTTON_ACTION_MAP) == set(UpdateState)
    assert set(UPDATE_BUTTON_ACTION_MAP.values()) | {UpdateAction.VERIFYING} == set(UpdateAction)
    for phase in (*UpdateState, *UpdatePhase):
        template = translations[phase.tr_key()]
        assert template.format(version="1.0", latest="2.0", percent=50).strip()
        intermediate = phase.intermediate_tr_key()
        if phase in UPDATE_TARGET_STATES or phase is UpdatePhase.VERIFYING:
            assert intermediate is not None
            assert translations[intermediate].format(version="1.0", latest="2.0", percent=50).strip()
        else:
            assert intermediate is None
    for action in UpdateAction:
        assert translations[action.tr_key()].format(version="1.0").strip()
    for code in UpdateErrorCode:
        template = translations[code.tr_key()]
        assert template.format(status=503, required="2.00 GiB", available="1.00 GiB").strip(), code


def test_validation_errors_have_complete_messages(translations: dict[str, str]) -> None:
    for code in ValidationErrorCode:
        key = code.tr_key()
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
