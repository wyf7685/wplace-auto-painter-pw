import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from app.schemas import PurchaseChargeConfig, PurchaseMaxChargeConfig, WplaceUserInfo
from app.wplace.purchase import process_purchase
lazy from app.wplace.page import UserContext


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (PurchaseChargeConfig(type="charges", retain_droplets=500), (80, 99)),
        (PurchaseMaxChargeConfig(type="max_charges"), (70, 100)),
        (PurchaseMaxChargeConfig(type="max_charges", target_max=0), None),
        (PurchaseMaxChargeConfig(type="max_charges", target_max=104), None),
        (PurchaseMaxChargeConfig(type="max_charges", target_max=105), (70, 1)),
        (PurchaseMaxChargeConfig(type="max_charges", target_max=450), (70, 70)),
    ],
)
def test_purchase_respects_product_target_and_reserve(
    config: PurchaseChargeConfig | PurchaseMaxChargeConfig, expected: tuple[int, int] | None
) -> None:
    order = AsyncMock()
    context = cast(
        "UserContext",
        SimpleNamespace(
            user=SimpleNamespace(auto_purchase=config), log=SimpleNamespace(info=lambda _: None), post_purchase=order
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
    purchased = asyncio.run(process_purchase(context, user_info))
    assert purchased is (expected is not None)
    if expected is None:
        order.assert_not_awaited()
    else:
        order.assert_awaited_once_with(*expected)
