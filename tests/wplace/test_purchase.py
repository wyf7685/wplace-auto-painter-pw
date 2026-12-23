import asyncio
import contextlib
from types import SimpleNamespace
from typing import Literal, cast
lazy from collections.abc import AsyncGenerator

import pytest

import app.wplace.purchase as purchase_module
from app.exception import FetchFailed, TokenExpired
from app.schemas import PurchaseMaxChargeConfig, WplaceUserInfo
from app.wplace.purchase import WPLACE_APP_URL, WPLACE_PURCHASE_API_URL, _post_purchase
lazy from app.wplace.page import UserContext


class FakePage:
    def __init__(self, result: object) -> None:
        self.result = result
        self.goto_call: tuple[str, dict[str, object]] | None = None
        self.evaluate_call: tuple[str, object] | None = None

    async def goto(self, url: str, **kwargs: object) -> None:
        self.goto_call = (url, kwargs)

    async def evaluate(self, script: str, payload: object) -> object:
        self.evaluate_call = (script, payload)
        return self.result


class FakeUserContext:
    def __init__(self, page: FakePage) -> None:
        self.page = page

    @contextlib.asynccontextmanager
    async def new_page(self, *, close_others: bool = True) -> AsyncGenerator[FakePage]:
        assert not close_others
        yield self.page


def run_post_purchase(
    result: object,
    purchase_type: Literal["max_charges", "charges"] = "charges",
) -> FakePage:
    page = FakePage(result)
    context = cast("UserContext", FakeUserContext(page))
    asyncio.run(_post_purchase(context, purchase_type, 3))
    return page


@pytest.mark.parametrize(
    ("purchase_type", "product_id"),
    [("max_charges", 70), ("charges", 80)],
)
def test_post_purchase_uses_browser_fetch_contract(
    purchase_type: Literal["max_charges", "charges"],
    product_id: int,
) -> None:
    page = run_post_purchase({"status": 200, "body": "", "cfMitigated": None}, purchase_type)

    assert page.goto_call == (
        WPLACE_APP_URL,
        {"timeout": 60_000, "wait_until": "domcontentloaded"},
    )
    assert page.evaluate_call is not None
    script, payload = page.evaluate_call
    assert 'method: "POST"' in script
    assert 'credentials: "include"' in script
    assert "JSON.stringify({product})" in script
    assert "Content-Type" not in script
    assert payload == {
        "url": WPLACE_PURCHASE_API_URL,
        "product": {"id": product_id, "amount": 3},
    }


def test_post_purchase_stops_on_expired_token() -> None:
    with pytest.raises(TokenExpired, match="expired during purchase"):
        run_post_purchase({"status": 401, "body": "", "cfMitigated": None})


def test_post_purchase_reports_cloudflare_challenge() -> None:
    with pytest.raises(FetchFailed, match="challenged by Cloudflare"):
        run_post_purchase({"status": 403, "body": "challenge", "cfMitigated": "challenge"})


@pytest.mark.parametrize(("target", "expected_amount"), [(None, 100), (0, 0), (104, 0), (105, 1), (450, 70)])
def test_max_charge_purchase_respects_target(
    monkeypatch: pytest.MonkeyPatch, target: int | None, expected_amount: int
) -> None:
    context = cast(
        "UserContext",
        SimpleNamespace(
            user=SimpleNamespace(auto_purchase=PurchaseMaxChargeConfig(type="max_charges", target_max=target)),
            log=SimpleNamespace(info=lambda _: None),
        ),
    )
    user_info = WplaceUserInfo.model_validate(
        {
            "charges": {"cooldownMs": 2_000, "count": 30, "max": 100},
            "droplets": 50_000,
            "extraColorsBitmap": 0,
            "flagsBitmap": "",
            "id": 123,
            "level": 1,
            "name": "Painter",
            "pixelsPainted": 0,
            "timeoutUntil": "2026-01-01T00:00:00Z",
        }
    )
    orders: list[tuple[str, int]] = []

    async def record_purchase(_context: UserContext, purchase_type: str, amount: int) -> None:
        orders.append((purchase_type, amount))

    monkeypatch.setattr(purchase_module, "_post_purchase", record_purchase)

    purchased = asyncio.run(purchase_module.process_purchase(context, user_info))

    assert purchased is (expected_amount > 0)
    assert orders == ([("max_charges", expected_amount)] if expected_amount else [])
