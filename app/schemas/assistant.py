from datetime import datetime

from pydantic import BaseModel, Field


class AssistantConfigUpdate(BaseModel):
    bot_name: str | None = Field(None, max_length=255)
    system_prompt: str | None = Field(None, description="Instruções e personalidade do assistente")
    llm_provider: str | None = Field(None, pattern="^(openai|gemini|edenai)$")
    llm_model: str | None = Field(None, max_length=100)
    api_key: str | None = Field(None, description="Nova chave de API BYOK (criptografada com Fernet)")
    temperature: float | None = Field(None, ge=0.0, le=2.0)

    # Horário Comercial
    business_hours_enabled: bool | None = None
    business_hours_start: str | None = Field(None, pattern=r"^\d{2}:\d{2}$")
    business_hours_end: str | None = Field(None, pattern=r"^\d{2}:\d{2}$")
    out_of_hours_message: str | None = None


class AssistantConfigResponse(BaseModel):
    id: str
    tenant_id: str
    slot_index: int
    is_active: bool
    bot_name: str
    system_prompt: str
    llm_provider: str
    llm_model: str
    has_custom_api_key: bool
    temperature: float
    business_hours_enabled: bool
    business_hours_start: str
    business_hours_end: str
    out_of_hours_message: str
    waha_session_name: str
    waha_status: str
    waha_phone_number: str | None
    virtual_number_order_id: str | None
    updated_at: datetime

    class Config:
        from_attributes = True


class PairingCodeRequest(BaseModel):
    phone_number: str = Field(..., description="Número de telefone no formato internacional com DDI (ex: 5511999999999)")


class PairingCodeResponse(BaseModel):
    pairing_code: str
    session: str
