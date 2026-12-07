from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.callbacks import (
    AccountStatusCb,
    AdminActionCb,
    BuyPackCb,
    BuyPlanCb,
    MenuCb,
    OrderCancelCb,
    OrderCheckCb,
    OrderNotifyAdminCb,
    PlanDetailCb,
    PlanListCb,
    ResellerActionCb,
    ResellerPackDetailCb,
    ResellerPackListCb,
)
from bot.config import settings
from bot.models import Plan, ResellerPackage

PAGE_SIZE = 8


def _trunc(text: str, limit: int = 25) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _is_telegram_safe_url(url: str) -> bool:
    low = (url or "").strip().lower()
    if not low.startswith(("https://", "http://")):
        return False
    return not any(h in low for h in ("//localhost", "//127.0.0.1", "//0.0.0.0"))


def main_menu_keyboard(telegram_id: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="📺 Planos IPTV",
                callback_data=PlanListCb(page=1).pack(),
            )
        ],
        [
            InlineKeyboardButton(
                text="⚡ Teste Grátis 6h",
                callback_data=MenuCb(action="trial").pack(),
            )
        ],
        [
            InlineKeyboardButton(
                text="🎬 Catálogo",
                callback_data=MenuCb(action="catalog").pack(),
            ),
            InlineKeyboardButton(
                text="📱 Players",
                callback_data=MenuCb(action="players").pack(),
            ),
        ],
        [
            InlineKeyboardButton(
                text="🤝 Área Revendedor",
                callback_data=MenuCb(action="reseller").pack(),
            )
        ],
        [
            InlineKeyboardButton(
                text="WebPainel",
                callback_data=MenuCb(action="web_auth").pack(),
            ),
            InlineKeyboardButton(
                text="📲 Baixar APK",
                callback_data=MenuCb(action="download_apk").pack(),
            ),
        ],
        [
            InlineKeyboardButton(
                text="📦 Meus Acessos",
                callback_data=MenuCb(action="subs").pack(),
            ),
            InlineKeyboardButton(
                text="💬 Suporte",
                callback_data=MenuCb(action="support").pack(),
            ),
        ],
    ]
    if telegram_id == settings.ADMIN_TELEGRAM_ID:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🛡️ Painel Admin",
                    callback_data=AdminActionCb(action="home").pack(),
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def plans_keyboard(plans: list[Plan], page: int, total_pages: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for p in plans:
        price = f"R${p.price_cents / 100:.2f}".replace(".", ",")
        label = _trunc(f"📺 {p.name[:11]} • {price}", 25)
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=PlanDetailCb(plan_id=p.id).pack(),
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 1:
            nav.append(
                InlineKeyboardButton(text="⬅️ Ant.", callback_data=PlanListCb(page=page - 1).pack())
            )
        nav.append(
            InlineKeyboardButton(
                text=f"📄 {page}/{total_pages}",
                callback_data=PlanListCb(page=page).pack(),
            )
        )
        if page < total_pages:
            nav.append(
                InlineKeyboardButton(text="Próx. ➡️", callback_data=PlanListCb(page=page + 1).pack())
            )
        rows.append(nav)

    rows.append(
        [InlineKeyboardButton(text="🏠 Menu Principal", callback_data=MenuCb(action="home").pack())]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def plan_detail_keyboard(plan_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💳 Assinar via PIX",
                    callback_data=BuyPlanCb(plan_id=plan_id).pack(),
                )
            ],
            [
                InlineKeyboardButton(text="🔙 Planos", callback_data=PlanListCb(page=1).pack()),
                InlineKeyboardButton(text="🏠 Menu", callback_data=MenuCb(action="home").pack()),
            ],
        ]
    )


def catalog_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔎 Buscar Título",
                    callback_data=MenuCb(action="search").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="📺 Planos IPTV",
                    callback_data=PlanListCb(page=1).pack(),
                ),
                InlineKeyboardButton(
                    text="⚡ Teste 6h",
                    callback_data=MenuCb(action="trial").pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🏠 Menu Principal",
                    callback_data=MenuCb(action="home").pack(),
                )
            ],
        ]
    )


def subscriptions_keyboard(account_ids: list[int]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for aid in account_ids[:5]:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📊 Status #{aid}"[:25],
                    callback_data=AccountStatusCb(account_id=aid).pack(),
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="📱 Players",
                callback_data=MenuCb(action="players").pack(),
            ),
            InlineKeyboardButton(
                text="🏠 Menu",
                callback_data=MenuCb(action="home").pack(),
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reseller_menu_keyboard(credits: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if credits > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text="➕ Gerar Acesso (1 Créd)",
                    callback_data=ResellerActionCb(action="gen").pack(),
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text="💳 Comprar Créditos",
                    callback_data=ResellerPackListCb(page=1).pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="👥 Meus Clientes",
                    callback_data=ResellerActionCb(action="clients").pack(),
                )
            ],
        ]
    )
    rev_url = f"{settings.effective_website_url()}/revenda"
    if _is_telegram_safe_url(rev_url):
        rows.append([InlineKeyboardButton(text="🌐 Portal Revenda", url=rev_url)])
    rows.append(
        [
            InlineKeyboardButton(
                text="📲 Baixar APK",
                callback_data=MenuCb(action="download_apk").pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🏠 Menu Principal",
                callback_data=MenuCb(action="home").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reseller_packs_keyboard(
    packs: list[ResellerPackage], page: int, total_pages: int
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for pack in packs:
        price = f"R${pack.price_cents / 100:.0f}"
        label = _trunc(f"🎟️ {pack.name[:12]} • {price}", 25)
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=ResellerPackDetailCb(pack_id=pack.id).pack(),
                )
            ]
        )
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 1:
            nav.append(
                InlineKeyboardButton(
                    text="⬅️ Ant.", callback_data=ResellerPackListCb(page=page - 1).pack()
                )
            )
        nav.append(
            InlineKeyboardButton(
                text=f"📄 {page}/{total_pages}",
                callback_data=ResellerPackListCb(page=page).pack(),
            )
        )
        if page < total_pages:
            nav.append(
                InlineKeyboardButton(
                    text="Próx. ➡️", callback_data=ResellerPackListCb(page=page + 1).pack()
                )
            )
        rows.append(nav)

    rows.append(
        [
            InlineKeyboardButton(text="🔙 Revenda", callback_data=MenuCb(action="reseller").pack()),
            InlineKeyboardButton(text="🏠 Menu", callback_data=MenuCb(action="home").pack()),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reseller_pack_detail_keyboard(pack_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💳 Pagar via PIX",
                    callback_data=BuyPackCb(pack_id=pack_id).pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 Pacotes", callback_data=ResellerPackListCb(page=1).pack()
                ),
                InlineKeyboardButton(text="🏠 Menu", callback_data=MenuCb(action="home").pack()),
            ],
        ]
    )


