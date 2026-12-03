import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.tenant import Tenant


DEFAULT_PLANS: tuple[dict[str, object], ...] = (
    {
        "code": "single",
        "display_name": "Plano 1 Assistente",
        "price_cents": 1990,
        "max_assistants": 1,
        "billing_cycle_days": 30,
        "is_active": True,
    },
    {
        "code": "duo",
        "display_name": "Plano 2 Assistentes",
        "price_cents": 3590,
        "max_assistants": 2,
        "billing_cycle_days": 30,
        "is_active": True,
    },
)


class Plan(Base):
    """Plano de assinatura que define limite de assistentes e ciclo de cobrança."""

    __tablename__ = "plans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    code: Mapped[str] = mapped_column(String(50), unique=True, index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    max_assistants: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    billing_cycle_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))

    tenants: Mapped[list["Tenant"]] = relationship("Tenant", back_populates="plan")

    @property
    def price_brl(self) -> float:
        return round(self.price_cents / 100.0, 2)
