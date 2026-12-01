import logging
import ssl
from typing import Any

import aiohttp
import certifi
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import TelegramMethod
from aiogram.methods.base import TelegramType
from aiogram.types import BotCommand
from aiohttp import ClientSession, ClientTimeout

from app.core.config import settings

logger = logging.getLogger("app.telegram_bot")


class ResilientAiohttpSession(AiohttpSession):
    """
    Sessão HTTP baseada em aiohttp com resiliência extrema contra falhas de rede,
    prevenindo erros de semáforo no SO (WinError 121), sockets zumbis e vazamento SSL.
    """

    def __init__(
        self,
        timeout: float = 45.0,
        connect_timeout: float = 10.0,
        keepalive_timeout: float = 30.0,
        limit: int = 50,
        **kwargs: Any,
    ) -> None:
        super().__init__(limit=limit, timeout=timeout, **kwargs)
        self.connect_timeout = connect_timeout
        self.keepalive_timeout = keepalive_timeout

        # Configuração do conector TCP para evitar conexões mortas e vazamentos
        self._connector_init.update({
            "ssl": ssl.create_default_context(cafile=certifi.where()),
            "limit": limit,
            "ttl_dns_cache": 300,
            "enable_cleanup_closed": True,
            "keepalive_timeout": keepalive_timeout,
        })

    async def create_session(self) -> ClientSession:
        if self._should_reset_connector:
            await self.close()

        if self._session is None or self._session.closed:
            timeout_cfg = ClientTimeout(
                total=self.timeout,
                connect=self.connect_timeout,
                sock_connect=self.connect_timeout,
                sock_read=self.timeout,
            )
            self._session = ClientSession(
                connector=self._connector_type(**self._connector_init),
                timeout=timeout_cfg,
                headers={
                    aiohttp.hdrs.USER_AGENT: "ZapFlow-AI aiogram/3.x",
                },
            )
            self._should_reset_connector = False

        return self._session

    async def make_request(
        self, bot: Bot, method: TelegramMethod[TelegramType], timeout: int | None = None
    ) -> TelegramType:
        """Aplica timeouts granulares de conexão e captura falhas de baixo nível do SO."""
        session = await self.create_session()
        url = self.api.api_url(token=bot.token, method=method.__api_method__)
        form = self.build_form_data(bot=bot, method=method)

        raw_timeout = self.timeout if timeout is None else timeout
        req_timeout = ClientTimeout(
            total=float(raw_timeout),
            connect=self.connect_timeout,
            sock_connect=self.connect_timeout,
            sock_read=float(raw_timeout),
        )

        try:
            async with session.post(url, data=form, timeout=req_timeout) as resp:
                raw_result = await resp.text()
        except TimeoutError as exc:
            raise TelegramNetworkError(method=method, message=f"Request timeout error: {exc}") from exc
        except aiohttp.ClientError as exc:
            raise TelegramNetworkError(method=method, message=f"{type(exc).__name__}: {exc}") from exc
        except OSError as exc:
            # Captura explicitamente WinError 121 (semáforo) e quedas de driver de socket
            raise TelegramNetworkError(method=method, message=f"Socket/OS Error: {exc}") from exc

        response = self.check_response(
            bot=bot, method=method, status_code=resp.status, content=raw_result
        )
        return response.result


bot: Bot | None = None
dp: Dispatcher | None = None


def init_bot() -> tuple[Bot | None, Dispatcher | None]:
    global bot, dp
    token = settings.TELEGRAM_BOT_TOKEN
    if not token or token == "123456789:AAFakeTelegramBotTokenForTestingOnlyXYZ":
        logger.warning("TELEGRAM_BOT_TOKEN padrão ou inválido. O bot rodará em modo passivo/simulação.")

    try:
        session = ResilientAiohttpSession(
            timeout=45.0,
            connect_timeout=10.0,
            keepalive_timeout=30.0,
            limit=50,
        )
        bot = Bot(
            token=token,
            session=session,
            default=DefaultBotProperties(parse_mode="HTML")
        )
        dp = Dispatcher()
        return bot, dp
    except Exception as e:
        logger.error(f"Erro ao inicializar Bot do Telegram: {e!s}")
        return None, None


async def sync_bot_commands(bot_instance: Bot) -> None:
    """Sincroniza o menu de comandos do Telegram com descrições curtas e objetivas."""
    commands = [
        BotCommand(command="start", description="Menu inicial"),
        BotCommand(command="planos", description="Ver planos"),
        BotCommand(command="status", description="Meu plano"),
        BotCommand(command="admin", description="Painel admin"),
    ]
    await bot_instance.set_my_commands(commands)
    logger.info("Comandos do menu do Telegram atualizados com descrições curtas.")


# Inicializa instâncias globais
bot, dp = init_bot()
