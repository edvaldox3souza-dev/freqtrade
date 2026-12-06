from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from bot.models import Plan, ResellerPackage

DEFAULT_PLANS = [
    {
        "name": "Mensal 1 Tela",
        "description": "Canais Full HD/4K, Filmes e Séries completos (30 dias, 1 tela).",
        "duration_days": 30,
        "screens": 1,
        "price_cents": 2990,
        "sort_order": 1,
    },
    {
        "name": "Mensal 2 Telas",
        "description": "Canais Full HD/4K, Filmes e Séries completos (30 dias, 2 telas).",
        "duration_days": 30,
        "screens": 2,
        "price_cents": 4490,
        "sort_order": 2,
    },
    {
        "name": "Trimestral",
        "description": "3 meses de acesso completo com desconto especial (1 tela).",
        "duration_days": 90,
        "screens": 1,
        "price_cents": 7990,
        "sort_order": 3,
    },
    {
        "name": "Semestral",
        "description": "6 meses de programação completa + VOD atualizado (1 tela).",
        "duration_days": 180,
        "screens": 1,
        "price_cents": 14990,
        "sort_order": 4,
    },
    {
        "name": "Anual VIP",
        "description": "12 meses sem mensalidade + suporte prioritário (1 tela).",
        "duration_days": 365,
        "screens": 1,
        "price_cents": 26990,
        "sort_order": 5,
    },
]

DEFAULT_RESELLER_PACKAGES = [
    {
        "name": "10 Créditos",
        "credits": 10,
        "bonus_credits": 0,
        "price_cents": 12000,
        "sort_order": 1,
    },
    {
        "name": "25 Créditos",
        "credits": 25,
        "bonus_credits": 2,
        "price_cents": 25000,
        "sort_order": 2,
    },
    {
        "name": "50 Créditos",
        "credits": 50,
        "bonus_credits": 5,
        "price_cents": 45000,
        "sort_order": 3,
    },
    {
        "name": "100 Créditos",
        "credits": 100,
        "bonus_credits": 15,
        "price_cents": 80000,
        "sort_order": 4,
    },
]


async def ensure_seed_data(session: AsyncSession) -> None:
    """Popula planos padrão e pacotes de revenda de forma idempotente e segura a corrida."""
    changed = False
    existing_plans = (await session.execute(select(Plan.id).limit(1))).first()
    if not existing_plans:
        for item in DEFAULT_PLANS:
            session.add(Plan(**item))
        changed = True

    existing_packs = (await session.execute(select(ResellerPackage.id).limit(1))).first()
    if not existing_packs:
        for item in DEFAULT_RESELLER_PACKAGES:
            session.add(ResellerPackage(**item))
        changed = True

    if not changed:
        return

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
