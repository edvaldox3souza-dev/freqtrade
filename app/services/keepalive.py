"""
Serviço de Keep-Alive e Health Watchdog para o ZapFlow AI.
Mantém a aplicação ativa em provedores de nuvem (Altare, Render) prevenindo
o idle sleep através de self-pings HTTP periódicos e monitorando a saúde do bot.
"""

import asyncio
import logging
import os
import time
from datetime import UTC, datetime

import httpx

from app.core.config import settings

logger = logging.getLogger("app.services.keepalive")


class KeepAliveService:
    def __init__(
        self,
        interval_seconds: int = 180,
        ping_public_url: bool = True
    ):
        self.interval_seconds = interval_seconds
        self.ping_public_url = ping_public_url
        self.started_at: datetime = datetime.now(UTC)
        self.last_ping_at: datetime | None = None
        self.last_ping_status: str = "never_run"
        self.last_ping_latency_ms: float = 0.0
        self.total_pings_count: int = 0
        self.successful_pings_count: int = 0
        self.failed_pings_count: int = 0
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def get_stats(self) -> dict:
        uptime_seconds = (datetime.now(UTC) - self.started_at).total_seconds()
        return {
            "uptime_seconds": round(uptime_seconds, 2),
            "started_at": self.started_at.isoformat(),
            "last_ping_at": self.last_ping_at.isoformat() if self.last_ping_at else None,
            "last_ping_status": self.last_ping_status,
            "last_ping_latency_ms": self.last_ping_latency_ms,
            "total_pings": self.total_pings_count,
            "successful_pings": self.successful_pings_count,
            "failed_pings": self.failed_pings_count,
            "interval_seconds": self.interval_seconds
        }

    async def _ping_once(self) -> None:
        targets = []
        port = int(os.environ.get("PORT", settings.PORT))

        # 1. Alvo público (Altare/Render) para evitar idle sleep do proxy reverso
        if self.ping_public_url and settings.BASE_PUBLIC_URL.startswith("http"):
            targets.append(f"{settings.BASE_PUBLIC_URL.rstrip('/')}/health")

        # 2. Alvo local de fallback
        targets.append(f"http://127.0.0.1:{port}/health")

        headers = {
            "User-Agent": "ZapFlow-KeepAlive-Worker/1.0",
            "X-Keep-Alive": "true"
        }

        self.total_pings_count += 1
        ping_succeeded = False
        last_error = None

        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            for url in targets:
                t0 = time.perf_counter()
                try:
                    resp = await client.get(url, headers=headers)
                    latency = round((time.perf_counter() - t0) * 1000, 2)
                    if resp.status_code == 200:
                        self.successful_pings_count += 1
                        self.last_ping_status = f"ok ({resp.status_code}) from {url}"
                        self.last_ping_latency_ms = latency
                        self.last_ping_at = datetime.now(UTC)
                        logger.info(f"Keep-Alive ping bem-sucedido em {url} ({latency}ms)")
                        ping_succeeded = True
                        break
                    else:
                        logger.warning(f"Keep-Alive retornou status {resp.status_code} de {url}")
                except Exception as e:
                    last_error = e
                    logger.debug(f"Falha ao conectar no alvo {url}: {e!s}")

        if not ping_succeeded:
            self.failed_pings_count += 1
            self.last_ping_status = f"failed: {last_error}"
            self.last_ping_at = datetime.now(UTC)
            logger.warning(f"Keep-Alive ciclo falhou em todos os alvos: {last_error}")

    async def _run_loop(self) -> None:
        # Aguarda 10 segundos iniciais para estabilização de startup
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=10.0)
            return
        except TimeoutError:
            pass

        logger.info(f"Serviço de Keep-Alive iniciado. Intervalo: {self.interval_seconds}s")

        while not self._stop_event.is_set():
            try:
                await self._ping_once()
            except Exception as e:
                logger.error(f"Exceção não tratada no ciclo de Keep-Alive: {e!s}")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval_seconds)
            except TimeoutError:
                pass

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="keepalive-worker")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._stop_event.set()
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            logger.info("Serviço de Keep-Alive encerrado com sucesso.")


# Instância global singleton do Keep-Alive
keepalive_service = KeepAliveService(
    interval_seconds=settings.KEEPALIVE_INTERVAL_SECONDS,
    ping_public_url=settings.KEEPALIVE_PING_PUBLIC_URL
)
