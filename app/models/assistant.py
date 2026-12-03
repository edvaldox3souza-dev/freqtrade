import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.tenant import Tenant


class AssistantConfig(Base):
    __tablename__ = "assistant_configs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "slot_index", name="uq_assistant_tenant_slot"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=False
    )
    slot_index: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Identidade e Comportamento da IA
    bot_name: Mapped[str] = mapped_column(String(255), default="Assistente Virtual", nullable=False)
    system_prompt: Mapped[str] = mapped_column(
        Text,
        default="Você é um assistente de atendimento ágil, educado e focado em tirar dúvidas e prestar suporte via WhatsApp.",
        nullable=False
    )
    llm_provider: Mapped[str] = mapped_column(String(50), default="openai", nullable=False) # 'openai' ou 'gemini'
    llm_model: Mapped[str] = mapped_column(String(100), default="gpt-4o-mini", nullable=False)
    encrypted_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    temperature: Mapped[float] = mapped_column(Float, default=0.7, nullable=False)

    # Horário de Atendimento Comercial
    business_hours_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    business_hours_start: Mapped[str] = mapped_column(String(10), default="08:00", nullable=False) # Formato HH:MM
    business_hours_end: Mapped[str] = mapped_column(String(10), default="18:00", nullable=False)   # Formato HH:MM
    out_of_hours_message: Mapped[str] = mapped_column(
        Text,
        default="Olá! Nosso horário de atendimento é de 08:00 às 18:00. Retornaremos sua mensagem assim que possível!",
        nullable=False
    )

    # Integração WAHA
    waha_session_name: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    waha_status: Mapped[str] = mapped_column(String(50), default="STOPPED", nullable=False) # STOPPED, STARTING, SCAN_QR_CODE, WORKING, FAILED
    waha_phone_number: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # Integração 5sim (Opcional Beta)
    virtual_number_order_id: Mapped[str | None] = mapped_column(String(100), nullable=True)

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC)
    )

    # Relacionamento
    tenant: Mapped["Tenant"] = relationship("Tenant", back_populates="assistants")

    def is_within_business_hours(self, current_time: datetime | None = None) -> bool:
        """
        Verifica se o momento atual está dentro da janela configurada.
        Utiliza o fuso horário oficial de Brasília (America/Sao_Paulo) e suporta
        turnos noturnos que cruzam a meia-noite (ex: 22:00 às 06:00).
        """
        if not self.business_hours_enabled:
            return True
        if current_time is None:
            try:
                current_time = datetime.now(ZoneInfo("America/Sao_Paulo"))
            except Exception:
                # Fallback para UTC-3 (Horário Oficial de Brasília) caso IANA database não esteja presente
                current_time = datetime.now(timezone(timedelta(hours=-3)))

        try:
            start_parts = [int(p) for p in self.business_hours_start.split(":")]
            end_parts = [int(p) for p in self.business_hours_end.split(":")]
            start_minutes = start_parts[0] * 60 + start_parts[1]
            end_minutes = end_parts[0] * 60 + end_parts[1]
            current_minutes = current_time.hour * 60 + current_time.minute

            if start_minutes <= end_minutes:
                return start_minutes <= current_minutes <= end_minutes
            else:
                # Turno que cruza a meia-noite (ex: 22:00 às 06:00)
                return current_minutes >= start_minutes or current_minutes <= end_minutes
        except Exception:
            return True
