import asyncio
import logging
import secrets
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNetworkError

logger = logging.getLogger("app.telegram_bot.supervisor")


class BotStatus(StrEnum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    RECONNECTING = "reconnecting"
    FAILED = "failed"


class TelegramBotSupervisor:
    """
    Supervisor robusto com tolerância a falhas para aiogram 3.x.
    - Loop de reconexão contínuo com exponential backoff e jitter.
    - Reciclagem limpa de sockets/sessão HTTP após desconexões de rede.
    - Watchdog em background que detecta tarefas zumbis e reinicia o polling se congelar.
    - Métricas de integridade em tempo real para o endpoint /health.
    """

    def __init__(
        self,
        bot: Bot,
        dp: Dispatcher,
        min_backoff: float = 2.0,
        max_backoff: float = 60.0,
        backoff_factor: float = 1.5,
        watchdog_interval: int = 30,
    ) -> None:
        self.bot = bot
        self.dp = dp
        self.min_backoff = min_backoff
        self.max_backoff = max_backoff
        self.backoff_factor = backoff_factor
        self.watchdog_interval = watchdog_interval

        self.status: BotStatus = BotStatus.STOPPED
        self.reconnect_count: int = 0
        self.consecutive_errors: int = 0
        self.last_heartbeat: datetime | None = None
        self.last_error: str | None = None

        self._stop_event = asyncio.Event()
        self._supervisor_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._failed_pings: int = 0

    async def start(self) -> None:
        """Inicia o supervisor e o watchdog em segundo plano."""
        if self._supervisor_task and not self._supervisor_task.done():
            logger.warning("Supervisor já está em execução.")
            return

        self._stop_event.clear()
        self.status = BotStatus.STARTING
        self._supervisor_task = asyncio.create_task(self._supervisor_loop(), name="telegram-bot-supervisor")
        self._watchdog_task = asyncio.create_task(self._watchdog_loop(), name="telegram-bot-watchdog")
        logger.info("TelegramBotSupervisor e Watchdog iniciados com sucesso.")

    async def stop(self) -> None:
        """Encerramento gracioso e sem vazamento de conexões."""
        logger.info("Solicitando encerramento gracioso do TelegramBotSupervisor...")
        self._stop_event.set()

        # Interrompe o polling do dispatcher
        try:
            await asyncio.wait_for(self.dp.stop_polling(), timeout=5.0)
        except Exception as e:
            logger.debug(f"Aviso ao parar polling do aiogram: {e}")

        # Cancela tasks do supervisor e watchdog
        for task, name in [(self._supervisor_task, "supervisor"), (self._watchdog_task, "watchdog")]:
            if task and not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(task, timeout=5.0)
                except (TimeoutError, asyncio.CancelledError):
                    pass
                except Exception as e:
                    logger.warning(f"Erro ao cancelar task {name}: {e}")

        # Fecha a sessão HTTP do bot de forma limpa
        await self._recycle_session()

        self.status = BotStatus.STOPPED
        logger.info("TelegramBotSupervisor finalizado completamente.")

    async def _supervisor_loop(self) -> None:
        """Loop de polling com auto-recuperação resiliente a falhas de rede."""
        while not self._stop_event.is_set():
            try:
                self.status = BotStatus.STARTING

                # 1. Limpa webhooks residuais e sincroniza menu de comandos curtos
                try:
                    await asyncio.wait_for(
                        self.bot.delete_webhook(drop_pending_updates=True),
                        timeout=15.0
                    )
                    from app.telegram_bot.bot import sync_bot_commands
                    await asyncio.wait_for(sync_bot_commands(self.bot), timeout=10.0)
                except Exception as exc:
                    logger.warning(f"Aviso ao configurar webhook/comandos do Telegram (prosseguindo): {exc}")

                # 2. Inicia polling
                self.status = BotStatus.RUNNING
                self.consecutive_errors = 0
                self.last_heartbeat = datetime.now(UTC)
                logger.info("Bot do Telegram iniciado em modo Polling resiliente.")

                # Executa com close_bot_session=False e handle_signals=False (FastAPI controla sinais)
                await self.dp.start_polling(
                    self.bot,
                    handle_signals=False,
                    close_bot_session=False,
                    polling_timeout=20,
                )

                if self._stop_event.is_set():
                    break

            except asyncio.CancelledError:
                break
            except (TimeoutError, TelegramNetworkError, aiohttp.ClientError, OSError) as exc:
                self.consecutive_errors += 1
                self.reconnect_count += 1
                self.status = BotStatus.RECONNECTING
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.error(
                    f"[Supervisor] Falha de conexão com Telegram ({self.last_error}). "
                    f"Tentativa #{self.reconnect_count}. Reciclando sessão..."
                )
                await self._recycle_session()
                await self._backoff_sleep()
            except Exception as exc:
                self.consecutive_errors += 1
                self.reconnect_count += 1
                self.status = BotStatus.RECONNECTING
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.exception(
                    f"[Supervisor] Erro inesperado no Polling: {exc}. Reiniciando..."
                )
                await self._recycle_session()
                await self._backoff_sleep()

    async def _recycle_session(self) -> None:
        """Fecha a sessão atual para que um novo ClientSession com sockets frescos seja criado."""
        try:
            if self.bot and self.bot.session:
                await asyncio.wait_for(self.bot.session.close(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Aviso ao reciclar sessão aiohttp: {e}")

    async def _backoff_sleep(self) -> None:
        """Calcula delay exponencial com jitter e permite interrupção instantânea em shutdown."""
        exponent = min(self.consecutive_errors, 8)
        base_delay = min(self.max_backoff, self.min_backoff * (self.backoff_factor ** exponent))
        jitter = secrets.SystemRandom().uniform(0.5, 2.0)
        total_delay = base_delay + jitter

        logger.info(f"[Supervisor] Aguardando {total_delay:.1f}s antes da próxima tentativa...")
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=total_delay)
        except TimeoutError:
            pass

    async def _watchdog_loop(self) -> None:
        """Watchdog que monitora o heartbeat e a vivacidade do polling a cada intervalo."""
        while not self._stop_event.is_set():
            try:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.watchdog_interval)
                    break
                except TimeoutError:
                    pass

                # 1. Verifica se a task do supervisor morreu silenciosamente
                if self._supervisor_task and self._supervisor_task.done():
                    exc = self._supervisor_task.exception()
                    logger.critical(
                        f"[Watchdog] Supervisor terminou inesperadamente! Causa: {exc}. Reiniciando supervisor..."
                    )
                    self._supervisor_task = asyncio.create_task(
                        self._supervisor_loop(),
                        name="telegram-bot-supervisor"
                    )
                    continue

                # 2. Se o status for RUNNING, executa ping ativo via bot.get_me()
                if self.status == BotStatus.RUNNING:
                    try:
                        await asyncio.wait_for(self.bot.get_me(), timeout=10.0)
                        self.last_heartbeat = datetime.now(UTC)
                        self._failed_pings = 0
                    except Exception as exc:
                        self._failed_pings += 1
                        logger.warning(
                            f"[Watchdog] Falha no ping de keep-alive ({self._failed_pings}/3): {exc}"
                        )
                        if self._failed_pings >= 3:
                            logger.error(
                                "[Watchdog] 3 pings consecutivos falharam. Conexão zumbi detectada. "
                                "Forçando reciclagem do polling..."
                            )
                            await self.dp.stop_polling()
                            self._failed_pings = 0

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"[Watchdog] Erro no loop de monitoramento: {exc}")

    def get_health_status(self) -> dict[str, Any]:
        """Retorna o estado de saúde estruturado para o /health."""
        return {
            "status": self.status.value,
            "reconnect_count": self.reconnect_count,
            "consecutive_errors": self.consecutive_errors,
            "last_heartbeat": self.last_heartbeat.isoformat() if self.last_heartbeat else None,
            "last_error": self.last_error,
        }
