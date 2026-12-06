from aiogram.filters.callback_data import CallbackData


class MenuCb(CallbackData, prefix="mn"):
    action: str  # home | plans | subs | trial | reseller | support | catalog | players | search


class PlanListCb(CallbackData, prefix="pl"):
    page: int


class PlanDetailCb(CallbackData, prefix="pd"):
    plan_id: int


class BuyPlanCb(CallbackData, prefix="bp"):
    plan_id: int


class ResellerPackListCb(CallbackData, prefix="rl"):
    page: int


class ResellerPackDetailCb(CallbackData, prefix="rd"):
    pack_id: int


class BuyPackCb(CallbackData, prefix="bk"):
    pack_id: int


class ResellerActionCb(CallbackData, prefix="ra"):
    action: str  # gen | clients | renew


class AccountStatusCb(CallbackData, prefix="as"):
    account_id: int


class OrderCheckCb(CallbackData, prefix="oc"):
    order_id: int


class OrderNotifyAdminCb(CallbackData, prefix="on"):
    order_id: int


class OrderCancelCb(CallbackData, prefix="ox"):
    order_id: int


class AdminActionCb(CallbackData, prefix="ad"):
    action: str  # home | pending | stock | plans | broadcast


class AdminOrderCb(CallbackData, prefix="ao"):
    action: str  # approve | reject
    order_id: int
