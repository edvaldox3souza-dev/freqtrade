import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.models import Base, IPTVAccount, Plan, ResellerPackage
from bot.seed import ensure_seed_data
from bot.services.iptv_service import (
    add_stock_accounts_bulk,
    claim_free_trial,
    count_available_stock,
    generate_reseller_access,
    get_or_create_user,
)
from bot.services.order_service import (
    confirm_order_payment,
    create_plan_order,
    create_reseller_pack_order,
)


async def test_bulk_stock_parsing_formats(db_session):
    raw = """
    http://srv1.iptv.br:8080|user01|pass01
    http://srv2.iptv.br:8080;user02;pass02
    https://srv3.iptv.br/get.php?username=user03&password=pass03&type=m3u_plus
    linha_invalida_sem_separador
    """
    added = await add_stock_accounts_bulk(db_session, raw)
    assert added == 3
    assert await count_available_stock(db_session) == 3


async def test_plan_order_payment_idempotency_and_delivery(db_session):
    await add_stock_accounts_bulk(
        db_session,
        "http://dns.br:8080|c1|p1\nhttp://dns.br:8080|c2|p2",
    )
    user = await get_or_create_user(
        db_session, telegram_id=1001, username="cli1", full_name="Cliente 1"
    )
    plan = (await db_session.execute(select(Plan).order_by(Plan.id.asc()).limit(1))).scalar_one()

    order, _ = await create_plan_order(db_session, user, plan)

    ok1, _, acc1, _ = await confirm_order_payment(db_session, order.id)
    ok2, _, acc2, _ = await confirm_order_payment(db_session, order.id)

    assert ok1 is True
    assert acc1 is not None
    assert acc1.username == "c1"
    # Segunda confirmação deve ser rejeitada (idempotência)
    assert ok2 is False
    assert acc2 is None
    assert await count_available_stock(db_session) == 1


async def test_reseller_pack_credits_and_atomic_generation(db_session):
    await add_stock_accounts_bulk(
        db_session,
        "http://dns.br:8080|r1|p1\nhttp://dns.br:8080|r2|p2",
    )
    reseller = await get_or_create_user(
        db_session, telegram_id=2002, username="rev1", full_name="Revendedor 1"
    )
    pack = (
        await db_session.execute(select(ResellerPackage).where(ResellerPackage.credits == 25))
    ).scalar_one()

    order, _ = await create_reseller_pack_order(db_session, reseller, pack)
    ok, _, _, _ = await confirm_order_payment(db_session, order.id)
    assert ok is True

    await db_session.refresh(reseller)
    assert reseller.is_reseller is True
    assert reseller.reseller_credits == 27  # 25 + 2 bônus

    gen_ok, _, acc = await generate_reseller_access(db_session, reseller, client_label="Maria")
    assert gen_ok is True
    assert acc is not None
    assert acc.client_label == "Maria"
    await db_session.refresh(reseller)
    assert reseller.reseller_credits == 26


async def test_reseller_no_stock_refunds_credit(db_session):
    reseller = await get_or_create_user(
        db_session, telegram_id=3003, username="rev2", full_name="Revendedor 2"
    )
    reseller.is_reseller = True
    reseller.reseller_credits = 1
    await db_session.commit()

    ok, msg, acc = await generate_reseller_access(db_session, reseller, client_label="João")
    assert ok is False
    assert acc is None
    assert "preservado" in msg.lower()
    await db_session.refresh(reseller)
    assert reseller.reseller_credits == 1


async def test_free_trial_once_per_user_under_concurrency(tmp_path):
    db_path = tmp_path / "concurrency.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as setup_session:
        await ensure_seed_data(setup_session)
        await add_stock_accounts_bulk(
            setup_session,
            "http://dns.br:8080|t1|p1\nhttp://dns.br:8080|t2|p2",
            is_trial=True,
        )
        user = await get_or_create_user(setup_session, telegram_id=4004, full_name="Teste User")

    async def worker():
        async with session_factory() as sess:
            return await claim_free_trial(sess, user)

    results = await asyncio.gather(worker(), worker())
    successes = [r for r in results if r[0] is True]
    assert len(successes) == 1

    async with session_factory() as check_session:
        used_accounts = (
            (await check_session.execute(select(IPTVAccount).where(IPTVAccount.is_used.is_(True))))
            .scalars()
            .all()
        )
        assert len(used_accounts) == 1

    await engine.dispose()


