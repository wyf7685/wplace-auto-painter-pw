from typing import LiteralString, override

from app.i18n import TranslatableEnum

__all__ = ["SECTIONS", "Section"]


class Section(TranslatableEnum, tr_prefix="config"):
    GLOBAL = "global"
    USERS = "users"

    @override
    def tr_key(self) -> LiteralString:
        return super().tr_key() + ".title"

    def reload_tr_key(self) -> LiteralString:
        return f"config.reload.{self.value}"

    def reload_confirm_tr_key(self) -> LiteralString:
        return f"config.reload.confirm.{self.value}"

    def save_tr_key(self) -> LiteralString:
        return f"config.save.{self.value}"


SECTIONS = tuple(Section)
