import hashlib
from typing import IO, Self

from pydantic import BaseModel, Field


class HelperDigest(BaseModel):
    size: int = Field(strict=True, gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def from_stream(cls, stream: IO[bytes]) -> Self:
        digest = hashlib.sha256()
        size = 0
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
        return cls(size=size, sha256=digest.hexdigest())


class HelperBuildInfo(BaseModel):
    update_helper: HelperDigest
