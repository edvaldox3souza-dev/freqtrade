#!/usr/bin/env python3
"""
Unified Cloud Supervisor & Keep-Alive Runner — Brazil SmS Store
Executa em paralelo com auto-healing instantâneo no Render (Linux/Docker):
  1. Loja Web PWA + Health Check (web_app/server.py em 0.0.0.0:$PORT)
  2. Bot Principal (@BrazilSmSOfficialBot - bot_service.py)
  3. Bot de Suporte IA (@BrazilSmSSuporteBot - support_service.py)
  4. Keep-Alive HTTP pinger a cada 180s
"""

import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [CLOUD-RUNNER] %(levelname)s: %(message)s",
)
logger = logging.getLogger("cloud_runner")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)

for cfg_name in ("marketing_config.json", "marketing_history.json"):
    src = BASE_DIR / cfg_name
    dst = DATA_DIR / cfg_name
    if src.exists() and not dst.exists():
        shutil.copy2(src, dst)

SERVICES = [
    {
        "name": "WebApp_PWA",
        "cmd": [sys.executable, "-u", str(BASE_DIR / "web_app" / "server.py")],
        "cwd": str(BASE_DIR),
    },
    {
        "name": "BrazilSmS_MainBot",
        "cmd": [sys.executable, "-u", str(BASE_DIR / "bot_service.py")],
        "cwd": str(BASE_DIR),
    },
    {
        "name": "BrazilSmS_SupportBot",
        "cmd": [sys.executable, "-u", str(BASE_DIR / "support_service.py")],
        "cwd": str(BASE_DIR),
    },
]

stop_event = threading.Event()


def keepalive_worker() -> None:
    """Mantém o serviço web ativo com pings periódicos no /health."""
    time.sleep(15)
    port = os.getenv("PORT", "8080")
    ext_url = (os.getenv("WEBSITE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    targets = []
    if ext_url.startswith("http"):
        targets.append(f"{ext_url}/health")
    targets.append(f"http://127.0.0.1:{port}/health")

    while not stop_event.is_set():
        for url in targets:
            try:
                r = httpx.get(url, timeout=10.0)
                if r.status_code == 200:
                    logger.info(f"[KEEP-ALIVE] Ping OK ({r.status_code}) em {url}")
                    break
            except Exception as exc:
                logger.debug(f"[KEEP-ALIVE] Falha em {url}: {exc}")
        stop_event.wait(180)


def main() -> None:
    procs: dict[str, dict] = {}

    def start_svc(svc: dict) -> subprocess.Popen:
        logger.info(f"Iniciando serviço {svc['name']}...")
        p = subprocess.Popen(svc["cmd"], cwd=svc["cwd"], env=os.environ.copy())
        logger.info(f"Serviço {svc['name']} iniciado com PID {p.pid}")
        return p

    def handle_signal(signum, frame) -> None:
        logger.info(f"Sinal {signum} recebido. Encerrando todos os serviços...")
        stop_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    for svc in SERVICES:
        procs[svc["name"]] = {
            "cfg": svc,
            "proc": start_svc(svc),
            "last_start": time.time(),
            "failures": 0,
        }

    ka_thread = threading.Thread(target=keepalive_worker, daemon=True)
    ka_thread.start()

    try:
        while not stop_event.is_set():
            for name, entry in procs.items():
                p: subprocess.Popen = entry["proc"]
                rc = p.poll()
                if rc is not None:
                    elapsed = time.time() - entry["last_start"]
                    if elapsed < 15:
                        entry["failures"] += 1
                        delay = min(2 ** entry["failures"], 60)
                    else:
                        entry["failures"] = 0
                        delay = 2
                    logger.warning(
                        f"[{name}] Processo encerrou (exit={rc}). Reiniciando em {delay}s..."
                    )
                    if stop_event.wait(delay):
                        break
                    entry["proc"] = start_svc(entry["cfg"])
                    entry["last_start"] = time.time()
            stop_event.wait(5)
    finally:
        for name, entry in procs.items():
            p = entry["proc"]
            if p.poll() is None:
                logger.info(f"Parando {name} (PID {p.pid})...")
                p.terminate()
        for name, entry in procs.items():
            p = entry["proc"]
            try:
                p.wait(timeout=8)
            except subprocess.TimeoutExpired:
                p.kill()
        logger.info("Todos os serviços encerrados com segurança.")


if __name__ == "__main__":
    main()
