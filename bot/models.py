from datetime import UTC, datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Base declarativa SQLAlchemy 2.0."""


class User(Base):
    """Cliente final ou revendedor do Brazil IPTV Bot."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    full_name: Mapped[str] = mapped_column(String(128), default="Cliente")
    is_reseller: Mapped[bool] = mapped_column(Boolean, default=False)
    reseller_credits: Mapped[int] = mapped_column(Integer, default=0)
    has_used_trial: Mapped[bool] = mapped_column(Boolean, default=False)
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    web_login: Mapped[str | None] = mapped_column(
        String(64), unique=True, index=True, nullable=True
    )
    web_password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    orders: Mapped[list["Order"]] = relationship(back_populates="user")


class BotSetting(Base):
    """Configurações dinâmicas editáveis via Painel Admin (PushinPay, PIX, etc.)."""

    __tablename__ = "bot_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Plan(Base):
    """Plano de assinatura IPTV para cliente final."""

    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    description: Mapped[str] = mapped_column(String(255), default="")
    duration_days: Mapped[int] = mapped_column(Integer, default=30)
    screens: Mapped[int] = mapped_column(Integer, default=1)
    price_cents: Mapped[int] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class ResellerPackage(Base):
    """Pacote de créditos para revendedores IPTV."""

    __tablename__ = "reseller_packages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    credits: Mapped[int] = mapped_column(Integer)
    bonus_credits: Mapped[int] = mapped_column(Integer, default=0)
    price_cents: Mapped[int] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class IPTVAccount(Base):
    """Conta de acesso IPTV (Dispatcharr, Xtream Codes ou Estoque)."""

    __tablename__ = "iptv_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    host: Mapped[str] = mapped_column(String(255))
    username: Mapped[str] = mapped_column(String(128))
    password: Mapped[str] = mapped_column(String(128))
    m3u_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    epg_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider: Mapped[str] = mapped_column(String(32), default="STOCK")
    dispatcharr_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_connections: Mapped[int] = mapped_column(Integer, default=1)
    is_trial: Mapped[bool] = mapped_column(Boolean, default=False)
    is_used: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    assigned_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    assigned_order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True)
    client_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Order(Base):
    """Pedido de assinatura IPTV, pacote de revenda ou teste grátis."""

    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    order_type: Mapped[str] = mapped_column(String(24))  # PLAN | RESELLER_PACK | TRIAL
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id"), nullable=True)
    reseller_package_id: Mapped[int | None] = mapped_column(
        ForeignKey("reseller_packages.id"), nullable=True
    )
    amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(
        String(24), default="PENDING", index=True
    )  # PENDING | WAITING_ADMIN | PAID | CANCELLED
    payment_provider: Mapped[str] = mapped_column(String(24), default="PIX_MANUAL")
    external_payment_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    pix_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivery_pending: Mapped[bool] = mapped_column(Boolean, default=False)
    delivered_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped["User"] = relationship(back_populates="orders")


class ChannelItem(Base):
    """Canal ao vivo, filme ou série gerenciado pelo Admin para o App IPTV."""

    __tablename__ = "channel_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(180), index=True)
    category: Mapped[str] = mapped_column(
        String(32), default="Canais", index=True
    )  # Canais | Filmes | Séries
    group_title: Mapped[str] = mapped_column(String(128), default="Geral")
    stream_url: Mapped[str] = mapped_column(Text)
    logo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    epg_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
