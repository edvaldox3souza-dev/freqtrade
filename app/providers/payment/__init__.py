from app.core.config import settings
from app.providers.payment.base import PaymentProvider
from app.providers.payment.mercadopago_provider import MercadoPagoProvider
from app.providers.payment.pushinpay_provider import PushinPayProvider


def get_payment_provider() -> PaymentProvider:
    """Retorna o provedor de pagamento configurado (PushinPay ou Mercado Pago)."""
    gateway = (settings.PAYMENT_GATEWAY or "pushinpay").lower().strip()
    if gateway == "mercadopago":
        return MercadoPagoProvider()
    return PushinPayProvider()


__all__ = ["PaymentProvider", "MercadoPagoProvider", "PushinPayProvider", "get_payment_provider"]