def payment_keyboard(order_id: int, allow_check: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if allow_check:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔄 Verificar PIX",
                    callback_data=OrderCheckCb(order_id=order_id).pack(),
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="✅ Já Paguei",
                callback_data=OrderNotifyAdminCb(order_id=order_id).pack(),
            ),
            InlineKeyboardButton(
                text="❌ Cancelar",
                callback_data=OrderCancelCb(order_id=order_id).pack(),
            ),
        ]
    )
    rows.append(
        [InlineKeyboardButton(text="🏠 Menu Principal", callback_data=MenuCb(action="home").pack())]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🏠 Menu Principal",
                    callback_data=MenuCb(action="home").pack(),
                )
            ]
        ]
    )


def web_auth_keyboard(website_url: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if _is_telegram_safe_url(website_url):
        rows.append([InlineKeyboardButton(text="🌐 Abrir Website", url=website_url)])
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text="✏️ Definir Login/Senha",
                    callback_data=MenuCb(action="web_set").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🏠 Menu Principal",
                    callback_data=MenuCb(action="home").pack(),
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⏳ Pedidos Pendentes",
                    callback_data=AdminActionCb(action="pending").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="📥 Add Estoque IPTV",
                    callback_data=AdminActionCb(action="stock").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="📺 Lista Canais / Filmes",
                    callback_data=AdminActionCb(action="channels").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="💳 Config. PushinPay",
                    callback_data=AdminActionCb(action="pix_cfg").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🤝 Gerir Revendedor",
                    callback_data=AdminActionCb(action="resellers").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="📢 Enviar Broadcast",
                    callback_data=AdminActionCb(action="broadcast").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="📲 Baixar APK",
                    callback_data=MenuCb(action="download_apk").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🏠 Menu Principal",
                    callback_data=MenuCb(action="home").pack(),
                )
            ],
        ]
    )


def admin_stock_type_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💳 Estoque Pago",
                    callback_data=AdminActionCb(action="stock_paid").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎁 Estoque Teste (6h)",
                    callback_data=AdminActionCb(action="stock_trial").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 Painel Admin",
                    callback_data=AdminActionCb(action="home").pack(),
                )
            ],
        ]
    )


def admin_pix_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔑 Token PushinPay",
                    callback_data=AdminActionCb(action="set_pp").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🏷️ Chave PIX Manual",
                    callback_data=AdminActionCb(action="set_pix").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Testar PushinPay",
                    callback_data=AdminActionCb(action="test_pp").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 Painel Admin",
                    callback_data=AdminActionCb(action="home").pack(),
                )
            ],
        ]
    )


def admin_channels_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📋 Listas Salvas",
                    callback_data=AdminActionCb(action="channels_presets").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="📥 Importar M3U (Adicionar)",
                    callback_data=AdminActionCb(action="channels_add_m3u").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Substituir Lista M3U",
                    callback_data=AdminActionCb(action="channels_replace_m3u").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🗑️ Limpar Catálogo",
                    callback_data=AdminActionCb(action="channels_clear").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Voltar ao Admin",
                    callback_data=AdminActionCb(action="home").pack(),
                )
            ],
        ]
    )


async def safe_edit_or_send(
    event: Message | CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    toast: str | None = None,
) -> None:
    """Edita mensagem ou envia nova caso seja mídia ou não modificável."""
    safe_text = text if len(text) <= 4000 else f"{text[:3990]}\n..."
    if isinstance(event, CallbackQuery):
        msg = event.message
        if msg is None:
            await event.answer(toast or "")
            return
        if getattr(msg, "photo", None):
            await msg.answer(safe_text, reply_markup=reply_markup)
            await event.answer(toast or "")
            return
        try:
            await msg.edit_text(safe_text, reply_markup=reply_markup)
            await event.answer(toast or "")
        except TelegramBadRequest as exc:
            err = str(exc).lower()
            if "message is not modified" in err:
                await event.answer(toast or "Atualizado!")
            else:
                try:
                    await msg.answer(safe_text, reply_markup=reply_markup)
                except TelegramBadRequest:
                    pass
                await event.answer(toast or "")
    else:
        await event.answer(safe_text, reply_markup=reply_markup)
