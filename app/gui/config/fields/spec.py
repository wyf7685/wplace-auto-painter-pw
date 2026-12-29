from copy import deepcopy
from dataclasses import dataclass, field
from typing import Literal, LiteralString

from app.schemas.fields import FieldKind, FieldPath, RawValue
lazy from app.i18n import LocalizedText, lang, tr, tr_lazy

from .codecs import to_config, to_draft


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """One editable model leaf and its UI-facing raw/config codecs.

    ``choices`` contains model values; ``choice_labels`` contains display translation
    keys in the same order. Translation keys must never be serialized as values.

    ``default`` is an isolated raw-draft value. ``to_draft`` decodes the JSON/model
    representation without discarding malformed values; ``to_config`` encodes a
    draft value and raises ``ValueError`` for malformed user input.
    """

    path: FieldPath
    kind: FieldKind
    scope: Literal["global", "user"]
    choices: tuple[LiteralString, ...] = ()
    choice_labels: tuple[LiteralString, ...] = ()
    persisted: bool = True
    nullable: bool = False
    required: bool = False
    trim: bool = True
    _default: RawValue = field(default=None, repr=False)

    @property
    def translation_path(self) -> FieldPath:
        return ("users", *self.path) if self.scope == "user" else self.path

    def text_key(self, part: Literal["label", "help", "placeholder"], *child_path: LiteralString) -> LiteralString:
        return f"config.fields.{'.'.join(self.translation_path + child_path)}.{part}"

    def label(self, *child_path: LiteralString) -> LocalizedText:
        return tr_lazy(self.text_key("label", *child_path))

    def help_text(self, *child_path: LiteralString) -> LocalizedText:
        return tr_lazy(self.text_key("help", *child_path))

    def placeholder(self, *child_path: LiteralString) -> str:
        key = self.text_key("placeholder", *child_path)
        return tr(key) if lang.has_translation(key) else ""

    def choice_text(self, value: str) -> str:
        try:
            index = self.choices.index(value)
        except ValueError:
            return tr("config.value.unknown", value=value)
        return tr(self.choice_labels[index])

    @property
    def default(self) -> RawValue:
        return deepcopy(self._default)

    def to_draft(self, value: RawValue) -> RawValue:
        """Decode a persisted value to its editor-friendly raw representation."""
        return to_draft(self, value)

    def to_config(self, raw: RawValue) -> RawValue:
        """Encode a raw draft value, rejecting invalid syntax without echoing it."""
        return to_config(self, raw)
