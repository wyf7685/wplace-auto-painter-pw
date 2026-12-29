from typing import LiteralString, override

import pytest

from app.i18n import TranslatableEnum
from tests.utils.i18n_enums import enum_keys
from tests.utils.i18n_keys import check_coverage, placeholders


def test_lazy_aliases_nested_fields_and_conditional_arguments() -> None:
    source = """lazy from app.i18n import tr as text, tr_lazy as later
key = "message.title" if enabled else "message.subtitle"
later(key, field=later("field.name"))
text("message.body", name=text("field.other"))
"""
    translations = {
        "message.title": "{field}",
        "message.subtitle": "{field} ({count})",
        "message.body": "{name}",
        "field.name": "Name",
        "field.unused": "Unused",
    }
    assert check_coverage([("widget.py", source)], translations, required=set(), optional=set()) == [
        "widget.py:3: message.subtitle missing arguments ['count']",
        "widget.py:4: missing field.other",
        "Unused field.unused",
    ]


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("app/view.py", 'from .i18n import tr as text\ntext("app.title")'),
        ("app/gui/__init__.py", 'lazy from ..i18n import tr_lazy\ntr_lazy("app.title")'),
        ("app/gui/view.py", 'from .. import i18n as messages\nmessages.lang.translate("app.title")'),
        ("app/gui/shell/view.py", 'from ...i18n import lang\nlang.lazy_translate("app.title")'),
    ],
)
def test_relative_translation_imports(path: str, source: str) -> None:
    assert check_coverage([(path, source)], {}, required=set(), optional=set()) == [f"{path}:2: missing app.title"]


def test_relative_imports_respect_the_containing_package() -> None:
    source = """from .i18n import tr, TranslatableEnum
from . import i18n
class Other(TranslatableEnum): pass
tr("other.title")
i18n.tr("other.label")
"""
    assert check_coverage([("app/gui/view.py", source)], {"other.title": "Title"}, required=set(), optional=set()) == [
        "Unused other.title"
    ]


def test_relative_enum_imports_are_discovered_without_translation_calls() -> None:
    source = """from ..i18n import TranslatableEnum as Base
def local():
    class Nested(Base, tr_prefix="nested"): pass
"""
    with pytest.raises(TypeError, match=r"app/gui/view.py:3: Nested must be a top-level enum"):
        check_coverage([("app/gui/view.py", source)], {}, required=set(), optional=set())


def test_optional_probes_do_not_exempt_unconditional_consumers() -> None:
    source = """import app.i18n as messages
if messages.lang.has_translation("app.hint"):
    messages.tr("app.hint")
messages.tr("app.label") if messages.lang.has_translation("app.label") else ""
messages.lang.lazy_translate(key="app.label")
"""
    assert check_coverage(
        [("widget.py", source)], {"app.extra": "Optional"}, required={"app.state"}, optional={"app.extra"}
    ) == ["Missing app.state", "widget.py:5: missing app.label"]


def test_indirect_labels_and_unresolved_key_construction() -> None:
    source = """from app.i18n import tr
labels = {1: "app.first", 2: "app.second"}
tr(labels[index])
tr(f"app.{external}")
tr(key)
path.with_name("config.json")
register("config.stale")
"""
    errors = check_coverage(
        [("widget.py", source)],
        {"app.first": "A", "app.stale": "B", "config.stale": "C"},
        required=set(),
        optional=set(),
        indirect_prefix={"widget.py": "app."},
    )
    assert "widget.py:2: missing app.second" in errors
    assert "widget.py:3: unresolved labels[index]" in errors
    assert any("widget.py:4: unresolved" in error and "external" in error for error in errors)
    assert "widget.py:5: unresolved key" in errors
    assert not any("config.json" in error for error in errors)
    assert [error for error in errors if error.startswith("Unused")] == ["Unused app.stale", "Unused config.stale"]


