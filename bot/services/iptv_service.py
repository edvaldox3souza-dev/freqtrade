import asyncio
import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from bot.models import IPTVAccount, Order, User
from bot.services.dispatcharr_service import (
    delete_dispatcharr_user,
    provision_dispatcharr_user,
)

logger = logging.getLogger("brazil_iptv.iptv_service")


def _parse_iptv_line(raw_line: str) -> dict[str, str | None] | None:
    """
    Interpreta uma linha de estoque IPTV nos formatos:
    - host|usuario|senha
    - host;usuario;senha
    - URL M3U Xtream: http://host:port/get.php?username=USER&password=PASS...
    """
    line = raw_line.strip()
    if not line or line.startswith("#"):
        return None

    if line.lower().startswith(("http://", "https://")) and "|" not in line and ";" not in line:
        parsed = urlparse(line)
        qs = parse_qs(parsed.query)
        username = (qs.get("username") or [""])[0].strip()
        password = (qs.get("password") or [""])[0].strip()
        host = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else line
        if not username or not password:
            return None
        return {
            "host": host[:255],
            "username": username[:128],
            "password": password[:128],
            "m3u_url": line,
        }

    sep = "|" if "|" in line else (";" if ";" in line else None)
    if not sep:
        return None
    parts = [p.strip() for p in line.split(sep)]
    if len(parts) < 3 or not all(parts[:3]):
        return None

    host, username, password = parts[0][:255], parts[1][:128], parts[2][:128]
    m3u_url = parts[3] if len(parts) > 3 and parts[3] else None
    if not m3u_url and host.startswith(("http://", "https://")):
        clean_host = host.rstrip("/")
        m3u_url = (
            f"{clean_host}/get.php?username={username}&password={password}&type=m3u_plus&output=ts"
        )
    return {
        "host": host,
        "username": username,
        "password": password,
        "m3u_url": m3u_url,
    }


