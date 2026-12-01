"""
Supervisor de Processo e Guardião de Resiliência para ZapFlow AI.
Garante que o Uvicorn seja reiniciado instantaneamente em caso de qualquer falha
não tratada, mantendo o serviço online 24/7.
"""

import logging
import os
import signal
import subprocess
import sys
import time

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [SUPERVISOR] %(levelname)s: %(message)s"
)
logger = logging.getLogger("supervisor")

should_terminate = False
current_process: subprocess.Popen | None = None


def handle_shutdown(signum, frame):
    global should_terminate, current_process
    sig_name = signal.Signals(signum).name if hasattr(signal, "Signals") else str(signum)
    logger.info(f"Sinal de término recebido ({sig_name}). Encerrando subprocesso de forma graciosa...")
    should_terminate = True
    if current_process and current_process.poll() is None:
        try:
            current_process.terminate()
        except Exception:
            pass


def main():
    global current_process, should_terminate

    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, handle_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_shutdown)

    port = os.environ.get("PORT", "8000")
    host = os.environ.get("HOST", "0.0.0.0")

    # Executa Alembic upgrade prévio
    logger.info("Executando migrações Alembic prévias...")
    try:
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
        logger.info("Migrações Alembic concluídas com sucesso.")
    except Exception as e:
        logger.warning(f"Aviso ao executar migrações Alembic: {e!s}. Prosseguindo com startup...")

    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        host,
        "--port",
        port
    ]

    consecutive_crashes = 0
    backoff = 2

    logger.info(f"Iniciando loop do Supervisor Infinito. Comando: {' '.join(cmd)}")

    while not should_terminate:
        start_time = time.time()
        try:
            current_process = subprocess.Popen(cmd)
            current_process.wait()
            exit_code = current_process.returncode
        except Exception as exc:
            logger.error(f"Erro ao despachar subprocesso Uvicorn: {exc!s}")
            exit_code = 1

        duration = time.time() - start_time

        if should_terminate:
            logger.info("Supervisor finalizado por solicitação externa.")
            break

        if exit_code == 0:
            logger.info("Processo finalizou com código 0. Reiniciando por garantia de serviço contínuo...")
            consecutive_crashes = 0
            time.sleep(1)
        else:
            consecutive_crashes += 1
            if duration > 60:
                consecutive_crashes = 1
                backoff = 2
            else:
                backoff = min(backoff * 2, 30)

            logger.error(
                f"Uvicorn caiu com código {exit_code} após {round(duration, 1)}s. "
                f"Reiniciando tentativa #{consecutive_crashes} em {backoff}s..."
            )
            time.sleep(backoff)


if __name__ == "__main__":
    main()
