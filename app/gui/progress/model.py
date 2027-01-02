from dataclasses import dataclass

lazy from app.wplace.progress import PaintResources, PaintSnapshot


@dataclass(frozen=True, slots=True)
class AccountStatus:
    key: str
    identifier: str
    minimum: int | None
    snapshot: PaintSnapshot | None = None
    resources: PaintResources | None = None
    historical: bool = False