async def test_stock_isolation_between_paid_and_trial(db_session):
    from bot.services.iptv_service import allocate_stock_account

    await add_stock_accounts_bulk(
        db_session,
        "http://dns.br:8080|only_trial|p1",
        is_trial=True,
    )
    user = await get_or_create_user(
        db_session, telegram_id=5005, username="paidbuyer", full_name="Comprador Pago"
    )
    # Não deve consumir conta trial ao alocar acesso pago
    acc_paid = await allocate_stock_account(
        db_session, user_id=user.id, order_id=None, duration_days=30, is_trial=False
    )
    assert acc_paid is None
    assert await count_available_stock(db_session) == 1


async def test_reseller_pack_auto_generates_web_credentials_and_allows_login(db_session):
    import re

    from bot.services.auth_service import authenticate_portal_user

    buyer = await get_or_create_user(
        db_session, telegram_id=6006, username="Rev_AutoPix", full_name="Auto Revenda"
    )
    assert buyer.web_login is None
    assert buyer.web_password_hash is None

    pack = (
        await db_session.execute(
            select(ResellerPackage).order_by(ResellerPackage.id.asc()).limit(1)
        )
    ).scalar_one()
    order, _ = await create_reseller_pack_order(db_session, buyer, pack)
    ok, _, _, msg = await confirm_order_payment(db_session, order.id)

    assert ok is True
    assert "Login:" in msg
    assert "Senha provisória:" in msg
    assert "/revenda" in msg

    login_match = re.search(r"Login:\s*(\S+)", msg)
    pass_match = re.search(r"Senha provisória:\s*(\S+)", msg)
    assert login_match is not None and pass_match is not None
    gen_login = login_match.group(1)
    gen_pass = pass_match.group(1)

    await db_session.refresh(buyer)
    assert buyer.web_login == gen_login
    assert buyer.web_password_hash is not None

    auth_ok, _, found = await authenticate_portal_user(db_session, "reseller", gen_login, gen_pass)
    assert auth_ok is True
    assert found is not None and found.id == buyer.id


async def test_renew_reseller_access_extends_expiry_and_guards(db_session):
    from datetime import UTC, timedelta

    from bot.services.iptv_service import renew_reseller_access

    await add_stock_accounts_bulk(
        db_session,
        "http://dns.br:8080|cli_ren1|p1",
    )
    reseller = await get_or_create_user(
        db_session, telegram_id=7007, username="rev_ren", full_name="Revendedor Ren"
    )
    reseller.is_reseller = True
    reseller.reseller_credits = 2
    other_user = await get_or_create_user(
        db_session, telegram_id=7008, username="other_u", full_name="Outro"
    )
    await db_session.commit()

    gen_ok, _, acc = await generate_reseller_access(db_session, reseller, client_label="Carlos")
    assert gen_ok is True and acc is not None and acc.expires_at is not None
    exp_before = (
        acc.expires_at.replace(tzinfo=UTC) if acc.expires_at.tzinfo is None else acc.expires_at
    )

    ren_ok, _, ren_acc = await renew_reseller_access(db_session, reseller, acc.id, duration_days=30)
    assert ren_ok is True and ren_acc is not None and ren_acc.expires_at is not None
    exp_after = (
        ren_acc.expires_at.replace(tzinfo=UTC)
        if ren_acc.expires_at.tzinfo is None
        else ren_acc.expires_at
    )
    assert exp_after >= exp_before + timedelta(days=29, hours=23)
    await db_session.refresh(reseller)
    assert reseller.reseller_credits == 0

    # Sem créditos -> falha
    no_cred_ok, no_cred_msg, _ = await renew_reseller_access(db_session, reseller, acc.id)
    assert no_cred_ok is False
    assert "insuficientes" in no_cred_msg.lower()

    # Não-revendedor -> falha
    non_res_ok, _, _ = await renew_reseller_access(db_session, other_user, acc.id)
    assert non_res_ok is False