@pytest.mark.parametrize("expression", ["external()", "payload.key", "labels[index]", "other.text_key('label')"])
def test_unknown_sources_do_not_gain_trust_after_assignment(expression: str) -> None:
    source = f"""from app.i18n import tr
key = "known"
alias = key
key = {expression}
tr(alias)
tr(key)
tr({expression})
"""
    assert check_coverage([("widget.py", source)], {"known": "Text"}, required=set(), optional=set()) == [
        f"widget.py:6: unresolved {expression}",
        f"widget.py:7: unresolved {expression}",
    ]


def test_shadowing_and_conditional_reassignment_cannot_hide_unknown_keys() -> None:
    source = """from app.i18n import tr
key = "known"
def render(key: LiteralString):
    tr(key)
for key in values:
    tr(key)
if condition:
    key = external()
else:
    key = "known"
tr(key)
"""
    assert check_coverage([("widget.py", source)], {"known": "Text"}, required=set(), optional=set()) == [
        "widget.py:4: unresolved key",
        "widget.py:6: unresolved key",
        "widget.py:11: unresolved external()",
    ]


def test_match_cases_use_independent_bindings_and_merge_exhaustive_alternatives() -> None:
    source = """from app.i18n import tr
key = external()
match state:
    case 1:
        key = "first"
    case _:
        tr(key)
        key = "second"
tr(key)
"""
    assert check_coverage([("view.py", source)], {"first": "First"}, required=set(), optional=set()) == [
        "view.py:7: unresolved external()",
        "view.py:9: missing second",
    ]


@pytest.mark.parametrize("pattern", ['{"key": key}', "{**key}", "[*key]"])
def test_match_captures_shadow_outer_keys_in_guards_and_fallthrough(pattern: str) -> None:
    source = f"""from app.i18n import tr
key = "outer"
match data:
    case {pattern} if tr(key):
        tr(key)
    case _:
        tr(key)
"""
    assert check_coverage([("view.py", source)], {}, required=set(), optional=set()) == [
        "view.py:4: unresolved key",
        "view.py:5: unresolved key",
        "view.py:7: unresolved key",
    ]


def test_non_exhaustive_match_retains_the_unmatched_path() -> None:
    source = """from app.i18n import tr
key = "initial"
match state:
    case 1:
        key = "other"
tr(key)
"""
    assert check_coverage([("view.py", source)], {"other": "Other"}, required=set(), optional=set()) == [
        "view.py:6: missing initial"
    ]


@pytest.mark.parametrize("clause", ["except", "except*"])
def test_handlers_cannot_inherit_success_or_sibling_assignments(clause: str) -> None:
    source = f"""from app.i18n import tr
key = external()
try:
    operation()
    key = "success"
{clause} ValueError:
    tr(key)
    key = "handled"
{clause} TypeError:
    tr(key)
else:
    tr(key)
finally:
    tr(key)
    key = "final"
tr(key)
"""
    assert check_coverage([("view.py", source)], {"success": "OK"}, required=set(), optional=set()) == [
        "view.py:7: unresolved key",
        "view.py:10: unresolved key",
        "view.py:14: unresolved key",
        "view.py:16: missing final",
    ]


def test_exception_alias_shadows_key_and_successful_exits_keep_all_alternatives() -> None:
    source = """from app.i18n import tr
key = "initial"
try:
    operation()
except ValueError as key:
    tr(key)
    raise
except TypeError:
    key = "handled"
else:
    key = "success"
finally:
    cleanup()
tr(key)
"""
    assert check_coverage([("view.py", source)], {"handled": "Handled"}, required=set(), optional=set()) == [
        "view.py:6: unresolved key",
        "view.py:14: missing success",
    ]


def test_comprehension_target_shadows_the_alias_only_inside_the_expression() -> None:
    source = """from app.i18n import tr
key = "known"
items = [tr(key) for key in values]
tr(key)
"""
    assert check_coverage([("widget.py", source)], {"known": "Text"}, required=set(), optional=set()) == [
        "widget.py:3: unresolved key"
    ]


