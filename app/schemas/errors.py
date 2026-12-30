from typing import LiteralString

lazy from pydantic_core import PydanticCustomError

from app.i18n import TranslatableEnum


class ValidationErrorCode(TranslatableEnum, tr_prefix="config.validation"):
    IDENTIFIER_EMPTY = "identifier_empty"
    IDENTIFIER_DUPLICATE = "identifier_duplicate"
    TOKEN_EMPTY = "token_empty"  # noqa: S105
    TEMPLATE_FILE_ID_EMPTY = "template_file_id_empty"
    TEMPLATE_FILE_ID_INVALID = "template_file_id_invalid"
    COORDS_EMPTY = "coords_empty"
    COORDS_FORMAT = "coords_format"
    COORDS_TILE = "coords_tile"
    COORDS_PIXEL = "coords_pixel"
    SELECTED_AREA_ORIGIN = "selected_area_origin"
    SELECTED_AREA_SIZE = "selected_area_size"
    MAX_CHARGES_TOO_LOW = "max_charges_too_low"
    PROXY_HTTPS = "proxy_https"
    PROXY_SCHEME = "proxy_scheme"
    PROXY_HOST = "proxy_host"
    PROXY_PORT = "proxy_port"
    PROXY_COMPONENTS = "proxy_components"
    PROXY_CHARACTERS = "proxy_characters"
    PROXY_FORMAT = "proxy_format"

    def error(self, **context: object) -> PydanticCustomError:
        """Only pass public message arguments: error details can expose context."""
        return PydanticCustomError(self.value, _MESSAGES[self], context or None)


_MESSAGES: dict[ValidationErrorCode, LiteralString] = {
    ValidationErrorCode.IDENTIFIER_EMPTY: "identifier cannot be empty",
    ValidationErrorCode.IDENTIFIER_DUPLICATE: "duplicate user identifier(s): {names}",
    ValidationErrorCode.TOKEN_EMPTY: "token cannot be empty",
    ValidationErrorCode.TEMPLATE_FILE_ID_EMPTY: "template.file_id cannot be empty",
    ValidationErrorCode.TEMPLATE_FILE_ID_INVALID: "template.file_id must be a plain file name",
    ValidationErrorCode.COORDS_EMPTY: "Invalid coords: coordinates cannot be empty",
    ValidationErrorCode.COORDS_FORMAT: "Invalid coords: expected a Wplace share link or four integers",
    ValidationErrorCode.COORDS_TILE: "Invalid coords: tile coordinates must be between 0 and 2047",
    ValidationErrorCode.COORDS_PIXEL: "Invalid coords: pixel coordinates must be between 0 and 999",
    ValidationErrorCode.SELECTED_AREA_ORIGIN: "selected_area x/y must be >= 0",
    ValidationErrorCode.SELECTED_AREA_SIZE: "selected_area width/height must be > 0",
    ValidationErrorCode.MAX_CHARGES_TOO_LOW: "max_paint_charges must be >= min_paint_charges",
    ValidationErrorCode.PROXY_HTTPS: "invalid proxy URL: https",
    ValidationErrorCode.PROXY_SCHEME: "invalid proxy URL: scheme",
    ValidationErrorCode.PROXY_HOST: "invalid proxy URL: host",
    ValidationErrorCode.PROXY_PORT: "invalid proxy URL: port",
    ValidationErrorCode.PROXY_COMPONENTS: "invalid proxy URL: components",
    ValidationErrorCode.PROXY_CHARACTERS: "invalid proxy URL: characters",
    ValidationErrorCode.PROXY_FORMAT: "invalid proxy URL: format",
}
