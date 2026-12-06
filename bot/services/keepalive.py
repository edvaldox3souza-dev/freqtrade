import asyncio
import logging
import time
from datetime import UTC, datetime

import httpx

from bot.config import settings

logger = logging.getLogger("brazil_iptv.keepalive")


class KeepAliveService:
    """Mantém o Web Service ativo no Render com pings periódicos no endpoint público /health."""

    def __init__(
        self,
        interval_seconds: int = 180,
        ping_public_url: bool = True,
    ) -> None:
        self.interval_seconds = interval_seconds
        self.ping_public_url = ping_public_url
        self.started_at: datetime = datetime.now(UTC)
        self.last_ping_at: datetime | None = None
        self.last_ping_status: str = "never_run"
        self.last_ping_latency_ms: float = 0.0
        self.total_pings: int = 0
        self.successful_pings: int = 0
        self.failed_pings: int = 0
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def get_stats(self) -> dict[str, object]:
        uptime = round((datetime.now(UTC) - self.started_at).total_seconds(), 2)
        return {
            "enabled": settings.KEEPALIVE_ENABLED,
            "uptime_seconds": uptime,
            "interval_seconds": self.interval_seconds,
            "last_ping_at": self.last_ping_at.isoformat() if self.last_ping_at else None,
            "last_ping_status": self.last_ping_status,
            "last_ping_latency_ms": self.last_ping_latency_ms,
            "total_pings": self.total_pings,
            "successful_pings": self.successful_pings,
            "failed_pings": self.failed_pings,
        }

    def _build_targets(self) -> list[str]:
        targets: list[str] = []
        base_public = settings.effective_webhook_base_url() or settings.effective_website_url()
        if self.ping_public_url and base_public.startswith(("https://", "http://")):
            targets.append(f"{base_public.rstrip('/')}/health")
        targets.append(f"http://127.0.0.1:{settings.PORT}/health")
        return targets

    async def ping_once(self) -> bool:
        targets = self._build_targets()
        headers = {
            "User-Agent": "BrazilIPTV-KeepAlive/1.0",
            "X-Keep-Alive": "true",
        }
        self.total_pings += 1
        last_error: str = "unknown"

        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            for url in targets:
                t0 = time.perf_counter()
                try:
                    resp = await client.get(url, headers=headers)
                    latency = round((time.perf_counter() - t0) * 1000, 2)
                    if resp.status_code == 200:
                        self.successful_pings += 1
                        self.last_ping_status = f"ok ({resp.status_code}) {url}"
                        self.last_ping_latency_ms = latency
                        self.last_ping_at = datetime.now(UTC)
                        logger.info("Keep-Alive ping OK: %s (%.1fms)", url, latency)
                        return True
                    last_error = f"HTTP {resp.status_code} on {url}"
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    logger.debug("Keep-Alive falha em %s: %s", url, exc)

        self.failed_pings += 1
        self.last_ping_status = f"failed: {last_error}"
        self.last_ping_at = datetime.now(UTC)
        logger.warning("Keep-Alive falhou em todos os alvos: %s", last_error)
        return False

    async def _run_loop(self) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=15.0)
            return
        except TimeoutError:
            pass

        logger.info("Keep-Alive iniciado (intervalo=%ss).", self.interval_seconds)
        while not self._stop_event.is_set():
            try:
                await self.ping_once()
            except Exception as exc:
                logger.warning("Erro inesperado no Keep-Alive: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval_seconds)
            except TimeoutError:
                pass

    def start(self) -> None:
        if self._task is None or self._task.done():
            self.interval_seconds = max(30, int(settings.KEEPALIVE_INTERVAL_SECONDS))
            self.ping_public_url = bool(settings.KEEPALIVE_PING_PUBLIC_URL)
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="brazil-iptv-keepalive")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._stop_event.set()
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            logger.info("Keep-Alive encerrado com segurança.")


keepalive_service = KeepAliveService(
    interval_seconds=settings.KEEPALIVE_INTERVAL_SECONDS,
    ping_public_url=settings.KEEPALIVE_PING_PUBLIC_URL,
)