def test_indirect_keywords_are_collected_from_calls_only() -> None:
    source = """from app.i18n import tr
class Policy(Base, tr_prefix="album.policy"): pass
register(label_key="album.label")
register(label_key="album.missing")
"""
    assert check_coverage(
        [("widget.py", source)],
        {"album.label": "Label", "album.policy": "Unused"},
        required=set(),
        optional=set(),
        indirect_prefix={"widget.py": "album."},
    ) == ["widget.py:4: missing album.missing", "Unused album.policy"]


def test_indirect_inventory_is_local_to_opted_in_modules() -> None:
    source = """from app.i18n import tr
register("album.label")
def render(key: LiteralString):
    tr(key)
"""
    assert check_coverage(
        [("event.py", source), ("widget.py", source.replace("album.label", "album.stale"))],
        {"album.label": "Label", "album.stale": "Stale"},
        required=set(),
        optional=set(),
        indirect_prefix={"event.py": "album."},
    ) == ["widget.py:4: unresolved key", "Unused album.stale"]


def test_scanner_checks_every_literal_branch_and_reports_opaque_arguments() -> None:
    source = """from app.i18n import tr
if enabled:
    key = "first"
else:
    key = "second"
tr(key, name=name, extra=extra)
tr("second", **values)
tr(key="third")
"""
    translations = {"first": "{name}", "second": "{count}", "third": "{key}"}
    assert check_coverage([("widget.py", source)], translations, required=set(), optional=set()) == [
        "widget.py:6: second missing arguments ['count']",
        "widget.py:7: second unverified **kwargs for ['count']",
        "widget.py:8: third missing arguments ['key']",
    ]


@pytest.mark.parametrize("template", ["{}", "{0}", "{item.name}", "{item[0]}", "{v:{width}}", "{v!r}", "{v:02d}", "{"])
def test_rejects_non_named_or_malformed_fields(template: str) -> None:
    with pytest.raises(ValueError, match=r"simple named placeholder|Single '\{'"):
        placeholders(template)


def test_repeated_and_escaped_fields() -> None:
    assert placeholders("{{fixed}} {name} ({name})") == {"name"}


class _Empty(TranslatableEnum, tr_prefix="empty"):
    pass


class _Example(TranslatableEnum, tr_prefix="example"):
    FIRST = "first"
    SECOND = "second"

    def detail_tr_key(self) -> LiteralString | None:
        return "example.detail" if self is _Example.SECOND else None

    def othertr_key(self) -> str:
        return "unrelated"


@pytest.mark.parametrize(
    ("declaration", "base"),
    [
        ("lazy from app.i18n import TranslatableEnum as Base", "Base"),
        ("import app.i18n", "app.i18n.TranslatableEnum"),
        ("import app.i18n as messages", "messages.TranslatableEnum"),
        ("from app import i18n as messages", "messages.TranslatableEnum"),
    ],
)
def test_enum_only_module_reports_member_and_method(declaration: str, base: str) -> None:
    source = f'{declaration}\nclass _Example({base}, tr_prefix="example"): pass'
    errors = check_coverage(
        [(__name__.replace(".", "/") + ".py", source)],
        {"example.first": "{unexpected}", "example.second": "{count}"},
        required=set(),
        optional=set(),
        enum_arguments={"example.second": {"count"}, "example.removed": {"old"}},
    )
    assert set(errors) == {
        f"Missing example.detail: {__name__}._Example.SECOND.detail_tr_key()",
        f"{__name__}._Example.FIRST.tr_key(): example.first expected [], got ['unexpected']",
        "Unknown enum key contract: example.removed",
    }


