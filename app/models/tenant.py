import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Optional

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.assistant import AssistantConfig
    from app.models.payment import Payment
    from app.models.plan import Plan


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, index=True, nullable=True)
    telegram_username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    plan_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("plans.id", ondelete="SET NULL"), index=True, nullable=True
    )
    subscription_active_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))

    # Relacionamentos
    plan: Mapped[Optional["Plan"]] = relationship("Plan", back_populates="tenants")
    users: Mapped[list["User"]] = relationship("User", back_populates="tenant", cascade="all, delete-orphan")
    assistants: Mapped[list["AssistantConfig"]] = relationship(
        "AssistantConfig",
        back_populates="tenant",
        order_by="AssistantConfig.slot_index",
        cascade="all, delete-orphan",
    )
    payments: Mapped[list["Payment"]] = relationship("Payment", back_populates="tenant", cascade="all, delete-orphan")

    @property
    def assistant(self) -> Optional["AssistantConfig"]:
        """Compatibilidade: retorna o assistente principal (menor slot_index)."""
        if not self.assistants:
            return None
        return self.assistants[0]

    def has_active_subscription(self) -> bool:
        """Verifica se o tenant possui assinatura vigente."""
        if not self.is_active:
            return False
        if not self.subscription_active_until:
            return False
        now = datetime.now(UTC)
        sub_time = self.subscription_active_until
        if sub_time.tzinfo is None:
            sub_time = sub_time.replace(tzinfo=UTC)
        return sub_time > now


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(50), default="owner", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))

    # Relacionamento
    tenant: Mapped["Tenant"] = relationship("Tenant", back_populates="users")
