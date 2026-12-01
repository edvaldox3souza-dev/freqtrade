from typing import Any

from pydantic import BaseModel, Field


class WahaMessagePayload(BaseModel):
    id: str | None = None
    timestamp: int | None = None
    from_: str | None = Field(None, alias="from")
    to: str | None = None
    body: str | None = None
    hasMedia: bool | None = False
    fromMe: bool | None = False
    ack: int | None = None


class WahaWebhookEvent(BaseModel):
    id: str | None = None
    session: str
    event: str  # 'message', 'message.any', 'session.status'
    payload: dict[str, Any]
    engine: str | None = None
    environment: dict[str, Any] | None = None

    class Config:
        populate_by_name = True
