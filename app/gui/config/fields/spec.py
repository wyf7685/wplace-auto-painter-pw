from copy import deepcopy
from dataclasses import dataclass, field
from typing import Literal, LiteralString

from app.i18n import field_text_key
from app.schemas.fields import FieldKind, FieldPath, RawValue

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
        return field_text_key((*self.translation_path, *child_path), part)

    @property
    def label_key(self) -> LiteralString:
        return self.text_key("label")

    @property
    def help_key(self) -> LiteralString:
        return self.text_key("help")

    @property
    def placeholder_key(self) -> LiteralString:
        return self.text_key("placeholder")

    @property
    def default(self) -> RawValue:
        return deepcopy(self._default)

    def to_draft(self, value: RawValue) -> RawValue:
        """Decode a persisted value to its editor-friendly raw representation."""
        return to_draft(self, value)

    def to_config(self, raw: RawValue) -> RawValue:
        """Encode a raw draft value, rejecting invalid syntax without echoing it."""
        return to_config(self, raw)
