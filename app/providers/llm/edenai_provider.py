import asyncio
import inspect
import logging
from typing import Any

from aiogram.utils.text_decorations import html_decoration
from openai import (
    APIConnectionError,
    APIStatusError,
    AsyncOpenAI,
    AuthenticationError,
    PermissionDeniedError,
    RateLimitError,
)

from app.core.config import settings
from app.providers.llm.base import (
    LLMProvider,
    ProviderConfigError,
    ProviderError,
    ProviderOutOfCreditError,
    ProviderRateLimitError,
    ProviderRefusedError,
    ProviderUnavailableError,
)

logger = logging.getLogger("app.providers.llm.edenai")

EDENAI_BASE_URL = "https://api.edenai.run/v3"


async def notify_admin_edenai_critical(code: str, detail: str) -> None:
    """Dispara alerta crítico imediato ao Master Admin via Telegram em casos de 401/402 na Eden AI."""
    logger.critical("ALERTA CRÍTICO EDEN AI [%s]: %s", code, detail)
    try:
        from app.telegram_bot.bot import bot
    except Exception as exc:
        logger.debug("Bot Telegram indisponível para envio de alerta Eden AI: %s", exc)
        return

    if not bot or not settings.ADMIN_TELEGRAM_ID or settings.TELEGRAM_BOT_TOKEN.startswith("123456789:AAFake"):
        return

    safe_code = html_decoration.quote(code)
    safe_detail = html_decoration.quote(detail[:400])
    msg = (
        "🚨 <b>ALERTA CRÍTICO • EDEN AI</b>\n\n"
        f"• <b>Ocorrência:</b> <code>{safe_code}</code>\n"
        f"• <b>Impacto:</b> Todos os tenants no provedor Eden AI estão afetados.\n"
        f"• <b>Detalhe:</b> {safe_detail}\n\n"
        "<i>Verifique imediatamente o saldo / chave da plataforma no /admin.</i>"
    )
    try:
        await bot.send_message(chat_id=settings.ADMIN_TELEGRAM_ID, text=msg)
    except Exception as exc:
        logger.error("Falha ao enviar alerta crítico Eden AI via Telegram: %s", exc)


class EdenAIProvider(LLMProvider):
    """Provedor gerenciado via Eden AI v3 compatível com SDK oficial da OpenAI."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        fallback_model: str | None = None,
        retry_delay: float = 0.4,
    ):
        resolved_key = (api_key or settings.EDENAI_API_KEY or "").strip()
        resolved_model = (model or settings.EDENAI_DEFAULT_MODEL or "openai/gpt-latest").strip()
        super().__init__(resolved_key, resolved_model)
        self.fallback_model = (fallback_model or settings.EDENAI_DEFAULT_MODEL or "openai/gpt-latest").strip()
        self.retry_delay = retry_delay
        self.client = AsyncOpenAI(
            api_key=resolved_key or "missing-edenai-key",
            base_url=EDENAI_BASE_URL,
        )

    async def _invoke_completion(
        self,
        *,
        model_name: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
    ) -> Any:
        call = self.client.chat.completions.create(
            model=model_name,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if inspect.isawaitable(call):
            return await call
        return call

    def _extract_result(self, response: Any) -> str:
        usage = getattr(response, "usage", None)
        total_tokens = getattr(usage, "total_tokens", 0) if usage is not None else 0
        try:
            self.last_usage_tokens = int(total_tokens or 0)
        except (TypeError, ValueError):
            self.last_usage_tokens = 0
        choices = getattr(response, "choices", None) or []
        if not choices:
            return ""
        content = getattr(getattr(choices[0], "message", None), "content", "") or ""
        return str(content).strip()

    async def generate_response(
        self,
        prompt: str,
        system_prompt: str,
        history: list[dict[str, str]] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 800,
    ) -> str:
        if not self.api_key:
            await notify_admin_edenai_critical("401_MISSING_KEY", "Chave EDENAI_API_KEY não configurada na plataforma.")
            raise ProviderConfigError("edenai_auth_failed")

        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": prompt})

        return await self._execute_with_recovery(
            model_name=self.model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            allow_model_fallback=True,
            retries_left=1,
        )

    async def _execute_with_recovery(
        self,
        *,
        model_name: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        allow_model_fallback: bool,
        retries_left: int,
    ) -> str:
        try:
            response = await self._invoke_completion(
                model_name=model_name,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            return self._extract_result(response)
        except AuthenticationError as exc:
            await notify_admin_edenai_critical("401_AUTH_FAILED", str(exc))
            raise ProviderConfigError("edenai_auth_failed") from exc
        except PermissionDeniedError as exc:
            logger.warning("Eden AI bloqueio de compliance (403) no modelo %s: %s", model_name, exc)
            raise ProviderRefusedError("edenai_compliance_block") from exc
        except RateLimitError as exc:
            if retries_left > 0:
                await asyncio.sleep(self.retry_delay)
                return await self._execute_with_recovery(
                    model_name=model_name,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    allow_model_fallback=allow_model_fallback,
                    retries_left=retries_left - 1,
                )
            logger.warning("Eden AI rate limit persistente (429) no modelo %s.", model_name)
            raise ProviderRateLimitError("edenai_rate_limited") from exc
        except APIStatusError as exc:
            code = getattr(exc, "status_code", 0)
            msg_lower = str(exc).lower()
            if code == 402:
                await notify_admin_edenai_critical("402_OUT_OF_CREDIT", f"Créditos esgotados na conta Eden AI ({exc}).")
                raise ProviderOutOfCreditError("edenai_insufficient_credit") from exc

            is_model_error = code == 451 or (
                code == 400
                and ("model" in msg_lower or "not found" in msg_lower or "inactive" in msg_lower)
            )
            if is_model_error:
                logger.warning(
                    "Modelo Eden AI indisponível/inválido (%s, HTTP %s). Tentando fallback '%s'.",
                    model_name,
                    code,
                    self.fallback_model,
                )
                if allow_model_fallback and self.fallback_model and self.fallback_model != model_name:
                    return await self._execute_with_recovery(
                        model_name=self.fallback_model,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        allow_model_fallback=False,
                        retries_left=0,
                    )
                raise ProviderError(f"edenai_model_unavailable_{code}") from exc

            if code >= 500:
                if retries_left > 0:
                    await asyncio.sleep(self.retry_delay)
                    return await self._execute_with_recovery(
                        model_name=model_name,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        allow_model_fallback=allow_model_fallback,
                        retries_left=retries_left - 1,
                    )
                raise ProviderUnavailableError(f"edenai_upstream_{code}") from exc

            raise ProviderError(f"edenai_error_{code}") from exc
        except APIConnectionError as exc:
            if retries_left > 0:
                await asyncio.sleep(self.retry_delay)
                return await self._execute_with_recovery(
                    model_name=model_name,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    allow_model_fallback=allow_model_fallback,
                    retries_left=retries_left - 1,
                )
            raise ProviderUnavailableError("edenai_unreachable") from exc
