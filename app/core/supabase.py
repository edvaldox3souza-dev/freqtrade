import logging
from typing import Any

from supabase import Client, create_client

from app.core.config import settings

logger = logging.getLogger("app.core.supabase")

_supabase_client: Client | None = None


def get_supabase_client() -> Client | None:
    """Retorna uma instância singleton do cliente Supabase configurada."""
    global _supabase_client
    if _supabase_client is not None:
        return _supabase_client

    if not settings.SUPABASE_URL or not settings.SUPABASE_SECRET_KEY:
        logger.warning("SUPABASE_URL ou SUPABASE_SECRET_KEY não estão configurados.")
        return None

    try:
        _supabase_client = create_client(
            settings.SUPABASE_URL,
            settings.SUPABASE_SECRET_KEY
        )
        logger.info("Cliente Supabase inicializado com sucesso para: %s", settings.SUPABASE_URL)
        return _supabase_client
    except Exception as e:
        logger.error("Falha ao inicializar cliente Supabase: %s", e)
        return None


async def execute_supabase_rpc(function_name: str, params: dict[str, Any] | None = None) -> Any:
    """Executa uma RPC function no Supabase."""
    client = get_supabase_client()
    if not client:
        raise RuntimeError("Cliente Supabase não inicializado.")
    return client.rpc(function_name, params or {}).execute()
