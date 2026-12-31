from typing import assert_never

lazy from app.schemas import PurchaseChargeConfig, PurchaseMaxChargeConfig, WplaceUserInfo

lazy from .page import UserContext

_MAX_CHARGES_PRODUCT = 70
_CHARGES_PRODUCT = 80


async def process_purchase(context: UserContext, user_info: WplaceUserInfo) -> bool:
    if context.user.auto_purchase is None:
        return False

    match context.user.auto_purchase:
        case PurchaseMaxChargeConfig(target_max=target, retain_droplets=retain):
            if target is not None and user_info.charges.max >= target:
                return False
            max_amount = (user_info.droplets - retain) // 500
            amount = min((target - user_info.charges.max) // 5, max_amount) if target is not None else max_amount
            if amount <= 0:
                return False
            context.log.info(
                "Auto-purchasing max charges: "
                f"current_max=<y>{user_info.charges.max}</>, target_max=<y>{target}</>, amount=<y>{amount}</>"
            )
            await context.post_purchase(_MAX_CHARGES_PRODUCT, amount)
            return True

        case PurchaseChargeConfig(retain_droplets=retain):
            amount = (user_info.droplets - retain) // 500
            if amount <= 0:
                return False
            context.log.info(
                f"Auto-purchasing charges: current=<y>{user_info.charges.count:.2f}</>, amount=<y>{amount}</>"
            )
            await context.post_purchase(_CHARGES_PRODUCT, amount)
            return True

        case x:
            assert_never(x)
