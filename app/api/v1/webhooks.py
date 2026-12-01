import hmac
import json
import logging

from aiogram.types import Update
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import limiter
from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_db
from app.core.security import verify_waha_signature
from app.providers.payment.mercadopago_provider import MercadoPagoProvider
from app.providers.payment.pushinpay_provider import PushinPayProvider
from app.services.bot_orchestrator import BotOrchestrator
from app.services.payment_service import PaymentService
from app.telegram_bot.bot import bot, dp

logger = logging.getLogger("app.api.v1.webhooks")
router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


@router.post("/pushinpay")
@limiter.limit("60/minute")
async def pushinpay_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    Webhook oficial da PushinPay (https://app.theneo.io/pushinpay/pix/pix/criar-pix).
    Recebe notificação assíncrona quando o PIX for pago.
    Payload esperado:
      {"id": "uuid", "status": "paid", "value": 4990, "end_to_end_id": "..."}
    """
    # Validação estrita de segredo de webhook via query string ou headers
    if settings.PUSHINPAY_WEBHOOK_SECRET:
        req_secret = (
            request.query_params.get("secret")
            or request.query_params.get("token")
            or request.headers.get("x-webhook-secret")
            or request.headers.get("authorization", "").replace("Bearer ", "")
        )
        if not req_secret or not hmac.compare_digest(req_secret, settings.PUSHINPAY_WEBHOOK_SECRET):
            logger.warning("Tentativa de webhook PushinPay com segredo ausente ou inválido.")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Segredo do webhook inválido ou ausente.")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Corpo da requisição não é um JSON válido.")

    transaction_id = str(body.get("id") or "")
    status_received = str(body.get("status") or "").lower()
    value_cents = body.get("value")
    if value_cents is not None:
        try:
            value_cents = int(value_cents)
        except (ValueError, TypeError):
            value_cents = None

    if not transaction_id:
        logger.warning("Webhook PushinPay recebido sem ID de transação.")
        return {"status": "ignored", "reason": "missing_transaction_id"}

    logger.info(f"Webhook PushinPay recebido: ID={transaction_id}, Status={status_received}, Valor={value_cents}")

    payment_service = PaymentService(db)
    pushin_provider = PushinPayProvider()

    # Para transações reais em produção, confirma sempre na fonte (API PushinPay) antes de aprovar
    if status_received == "paid" and transaction_id.startswith("pip_sim_"):
        approved = await payment_service.handle_payment_approval(
            identifier=transaction_id,
            transaction_id=transaction_id,
            received_cents=value_cents
        )
        return {"status": "success", "approved": approved}

    try:
        tx_info = await pushin_provider.get_payment(transaction_id)
        if str(tx_info.get("status") or "").lower() == "paid":
            confirmed_cents = tx_info.get("value", value_cents)
            if confirmed_cents is not None:
                confirmed_cents = int(confirmed_cents)
            approved = await payment_service.handle_payment_approval(
                identifier=transaction_id,
                transaction_id=transaction_id,
                received_cents=confirmed_cents
            )
            return {"status": "success", "approved": approved}
    except Exception as e:
        logger.error(f"Erro ao consultar transação {transaction_id} na PushinPay: {e!s}")

    return {"status": "processed", "current_status": status_received}


@router.post("/mercadopago")
@limiter.limit("60/minute")
async def mercadopago_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    Webhook do Mercado Pago para notificação de pagamentos PIX.
    """
    params = dict(request.query_params)
    mp_payment_id: str | None = params.get("data.id") or params.get("id")

    try:
        body = await request.json()
        if not mp_payment_id and isinstance(body, dict):
            data_obj = body.get("data", {})
            mp_payment_id = str(data_obj.get("id") or body.get("id") or "")
    except Exception:
        body = {}

    if not mp_payment_id:
        logger.info("Webhook Mercado Pago recebido sem payment_id identificável. Ignorando.")
        return {"status": "ignored", "reason": "no_payment_id"}

    mp_provider = MercadoPagoProvider()
    payment_service = PaymentService(db)

    try:
        payment_info = await mp_provider.get_payment(mp_payment_id)
        mp_status = payment_info.get("status")
        external_ref = payment_info.get("external_reference")

        logger.info(f"Notificação Mercado Pago ID={mp_payment_id}, Status={mp_status}, Ref={external_ref}")

        if mp_status == "approved" and external_ref:
            tx_amount = payment_info.get("transaction_amount")
            cents = int(round(float(tx_amount) * 100)) if tx_amount is not None else None
            success = await payment_service.handle_payment_approval(
                external_ref, mp_payment_id, received_cents=cents
            )
            return {"status": "success", "approved": success}

        return {"status": "processed", "mp_status": mp_status}
    except Exception as e:
        logger.error(f"Erro ao processar webhook Mercado Pago: {e!s}")
        return {"status": "error", "message": "Erro interno ao processar webhook."}


async def _process_waha_event_background(event_type: str, session_name: str, payload: dict):
    """Executa o processamento do evento WAHA em background garantindo sessão de banco isolada."""
    async with AsyncSessionLocal() as session:
        orchestrator = BotOrchestrator(session)
        await orchestrator.handle_waha_event(event_type, session_name, payload)


@router.post("/waha")
@limiter.limit("120/minute")
async def waha_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    x_waha_signature: str | None = Header(None, alias="X-Waha-Signature"),
    x_signature: str | None = Header(None, alias="X-Signature"),
    x_hub_signature: str | None = Header(None, alias="X-Hub-Signature-256")
):
    """
    Webhook do Gateway WhatsApp (WAHA).
    REQUISITO CRÍTICO DE SEGURANÇA:
    Valida obrigatoriamente a assinatura HMAC-SHA512 usando `WAHA_WEBHOOK_SECRET`.
    Rejeita com HTTP 401 Unauthorized requisições sem assinatura válida.
    """
    raw_body = await request.body()
    signature = x_waha_signature or x_signature or x_hub_signature

    if not verify_waha_signature(raw_body, signature):
        logger.warning("Tentativa de acesso ao webhook WAHA com assinatura HMAC-SHA512 ausente ou inválida!")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Assinatura HMAC-SHA512 inválida ou ausente.",
        )

    try:
        event_dict = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Corpo da requisição não é um JSON válido.")

    session_name = event_dict.get("session") or ""
    event_type = event_dict.get("event") or ""
    payload = event_dict.get("payload") or {}

    # Para mensagens, podemos despachar diretamente ou agendar
    orchestrator = BotOrchestrator(db)
    result = await orchestrator.handle_waha_event(
        event_type=event_type,
        session_name=session_name,
        payload=payload
    )

    return result


@router.post("/telegram")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(None, alias="X-Telegram-Bot-Api-Secret-Token")
):
    """
    Webhook de integração com a API de bots do Telegram (aiogram v3).
    Processa updates enviados pelos usuários no chat do bot.
    """
    if settings.TELEGRAM_WEBHOOK_SECRET:
        if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
            x_telegram_bot_api_secret_token, settings.TELEGRAM_WEBHOOK_SECRET
        ):
            logger.warning("Tentativa de acesso ao webhook Telegram com secret token ausente ou inválido.")
            raise HTTPException(status_code=403, detail="Secret token do Telegram inválido ou ausente.")

    if not bot or not dp:
        return {"status": "bot_not_configured"}

    try:
        body = await request.json()
        update = Update(**body)
        await dp.feed_webhook_update(bot, update)
        return {"status": "ok"}
    except Exception as e:
        logger.error(f"Erro ao processar update do Telegram: {e!s}")
        return {"status": "error", "error": "Falha ao processar atualização."}
