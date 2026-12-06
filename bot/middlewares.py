import contextlib
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from bot.config import settings


class ThrottlingMiddleware(BaseMiddleware):
    """Middleware anti-flood com buckets independentes para mensagens e cliques inline."""

    def __init__(self, rate_seconds: float | None = None) -> None:
        self.rate_seconds = (
            rate_seconds if rate_seconds is not None else settings.THROTTLE_RATE_SECONDS
        )
        self._last_seen: dict[tuple[int, str], float] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)

        # Se há estado FSM ativo (ex.: usuário digitando credenciais logo após clicar no botão),
        # não descartamos mensagens por flood de clique anterior.
        fsm_state = data.get("state")
        if isinstance(event, Message) and fsm_state is not None:
            current_state = await fsm_state.get_state()
            if current_state is not None:
                return await handler(event, data)

        bucket = "cb" if isinstance(event, CallbackQuery) else "msg"
        key = (user.id, bucket)
        now = time.monotonic()
        last = self._last_seen.get(key)
        if last is not None and (now - last) < self.rate_seconds:
            if isinstance(event, CallbackQuery):
                with contextlib.suppress(Exception):
                    await event.answer("⏳ Aguarde um instante...", show_alert=False)
            return None

        self._last_seen[key] = now
        if len(self._last_seen) > 5000:
            cutoff = now - max(self.rate_seconds * 4, 10.0)
            self._last_seen = {k: ts for k, ts in self._last_seen.items() if ts >= cutoff}

        return await handler(event, data)
