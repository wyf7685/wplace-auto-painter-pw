lazy from qfluentwidgets import Theme, qconfig, setTheme

lazy from app.config import GlobalConfig, ThemeMode
lazy from app.const import GLOBAL_CONFIG_FILE
lazy from app.log import logger


def resolve_theme(mode: ThemeMode) -> Theme:
    match mode:
        case ThemeMode.LIGHT:
            return Theme.LIGHT
        case ThemeMode.DARK:
            return Theme.DARK
        case ThemeMode.AUTO:
            return Theme.AUTO


def apply_theme(mode: ThemeMode) -> Theme:
    theme = resolve_theme(mode)
    if qconfig.themeMode.value != theme:
        setTheme(theme)
    return theme


def apply_configured_theme() -> Theme:
    try:
        mode = GlobalConfig.load().theme
    except Exception:
        logger.exception(
            "Failed to read application theme setting; config_file={!s}; falling back to auto theme",
            GLOBAL_CONFIG_FILE,
        )
        mode = ThemeMode.AUTO
    return apply_theme(mode)
