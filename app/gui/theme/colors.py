from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

type SemanticTone = Literal["neutral", "info", "success", "warning", "error"]
type BannerKind = Literal["neutral", "info", "warning", "error"]


@dataclass(frozen=True, slots=True)
class ColorPair:
    light: str
    dark: str


@dataclass(frozen=True, slots=True)
class PillPalette:
    dot: ColorPair
    fg: ColorPair
    bg: ColorPair


@dataclass(frozen=True, slots=True)
class BannerPalette:
    fg: ColorPair
    bg: ColorPair
    border: ColorPair


# Cool-gray neutral text and structural tokens shared across custom GUI widgets.
TEXT_PRIMARY: Final = ColorPair("#1f2328", "#e6edf3")
TEXT_MUTED: Final = ColorPair("#57606a", "#9ca3af")
DIVIDER: Final = ColorPair("rgba(0, 0, 0, 0.10)", "rgba(255, 255, 255, 0.12)")
DIVIDER_SUBTLE: Final = ColorPair("rgba(0, 0, 0, 0.07)", "rgba(255, 255, 255, 0.08)")
SURFACE_SUBTLE: Final = ColorPair("rgba(0, 0, 0, 0.024)", "rgba(255, 255, 255, 0.035)")
BORDER_SUBTLE: Final = ColorPair("rgba(0, 0, 0, 0.08)", "rgba(255, 255, 255, 0.09)")

# Validation error highlights shared by form controls, badges, and banners.
ERROR_ACCENT: Final = ColorPair("#B42318", "#FF99A4")
ERROR_BORDER: Final = ColorPair("#D97770", "#C5747D")

PILLS: Final[Mapping[SemanticTone, PillPalette]] = {
    "neutral": PillPalette(
        dot=ColorPair("#6b7280", "#9ca3af"),
        fg=ColorPair("#4b5563", "#d1d5db"),
        bg=ColorPair("rgba(0, 0, 0, 0.045)", "rgba(255, 255, 255, 0.065)"),
    ),
    "info": PillPalette(
        dot=ColorPair("#0284c7", "#38bdf8"),
        fg=ColorPair("#075985", "#bae6fd"),
        bg=ColorPair("rgba(14, 165, 233, 0.14)", "rgba(14, 165, 233, 0.18)"),
    ),
    "success": PillPalette(
        dot=ColorPair("#059669", "#34d399"),
        fg=ColorPair("#065f46", "#a7f3d0"),
        bg=ColorPair("rgba(16, 185, 129, 0.13)", "rgba(16, 185, 129, 0.18)"),
    ),
    "warning": PillPalette(
        dot=ColorPair("#d97706", "#fbbf24"),
        fg=ColorPair("#92400e", "#fde68a"),
        bg=ColorPair("rgba(245, 158, 11, 0.14)", "rgba(245, 158, 11, 0.18)"),
    ),
    "error": PillPalette(
        dot=ERROR_ACCENT,
        fg=ColorPair("#912018", "#fecdd3"),
        bg=ColorPair("rgba(232, 90, 100, 0.13)", "rgba(232, 90, 100, 0.18)"),
    ),
}

BANNERS: Final[Mapping[BannerKind, BannerPalette]] = {
    "neutral": BannerPalette(
        fg=TEXT_PRIMARY,
        bg=ColorPair("rgba(0, 0, 0, 0.03)", "rgba(255, 255, 255, 0.045)"),
        border=ColorPair("rgba(0, 0, 0, 0.09)", "rgba(255, 255, 255, 0.10)"),
    ),
    "info": BannerPalette(
        fg=ColorPair("#075985", "#bae6fd"),
        bg=ColorPair("rgba(14, 165, 233, 0.08)", "rgba(14, 165, 233, 0.14)"),
        border=ColorPair("rgba(2, 132, 199, 0.28)", "rgba(56, 189, 248, 0.30)"),
    ),
    "warning": BannerPalette(
        fg=ColorPair("#78350f", "#fde68a"),
        bg=ColorPair("rgba(245, 158, 11, 0.08)", "rgba(245, 158, 11, 0.12)"),
        border=ColorPair("rgba(217, 119, 6, 0.26)", "rgba(251, 191, 36, 0.28)"),
    ),
    "error": BannerPalette(
        fg=ERROR_ACCENT,
        bg=ColorPair("rgba(217, 45, 32, 0.065)", "rgba(232, 90, 100, 0.14)"),
        border=ColorPair("rgba(217, 119, 112, 0.45)", "rgba(255, 153, 164, 0.34)"),
    ),
}
