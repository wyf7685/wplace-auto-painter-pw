from pathlib import Path
from typing import LiteralString, override

from app.i18n import TranslatableEnum
lazy from app import const

__all__ = ["SECTIONS", "Section"]


class Section(TranslatableEnum, tr_prefix="config"):
    GLOBAL = "global"
    USERS = "users"

    @property
    def config_file(self) -> Path:
        return const.GLOBAL_CONFIG_FILE if self is Section.GLOBAL else const.USERS_CONFIG_FILE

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
