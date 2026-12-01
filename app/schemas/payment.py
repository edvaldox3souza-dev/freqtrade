from datetime import datetime

from pydantic import BaseModel


class PaymentCreate(BaseModel):
    payer_email: str | None = None
    payer_telegram_id: int | None = None


class PaymentResponse(BaseModel):
    id: str
    tenant_id: str
    external_reference: str
    amount: float
    status: str
    qr_code: str | None = None
    qr_code_base64: str | None = None
    created_at: datetime
    approved_at: datetime | None = None

    class Config:
        from_attributes = True


class MercadoPagoWebhookPayload(BaseModel):
    action: str | None = None
    api_version: str | None = None
    data: dict | None = None
    date_created: str | None = None
    id: int | str | None = None
    live_mode: bool | None = None
    type: str | None = None
    user_id: int | str | None = None
