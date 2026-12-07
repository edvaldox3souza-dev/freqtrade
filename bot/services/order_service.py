import re
import secrets
import string
from datetime import UTC, datetime
from uuid import uuid4

from aiogram.utils.text_decorations import html_decoration
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.models import IPTVAccount, Order, Plan, ResellerPackage, User
from bot.services.auth_service import hash_password, normalize_login
from bot.services.iptv_service import allocate_stock_account
from bot.services.pix_service import PixChargeResult, create_pix_charge
from bot.services.settings_service import get_effective_pix_config


def format_brl(cents: int) -> str:
    """Formata centavos em Real brasileiro (ex: 2990 -> R$ 29,90)."""
    reais = cents / 100
    return f"R$ {reais:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def format_account_card(account: IPTVAccount, title: str = "Acesso IPTV Liberado") -> str:
    """Formata credenciais IPTV com sanitização HTML e cópia em 1 toque."""
    safe_title = html_decoration.quote(title)
    safe_host = html_decoration.quote(account.host)
    safe_user = html_decoration.quote(account.username)
    safe_pass = html_decoration.quote(account.password)
    exp_str = (
        account.expires_at.strftime("%d/%m/%Y %H:%M UTC")
        if account.expires_at
        else "Definido pelo painel"
    )
    lines = [
        f"📺 <b>{safe_title}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    if account.client_label:
        lines.append(f"👤 <b>Cliente:</b> {html_decoration.quote(account.client_label)}")
    lines.extend(
        [
            f"🌐 <b>Servidor / DNS:</b> <code>{safe_host}</code>",
            f"🔑 <b>Usuário:</b> <code>{safe_user}</code>",
            f"🔒 <b>Senha:</b> <code>{safe_pass}</code>",
            f"🖥️ <b>Telas:</b> {account.max_connections}",
            f"📅 <b>Validade:</b> {exp_str}",
        ]
    )
    if account.m3u_url:
        safe_m3u = html_decoration.quote(account.m3u_url)
        lines.append(f"🔗 <b>Lista M3U:</b>\n<code>{safe_m3u}</code>")
    if account.epg_url:
        safe_epg = html_decoration.quote(account.epg_url)
        lines.append(f"🗓️ <b>EPG XMLTV:</b>\n<code>{safe_epg}</code>")
    lines.append("\n<i>Toque em qualquer código acima para copiar automaticamente.</i>")
    return "\n".join(lines)


async def _create_configured_pix(
    session: AsyncSession, amount_cents: int, external_ref: str
) -> PixChargeResult:
    """Cria cobrança PIX usando credenciais efetivas do banco (/admin) ou .env."""
    cfg = await get_effective_pix_config(session)
    wh_base = settings.effective_webhook_base_url()
    wh_url = f"{wh_base}/webhook/pushinpay" if wh_base.startswith("https://") else None
    return await create_pix_charge(
        amount_cents,
        external_ref,
        pushinpay_token=cfg.pushinpay_token,
        pushinpay_api_url=cfg.pushinpay_api_url,
        pix_key=cfg.pix_key,
        pix_receiver_name=cfg.pix_receiver_name,
        pix_city=cfg.pix_city,
        webhook_url=wh_url,
    )


async def create_plan_order(
    session: AsyncSession, user: User, plan: Plan
) -> tuple[Order, PixChargeResult]:
    """Cria pedido de assinatura IPTV gerando PIX antes de abrir escrita no banco."""
    ext_ref = uuid4().hex[:10].upper()
    pix = await _create_configured_pix(session, plan.price_cents, ext_ref)
    order = Order(
        user_id=user.id,
        order_type="PLAN",
        plan_id=plan.id,
        amount_cents=plan.price_cents,
        status="PENDING",
        payment_provider=pix.provider,
        external_payment_id=pix.external_id,
        pix_code=pix.pix_code,
    )
    session.add(order)
    await session.commit()
    await session.refresh(order)
    return order, pix


async def create_reseller_pack_order(
    session: AsyncSession, user: User, pack: ResellerPackage
) -> tuple[Order, PixChargeResult]:
    """Cria pedido de pacote de créditos para revenda gerando PIX antes de abrir escrita."""
    ext_ref = uuid4().hex[:10].upper()
    pix = await _create_configured_pix(session, pack.price_cents, ext_ref)
    order = Order(
        user_id=user.id,
        order_type="RESELLER_PACK",
        reseller_package_id=pack.id,
        amount_cents=pack.price_cents,
        status="PENDING",
        payment_provider=pix.provider,
        external_payment_id=pix.external_id,
        pix_code=pix.pix_code,
    )
    session.add(order)
    await session.commit()
    await session.refresh(order)
    return order, pix


_ALNUM_CHARS = string.ascii_letters + string.digits


async def _generate_reseller_login_and_password(
    session: AsyncSession, buyer: User
) -> tuple[str, str]:
    """Gera login único compatível com o WebPainel e senha provisória segura."""
    raw_base = normalize_login(buyer.username or "")
    sanitized = re.sub(r"[^a-z0-9._-]", "", raw_base)[:40]
    if len(sanitized) < 3:
        sanitized = f"revenda_{buyer.telegram_id}"

    candidate = sanitized
    for attempt in range(8):
        existing_id = (
            await session.execute(select(User.id).where(User.web_login == candidate))
        ).scalar_one_or_none()
        if existing_id is None or existing_id == buyer.id:
            break
        suffix = f"_{buyer.telegram_id}" if attempt == 0 else f"_{secrets.randbelow(9000) + 1000}"
        candidate = f"{sanitized[: 64 - len(suffix)]}{suffix}"

    password = "".join(secrets.choice(_ALNUM_CHARS) for _ in range(10))
    return candidate, password


async def confirm_order_payment(
    session: AsyncSession, order_id: int
) -> tuple[bool, Order | None, IPTVAccount | None, str]:
    """
    Confirma pagamento de forma idempotente (evita double-spend / entrega duplicada).
    Retorna: (sucesso, order, account_entregue_ou_None, mensagem)
    """
    now = datetime.now(UTC)
    res = await session.execute(
        update(Order)
        .where(Order.id == order_id, Order.status.in_(["PENDING", "WAITING_ADMIN"]))
        .values(status="PAID", paid_at=now)
    )
    if res.rowcount != 1:
        existing = (
            await session.execute(select(Order).where(Order.id == order_id))
        ).scalar_one_or_none()
        return False, existing, None, "Este pedido já foi pago ou cancelado."

    order = (await session.execute(select(Order).where(Order.id == order_id))).scalar_one()
    buyer = (await session.execute(select(User).where(User.id == order.user_id))).scalar_one()

    if order.order_type == "RESELLER_PACK":
        if not order.reseller_package_id:
            order.delivery_pending = True
            order.delivered_summary = "Pacote de revenda não vinculado ao pedido"
            await session.commit()
            await session.refresh(order)
            return False, order, None, "Pacote de revenda inválido ou removido."

        pack = (
            await session.execute(
                select(ResellerPackage).where(ResellerPackage.id == order.reseller_package_id)
            )
        ).scalar_one_or_none()
        if pack is None:
            order.delivery_pending = True
            order.delivered_summary = "Pacote de revenda removido antes da entrega"
            await session.commit()
            await session.refresh(order)
            return False, order, None, "Pacote de revenda não encontrado no catálogo."

        total_credits = pack.credits + pack.bonus_credits
        user_values: dict[str, object] = {
            "is_reseller": True,
            "reseller_credits": User.reseller_credits + total_credits,
        }
        generated_login: str | None = None
        generated_password: str | None = None
        if not buyer.web_login or not buyer.web_password_hash:
            generated_login, generated_password = await _generate_reseller_login_and_password(
                session, buyer
            )
            user_values["web_login"] = generated_login
            user_values["web_password_hash"] = hash_password(generated_password)

        await session.execute(update(User).where(User.id == buyer.id).values(**user_values))
        order.delivery_pending = False
        order.delivered_summary = f"+{total_credits} créditos de revenda"
        await session.commit()
        await session.refresh(order)

        portal_base = settings.effective_website_url().rstrip("/")
        revenda_url = f"{portal_base}/revenda"
        if generated_login and generated_password:
            cred_block = (
                f"\n\n🌐 Portal do Revendedor: {revenda_url}"
                f"\n👤 Login: {generated_login}"
                f"\n🔑 Senha provisória: {generated_password}"
                "\n\nVocê pode alterar essas credenciais no bot com /site."
            )
        else:
            cred_block = (
                f"\n\n🌐 Portal do Revendedor: {revenda_url}\n👤 Seu Login atual: {buyer.web_login}"
            )

        return (
            True,
            order,
            None,
            (
                f"Pagamento confirmado! +{total_credits} créditos adicionados "
                f"ao seu Painel de Revenda.{cred_block}"
            ),
        )

    duration_days = 30
    screens = 1
    if order.plan_id:
        plan = (
            await session.execute(select(Plan).where(Plan.id == order.plan_id))
        ).scalar_one_or_none()
        if plan:
            duration_days = plan.duration_days
            screens = plan.screens

    account = await allocate_stock_account(
        session=session,
        user_id=buyer.id,
        order_id=order.id,
        duration_days=duration_days,
        is_trial=False,
        client_label=None,
        max_connections=screens,
    )
    if account is None:
        order.delivery_pending = True
        order.delivered_summary = "Aguardando entrega manual de estoque"
        await session.commit()
        await session.refresh(order)
        return (
            True,
            order,
            None,
            "Pagamento confirmado! Estoque automático esgotado — entrega manual em instantes.",
        )

    order.delivery_pending = False
    order.delivered_summary = f"Conta {account.username} ({duration_days}d)"
    await session.commit()
    await session.refresh(order)
    return True, order, account, "Pagamento confirmado e acesso IPTV liberado!"
