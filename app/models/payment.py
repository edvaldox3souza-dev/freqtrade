import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Optional

from sqlalchemy import BigInteger, DateTime, Float, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.plan import Plan
    from app.models.tenant import Tenant


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=False)
    plan_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("plans.id", ondelete="SET NULL"), index=True, nullable=True
    )
    external_reference: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    mercado_pago_id: Mapped[str | None] = mapped_column(String(100), index=True, nullable=True)

    amount: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="pending", index=True, nullable=False) # pending, approved, rejected, cancelled

    # Dados PIX
    qr_code: Mapped[str | None] = mapped_column(Text, nullable=True) # Pix Copia e Cola
    qr_code_base64: Mapped[str | None] = mapped_column(Text, nullable=True) # Imagem Base64 do QR code

    # Dados do Pagador
    payer_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payer_telegram_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relacionamento
    tenant: Mapped["Tenant"] = relationship("Tenant", back_populates="payments")
    plan: Mapped[Optional["Plan"]] = relationship("Plan")