async def get_or_create_user(
    session: AsyncSession,
    telegram_id: int,
    username: str | None = None,
    full_name: str | None = None,
) -> User:
    """Busca ou cria usuário de forma segura contra corrida."""
    user = (
        await session.execute(select(User).where(User.telegram_id == telegram_id))
    ).scalar_one_or_none()
    if user:
        changed = False
        if username is not None and user.username != username[:64]:
            user.username = username[:64]
            changed = True
        if full_name and user.full_name != full_name[:128]:
            user.full_name = full_name[:128]
            changed = True
        if changed:
            await session.commit()
        return user

    user = User(
        telegram_id=telegram_id,
        username=username[:64] if username else None,
        full_name=(full_name or "Cliente")[:128],
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = (
            await session.execute(select(User).where(User.telegram_id == telegram_id))
        ).scalar_one()
        return existing
    await session.refresh(user)
    return user


async def add_stock_accounts_bulk(
    session: AsyncSession, raw_text: str, is_trial: bool = False
) -> int:
    """Importa contas IPTV em lote para o estoque."""
    added = 0
    for raw_line in raw_text.splitlines():
        parsed = _parse_iptv_line(raw_line)
        if not parsed:
            continue
        session.add(
            IPTVAccount(
                host=parsed["host"] or "",
                username=parsed["username"] or "",
                password=parsed["password"] or "",
                m3u_url=parsed["m3u_url"],
                provider="STOCK",
                is_trial=is_trial,
                is_used=False,
            )
        )
        added += 1
    if added:
        await session.commit()
    return added


async def count_available_stock(session: AsyncSession, is_trial: bool | None = None) -> int:
    """Retorna quantidade total de contas disponíveis no estoque (opcionalmente por tipo)."""
    stmt = select(func.count(IPTVAccount.id)).where(IPTVAccount.is_used.is_(False))
    if is_trial is not None:
        stmt = stmt.where(IPTVAccount.is_trial.is_(is_trial))
    res = await session.execute(stmt)
    return int(res.scalar_one() or 0)


async def allocate_stock_account(
    session: AsyncSession,
    user_id: int,
    order_id: int | None,
    duration_days: int,
    duration_hours: int = 0,
    is_trial: bool = False,
    client_label: str | None = None,
    max_connections: int = 1,
) -> IPTVAccount | None:
    """
    Aloca atomicamente uma conta livre do estoque compatível (trial vs pago) ou
    provisiona no Dispatcharr. Não faz commit interno — o caller controla a transação.
    """
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=duration_days, hours=duration_hours)
    safe_label = client_label[:128] if client_label else None

    last_id = 0
    while True:
        candidates = (
            (
                await session.execute(
                    select(IPTVAccount.id)
                    .where(
                        IPTVAccount.is_used.is_(False),
                        IPTVAccount.is_trial.is_(is_trial),
                        IPTVAccount.id > last_id,
                    )
                    .order_by(IPTVAccount.id.asc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        if not candidates:
            break

        last_id = candidates[-1]
        for account_id in candidates:
            res = await session.execute(
                update(IPTVAccount)
                .where(IPTVAccount.id == account_id, IPTVAccount.is_used.is_(False))
                .values(
                    is_used=True,
                    assigned_user_id=user_id,
                    assigned_order_id=order_id,
                    client_label=safe_label,
                    expires_at=expires_at,
                    max_connections=max_connections,
                )
            )
            if res.rowcount == 1:
                await session.flush()
                return (
                    await session.execute(select(IPTVAccount).where(IPTVAccount.id == account_id))
                ).scalar_one()

    # Fallback automático inteligente: cria conta real via API do Dispatcharr
    prefix = "trial" if is_trial else "iptv"
    prov = await provision_dispatcharr_user(prefix=prefix, max_connections=max_connections)
    if prov is not None:
        account = IPTVAccount(
            host=prov.host[:255],
            username=prov.username[:128],
            password=prov.password[:128],
            m3u_url=prov.m3u_url,
            epg_url=prov.epg_url,
            provider="DISPATCHARR",
            dispatcharr_user_id=prov.user_id,
            max_connections=prov.max_connections,
            is_trial=is_trial,
            is_used=True,
            assigned_user_id=user_id,
            assigned_order_id=order_id,
            client_label=safe_label,
            expires_at=expires_at,
        )
        session.add(account)
        await session.flush()
        return account

    return None


async def claim_free_trial(
    session: AsyncSession, user: User
) -> tuple[bool, str, IPTVAccount | None, Order | None]:
    """Concede 1 teste grátis de 6h por usuário, protegido contra concorrência."""
    res = await session.execute(
        update(User)
        .where(User.id == user.id, User.has_used_trial.is_(False))
        .values(has_used_trial=True)
    )
    if res.rowcount != 1:
        return False, "Você já resgatou seu teste grátis anteriormente.", None, None

    order = Order(
        user_id=user.id,
        order_type="TRIAL",
        amount_cents=0,
        status="PAID",
        payment_provider="FREE_TRIAL",
        paid_at=datetime.now(UTC),
    )
    session.add(order)
    await session.flush()

    account = await allocate_stock_account(
        session=session,
        user_id=user.id,
        order_id=order.id,
        duration_days=0,
        duration_hours=6,
        is_trial=True,
        client_label=None,
        max_connections=1,
    )
    if account is None:
        order.delivery_pending = True
        await session.commit()
        return (
            True,
            "Teste registrado! Nosso suporte foi notificado para liberar seu acesso em instantes.",
            None,
            order,
        )

    order.delivery_pending = False
    order.delivered_summary = f"Teste 6h: {account.username}"
    await session.commit()
    return True, "Teste grátis de 6 horas liberado com sucesso!", account, order


async def generate_reseller_access(
    session: AsyncSession,
    reseller: User,
    client_label: str,
    duration_days: int = 30,
) -> tuple[bool, str, IPTVAccount | None]:
    """Consome 1 crédito atomicamente e gera um acesso IPTV para o cliente do revendedor."""
    deduct = await session.execute(
        update(User)
        .where(User.id == reseller.id, User.reseller_credits >= 1)
        .values(reseller_credits=User.reseller_credits - 1)
    )
    if deduct.rowcount != 1:
        return False, "Você não possui créditos suficientes. Adquira um pacote de revenda.", None

    await session.flush()
    account = await allocate_stock_account(
        session=session,
        user_id=reseller.id,
        order_id=None,
        duration_days=duration_days,
        is_trial=False,
        client_label=client_label,
        max_connections=1,
    )
    if account is None:
        await session.execute(
            update(User)
            .where(User.id == reseller.id)
            .values(reseller_credits=User.reseller_credits + 1)
        )
        await session.commit()
        return (
            False,
            "Estoque esgotado no momento. Seu crédito foi preservado e não foi descontado.",
            None,
        )

    await session.commit()
    await session.refresh(reseller)
    return True, "Acesso IPTV gerado com sucesso! (1 crédito utilizado)", account


_RENEW_LOCK = asyncio.Lock()


async def renew_reseller_access(
    session: AsyncSession,
    reseller: User,
    account_id: int,
    duration_days: int = 30,
) -> tuple[bool, str, IPTVAccount | None]:
    """Renova o acesso IPTV de um cliente do revendedor consumindo 1 crédito."""
    if not reseller.is_reseller and reseller.reseller_credits <= 0:
        return False, "Acesso restrito a revendedores.", None

    async with _RENEW_LOCK:
        account = (
            await session.execute(
                select(IPTVAccount)
                .where(
                    IPTVAccount.id == account_id,
                    IPTVAccount.assigned_user_id == reseller.id,
                    IPTVAccount.client_label.is_not(None),
                    IPTVAccount.assigned_order_id.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if account is None:
            return False, "Cliente de revenda não encontrado.", None

        credit_res = await session.execute(
            update(User)
            .where(User.id == reseller.id, User.reseller_credits >= 1)
            .values(reseller_credits=User.reseller_credits - 1)
        )
        if credit_res.rowcount == 0:
            return False, "Créditos insuficientes. Adquira mais créditos no bot.", None

        now = datetime.now(UTC)
        base_exp = account.expires_at
        if base_exp is not None and base_exp.tzinfo is None:
            base_exp = base_exp.replace(tzinfo=UTC)
        start_from = base_exp if (base_exp is not None and base_exp > now) else now
        account.expires_at = start_from + timedelta(days=duration_days)

        await session.commit()
        await session.refresh(account)
        await session.refresh(reseller)
    return True, f"Acesso renovado por +{duration_days} dias! (1 crédito utilizado)", account


async def fetch_expired_trials_to_notify(
    session: AsyncSession,
) -> list[tuple[IPTVAccount, int, str]]:
    """
    Busca testes grátis vencidos que ainda não receberam aviso de expiração,
    marca atomicamente `trial_reminder_sent=True` e revoga usuário no Dispatcharr.
    """
    now = datetime.now(UTC)
    rows = (
        await session.execute(
            select(IPTVAccount, User.telegram_id, User.full_name)
            .join(User, User.id == IPTVAccount.assigned_user_id)
            .where(
                IPTVAccount.is_trial.is_(True),
                IPTVAccount.trial_reminder_sent.is_(False),
                IPTVAccount.expires_at.is_not(None),
                IPTVAccount.expires_at <= now,
            )
            .limit(20)
        )
    ).all()

    notifiable: list[tuple[IPTVAccount, int, str]] = []
    for account, tg_id, full_name in rows:
        if account.dispatcharr_user_id:
            deleted = await delete_dispatcharr_user(account.dispatcharr_user_id)
            if not deleted:
                logger.warning(
                    "Falha ao revogar trial #%s (dispatcharr_id=%s); "
                    "nova tentativa no próximo ciclo.",
                    account.id,
                    account.dispatcharr_user_id,
                )
                continue

        res = await session.execute(
            update(IPTVAccount)
            .where(IPTVAccount.id == account.id, IPTVAccount.trial_reminder_sent.is_(False))
            .values(trial_reminder_sent=True, dispatcharr_user_id=None)
        )
        if res.rowcount == 1:
            notifiable.append((account, tg_id, full_name))

    if notifiable:
        await session.commit()
    return notifiable


async def revoke_expired_paid_accounts(session: AsyncSession) -> int:
    """Revoga no Dispatcharr contas pagas vencidas que ainda possuam dispatcharr_user_id."""
    now = datetime.now(UTC)
    accounts = (
        (
            await session.execute(
                select(IPTVAccount)
                .where(
                    IPTVAccount.is_trial.is_(False),
                    IPTVAccount.is_used.is_(True),
                    IPTVAccount.dispatcharr_user_id.is_not(None),
                    IPTVAccount.expires_at.is_not(None),
                    IPTVAccount.expires_at <= now,
                )
                .limit(20)
            )
        )
        .scalars()
        .all()
    )
    revoked = 0
    for acc in accounts:
        if not acc.dispatcharr_user_id:
            continue
        deleted = await delete_dispatcharr_user(acc.dispatcharr_user_id)
        if deleted:
            acc.dispatcharr_user_id = None
            revoked += 1
        else:
            logger.warning(
                "Falha ao revogar conta paga #%s (dispatcharr_id=%s).",
                acc.id,
                acc.dispatcharr_user_id,
            )
    if revoked:
        await session.commit()
    return revoked
