#!/usr/bin/env python3
"""
Supervisor Resiliente de Processo Único — Brazil SmS Store (Render Cloud)
Mantém o servidor unificado (Loja Web PWA + Webhook Bot Principal + Webhook Suporte IA)
em execução contínua com auto-healing em caso de falha inesperada.
"""

import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [SUPERVISOR] %(levelname)s: %(message)s",
)
logger = logging.getLogger("cloud_runner")

BASE_DIR = Path(__file__).resolve().parent
should_stop = False
current_proc: subprocess.Popen | None = None


def handle_sig(signum, frame) -> None:
    global should_stop, current_proc
    logger.info(f"Sinal {signum} recebido. Encerrando servidor...")
    should_stop = True
    if current_proc and current_proc.poll() is None:
        current_proc.terminate()


def main() -> None:
    global current_proc
    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    port = os.getenv("PORT", "8080")
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "web_app.server:app",
        "--host",
        "0.0.0.0",
        "--port",
        port,
    ]

    failures = 0
    while not should_stop:
        t0 = time.time()
        logger.info(f"Iniciando servidor unificado na porta {port}...")
        current_proc = subprocess.Popen(cmd, cwd=str(BASE_DIR), env=os.environ.copy())
        rc = current_proc.wait()

        if should_stop:
            break

        elapsed = time.time() - t0
        if elapsed > 60:
            failures = 0
            delay = 2
        else:
            failures += 1
            delay = min(2 ** failures, 30)

        logger.warning(f"Servidor encerrou com exit={rc} após {elapsed:.1f}s. Reiniciando em {delay}s...")
        time.sleep(delay)


if __name__ == "__main__":
    main()
