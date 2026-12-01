# ==============================================================================
# Dockerfile para Deploy em Nuvem (Render / Cloud Runtime)
# ==============================================================================
FROM python:3.13-slim

# Evita que o Python gere arquivos .pyc e faz flush imediato de stdout/stderr
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    HOST=0.0.0.0

WORKDIR /app

# Instala dependências mínimas do sistema operacional
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    gcc \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Instala dependências do Python
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copia código-fonte e migrações
COPY . .

# Cria diretório de dados persistentes para SQLite e dá permissão ao usuário
RUN mkdir -p /app/data && chmod 777 /app/data

# Usuário de execução não-root
RUN useradd -m -u 1001 appuser && chown -R appuser:appuser /app
USER appuser

# Expõe a porta que será vinculada em runtime
EXPOSE 8000

# Script de entrada gerenciado pelo Supervisor Resiliente (auto-restart infinito)
CMD ["python", "run_server.py"]
