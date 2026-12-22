import base64
import datetime as dt

from pydantic import BaseModel, ConfigDict, Field, field_validator


class TokenPayload(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    user_id: int = Field(alias="userId")
    session_id: str = Field(alias="sessionId")
    iss: str
    exp: int
    iat: int

    @field_validator("exp", "iat")
    @classmethod
    def validate_timestamp(cls, value: int) -> int:
        try:
            dt.datetime.fromtimestamp(value, dt.UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("timestamp must be representable as a UTC datetime") from exc
        return value

    @property
    def expires_at(self) -> dt.datetime:
        return dt.datetime.fromtimestamp(self.exp, dt.UTC)


def is_token_expired(token: str, ahead_secs: int = 60) -> bool:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return True
        payload_b64 = parts[1]
        if rem := len(payload_b64) % 4:
            payload_b64 += "=" * (4 - rem)
        payload = TokenPayload.model_validate_json(base64.urlsafe_b64decode(payload_b64).decode())
        return (payload.expires_at - dt.datetime.now(dt.UTC)).total_seconds() < ahead_secs
    except Exception:
        return True
