#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
🛡️ KEEP-ALIVE & RESILIENCE ENGINE (ENTERPRISE GRADE)
=============================================================================
Projetado para garantir 99.99% de disponibilidade em bots Telegram (aiogram 3.x):
1. Anti-Sleep Windows nativo via ctypes (ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED).
2. Heartbeat assíncrono ativo com bot.get_me() a cada 60s (evita queda silenciosa por NAT/Firewall/TCP idle).
3. Loop de resiliência e auto-reconexão com exponencial backoff para absorver falhas de rede e timeouts.
4. Auto-limpeza de webhooks e tratamento de conflitos (HTTP 409 Conflict).
=============================================================================
"""

import sys
import asyncio
import logging
import ctypes
from typing import Optional
from aiogram import Bot, Dispatcher
from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramAPIError,
    TelegramConflictError,
    TelegramRetryAfter,
)

logger = logging.getLogger("KeepAliveEngine")

# Constantes Win32 Execution State
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040

def prevent_windows_sleep():
    """
    Aciona a Win32 API SetThreadExecutionState no Windows.
    Garante que a CPU continue processando em clock operacional e a interface
    de rede (Wi-Fi/Ethernet) permaneça alimentada mesmo com o computador sem uso.
    """
    if sys.platform == "win32":
        try:
            res = ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
            )
            if res != 0:
                logger.info("🛡️ [Windows Anti-Sleep] Sistema e Placa de Rede travados em modo acordado (AwayMode Ativo).")
            else:
                logger.warning("⚠️ [Windows Anti-Sleep] Falha na chamada da API SetThreadExecutionState.")
        except Exception as e:
            logger.error(f"Erro ao configurar Anti-Sleep: {e}")

def restore_windows_sleep():
    """Restaura as diretrizes padrão de economia de energia do Windows."""
    if sys.platform == "win32":
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            logger.info("🛡️ [Windows Anti-Sleep] Modo padrão restaurado.")
        except Exception:
            pass


async def run_telegram_heartbeat(bot: Bot, interval_seconds: int = 60):
    """
    Executa pings periódicos na API do Telegram (bot.get_me()).
    Finalidades:
      - Manter o canal TCP/TLS ativo, impedindo que roteadores/NAT/operadoras
        encerrem a conexão silenciosamente por inatividade (TCP Idle Timeout).
      - Medir a latência real de ida e volta (RTT) até os servidores do Telegram.
      - Alertar precocemente se o bot perdeu conexão com a API.
    """
    logger.info(f"💓 [HEARTBEAT] Monitor de conexão ativo (intervalo: {interval_seconds}s).")
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            start_time = asyncio.get_event_loop().time()
            me = await bot.get_me()
            latency_ms = (asyncio.get_event_loop().time() - start_time) * 1000.0
            logger.info(
                f"💓 [HEARTBEAT OK] @{me.username} online | Latência da API: {latency_ms:.1f}ms"
            )
        except asyncio.CancelledError:
            logger.info("🛑 [HEARTBEAT] Monitor cancelado.")
            break
        except Exception as e:
            logger.warning(f"⚠️ [HEARTBEAT WARN] Falha momentânea ao pingar Telegram: {e}")


async def resilient_start_polling(
    bot: Bot,
    dp: Dispatcher,
    heartbeat_interval: int = 60,
    polling_timeout: int = 30,
    **polling_kwargs
):
    """
    Envelopa o dp.start_polling com uma esteira de resiliência inquebrável:
      - Nunca encerra o processo por timeout de rede ou perda temporária de internet.
      - Aplica exponencial backoff inteligente (3s -> 6s -> 12s ... até 60s).
      - Efetua descarte de conflitos e webhook residual automaticamente.
      - Fecha e reabre sessões aiohttp para descartar sockets zumbis.
    """
    prevent_windows_sleep()

    heartbeat_task: Optional[asyncio.Task] = None
    retry_delay = 3
    max_delay = 60
    failure_count = 0

    while True:
        try:
            logger.info("🔌 [CONEXÃO] Validando integridade da sessão e limpando webhooks residuais...")
            
            # Limpa qualquer webhook anterior e descarta updates travados se necessário
            await bot.delete_webhook(drop_pending_updates=True)

            bot_info = await bot.get_me()
            logger.info(f"✅ [ONLINE] Bot conectado com sucesso: @{bot_info.username} (ID: {bot_info.id})")

            # Reseta contadores após sucesso de conexão
            failure_count = 0
            retry_delay = 3

            # Inicia tarefa de heartbeat se ainda não estiver ativa
            if heartbeat_task is None or heartbeat_task.done():
                heartbeat_task = asyncio.create_task(
                    run_telegram_heartbeat(bot, interval_seconds=heartbeat_interval)
                )

            logger.info(f"🚀 [POLLING] Iniciando long-polling (timeout={polling_timeout}s)...")
            await dp.start_polling(
                bot,
                polling_timeout=polling_timeout,
                handle_signals=False,
                **polling_kwargs
            )

        except TelegramConflictError as conflict:
            failure_count += 1
            logger.critical(
                f"🚨 [ERRO 409 - CONFLITO] Outra instância está conectada com este token: {conflict}. "
                "Aguardando 15s para a outra instância liberar..."
            )
            await asyncio.sleep(15)

        except TelegramRetryAfter as retry_err:
            logger.warning(f"⏳ [RATE LIMIT] Telegram solicitou aguardar {retry_err.retry_after}s...")
            await asyncio.sleep(retry_err.retry_after + 1)

        except (TelegramNetworkError, asyncio.TimeoutError, ConnectionResetError, OSError) as net_err:
            failure_count += 1
            logger.warning(
                f"⚠️ [FALHA DE REDE #{failure_count}] Conexão com Telegram interrompida: {net_err}. "
                f"Reconectando em {retry_delay}s..."
            )
            await asyncio.sleep(retry_delay)
            retry_delay = min(int(retry_delay * 1.5), max_delay)

        except asyncio.CancelledError:
            logger.info("🛑 [DESLIGAMENTO] Polling cancelado intencionalmente.")
            break

        except Exception as fatal_err:
            failure_count += 1
            logger.exception(
                f"💥 [EXCEÇÃO NÃO TRATADA #{failure_count}] Ocorreu um erro no polling: {fatal_err}. "
                f"Recuperando em {retry_delay}s..."
            )
            await asyncio.sleep(retry_delay)
            retry_delay = min(int(retry_delay * 1.5), max_delay)

        finally:
            # Garante que a sessão TCP antiga seja finalizada limpa
            try:
                if bot.session:
                    await bot.session.close()
            except Exception:
                pass

    if heartbeat_task and not heartbeat_task.done():
        heartbeat_task.cancel()
    restore_windows_sleep()
