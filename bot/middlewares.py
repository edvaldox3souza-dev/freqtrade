import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from bot.config import settings


class ThrottlingMiddleware(BaseMiddleware):
    """Middleware anti-flood para proteger mensagens e cliques inline."""

    def __init__(self, rate_seconds: float | None = None) -> None:
        self.rate_seconds = (
            rate_seconds if rate_seconds is not None else settings.THROTTLE_RATE_SECONDS
        )
        self._last_seen: dict[int, float] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)

        now = time.monotonic()
        last = self._last_seen.get(user.id, 0.0)
        if now - last < self.rate_seconds:
            if isinstance(event, CallbackQuery):
                await event.answer("⏳ Aguarde um instante...", show_alert=False)
            elif isinstance(event, Message):
                return None
            return None

        self._last_seen[user.id] = now
        if len(self._last_seen) > 5000:
            cutoff = now - max(self.rate_seconds * 4, 10.0)
            self._last_seen = {uid: ts for uid, ts in self._last_seen.items() if ts >= cutoff}

        return await handler(event, data)