def test_enum_methods_are_discovered_before_consumers_are_checked() -> None:
    consumer = """from app.i18n import tr
key = state.detail_tr_key() if selected else None
tr(key or state.tr_key())
tr(state.unknown_tr_key())
tr(state.detail_tr_key(flag))
"""
    declaration = 'from app.i18n import TranslatableEnum\nclass _Example(TranslatableEnum, tr_prefix="example"): pass'
    translations = {"example.first": "First", "example.second": "Second", "example.detail": "Detail"}
    assert check_coverage(
        [("view.py", consumer), (__name__.replace(".", "/") + ".py", declaration)],
        translations,
        required=set(),
        optional=set(),
    ) == ["view.py:4: unresolved state.unknown_tr_key()", "view.py:5: unresolved state.detail_tr_key(flag)"]


def test_empty_enums_cannot_hide_indirect_declarations() -> None:
    source = 'from app.i18n import TranslatableEnum\nclass _Empty(TranslatableEnum, tr_prefix="empty"): pass'
    with pytest.raises(TypeError, match=r"_Empty must declare enum members"):
        check_coverage([(__name__.replace(".", "/") + ".py", source)], {}, required=set(), optional=set())


def test_nested_enum_declarations_are_rejected_without_importing_the_module() -> None:
    source = """from app.i18n import TranslatableEnum, tr
class Unrelated: pass
def local():
    class Nested(TranslatableEnum, tr_prefix="nested"): pass
tr("example.missing")
"""
    with pytest.raises(TypeError, match=r"not_importable.py:4: Nested must be a top-level enum"):
        check_coverage([("not_importable.py", source)], {}, required=set(), optional=set())


def test_enum_import_failure_reports_declaration() -> None:
    source = 'from app.i18n import TranslatableEnum\nclass Missing(TranslatableEnum, tr_prefix="missing"): pass'
    with pytest.raises(ModuleNotFoundError, match="not_importable") as raised:
        check_coverage([("not_importable/__init__.py", source)], {}, required=set(), optional=set())
    assert raised.value.name == "not_importable"
    assert "While loading Missing at not_importable/__init__.py:2" in raised.value.__notes__


def test_enum_override_is_bound_once() -> None:
    class Custom(TranslatableEnum, tr_prefix="test"):
        VALUE = "value"

        @override
        def tr_key(self) -> LiteralString:
            return "custom.label"

    assert [key for key, _, _ in enum_keys(Custom)] == ["custom.label"]


def test_enum_rejects_extra_parameters_and_non_instance_methods() -> None:
    class WithArgument(TranslatableEnum, tr_prefix="test"):
        VALUE = "value"

        def label_tr_key(self, *, compact: bool = True) -> LiteralString:
            return "short" if compact else "long"

    class WithProperty(TranslatableEnum, tr_prefix="test"):
        VALUE = "value"

        @property
        def label_tr_key(self) -> LiteralString:
            raise AssertionError("Descriptors must not be evaluated")

    with pytest.raises(TypeError, match=r"WithArgument\.label_tr_key must take only self"):
        list(enum_keys(WithArgument))
    with pytest.raises(TypeError, match=r"WithProperty\.label_tr_key must be a synchronous instance method"):
        list(enum_keys(WithProperty))


@pytest.mark.parametrize("invalid", ["", "   ", 42])
def test_invalid_enum_keys_are_not_treated_as_absent(invalid: object) -> None:
    class Invalid(TranslatableEnum, tr_prefix="test"):
        VALUE = "value"

        def detail_tr_key(self) -> object:
            return invalid

    with pytest.raises(TypeError, match=r"Invalid\.VALUE\.detail_tr_key\(\) must return a nonempty translation key"):
        list(enum_keys(Invalid))


def test_key_method_failure_preserves_cause_and_reports_origin() -> None:
    class Broken(TranslatableEnum, tr_prefix="test"):
        VALUE = "value"

        def detail_tr_key(self) -> LiteralString:
            raise ValueError("Broken key")

    with pytest.raises(ValueError, match="Broken key") as raised:
        list(enum_keys(Broken))
    assert any("Broken.VALUE.detail_tr_key()" in note for note in raised.value.__notes__)
