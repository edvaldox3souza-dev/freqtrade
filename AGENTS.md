# AGENTS.md - Diretrizes Técnicas e Operacionais do Projeto

## 1. Visão Geral do Sistema
SaaS Multi-tenant para venda de assinaturas e orquestração de Assistentes de Inteligência Artificial para WhatsApp, com:
- **Bot de Onboarding/Vendas Telegram** (aiogram v3 integrado via webhook).
- **Backend FastAPI** assíncrono com suporte multi-tenant (SQLAlchemy 2.0 Async, Alembic, SQLite/PostgreSQL).
- **Painel do Cliente** mobile-first em Jinja2 + HTMX + TailwindCSS.
- **Gateway WhatsApp** abstraído com suporte inicial a WAHA (WhatsApp HTTP API) rodando em Docker, com autenticação HMAC-SHA512.
- **Integração de Pagamento PIX** com **PushinPay** (`POST /api/pix/cashIn` com valor em centavos) e fallback para Mercado Pago.
- **Módulo de Aquisição de Números Virtuais** (5sim.net via pairing code no WAHA, com avisos de risco).
- **Deploy na Nuvem Altare** (Python runtime, bind em `0.0.0.0:$PORT`).

---

## 2. Estrutura do Projeto
```text
.
├── AGENTS.md                   # Diretrizes operacionais para agentes e desenvolvedores
├── README.md                   # Documentação do projeto, arquitetura e deploy na Altare
├── Dockerfile                  # Container da aplicação FastAPI + Bot
├── docker-compose.yml          # Orquestração do gateway WAHA local/produção
├── requirements.txt            # Dependências Python
├── .env.example                # Variáveis de ambiente modelo
├── alembic.ini                 # Configuração de migrações Alembic
├── alembic/                    # Versões e scripts de migração do banco
├── app/
│   ├── __init__.py
│   ├── main.py                 # Ponto de entrada FastAPI e ciclo de vida
│   ├── core/
│   │   ├── config.py           # Configurações com Pydantic Settings
│   │   ├── security.py         # Hashing (argon2/bcrypt), JWT (15min + refresh), Fernet
│   │   ├── database.py         # Engine assíncrono SQLAlchemy e dependência de sessão
│   │   └── middleware.py       # Extração de tenant_id, Rate Limiting e logging estruturado
│   ├── models/
│   │   ├── __init__.py
│   │   ├── base.py
│   │   ├── tenant.py           # Tenants, usuários e assinaturas
│   │   ├── assistant.py        # Configurações do bot, horários e chaves LLM
│   │   └── payment.py          # Transações PIX e histórico
│   ├── schemas/
│   │   ├── auth.py
│   │   ├── assistant.py
│   │   ├── payment.py
│   │   └── webhook.py
│   ├── providers/
│   │   ├── llm/                # Interface abstrata LLMProvider (OpenAI e Gemini)
│   │   ├── whatsapp/           # Interface abstrata WhatsAppProvider (WAHA)
│   │   ├── payment/            # Interface abstrata PaymentProvider (Mercado Pago)
│   │   └── virtual_number/     # Interface abstrata VirtualNumberProvider (5sim)
│   ├── services/
│   │   ├── auth_service.py
│   │   ├── tenant_service.py
│   │   ├── payment_service.py
│   │   ├── bot_orchestrator.py # Recebe webhook WAHA -> verifica assinatura -> chama LLM -> responde
│   │   └── fivesim_service.py
│   ├── telegram_bot/           # Bot aiogram v3 para vendas e onboarding
│   │   ├── bot.py
│   │   └── handlers.py
│   ├── api/
│   │   ├── v1/
│   │   │   ├── auth.py
│   │   │   ├── tenant.py
│   │   │   ├── assistant.py
│   │   │   ├── webhooks.py     # Webhooks Mercado Pago, WAHA e Telegram
│   │   │   └── virtual_number.py
│   │   └── web/                # Rotas web que servem templates Jinja2 + HTMX
│   └── templates/              # Templates Jinja2 (Dashboard, Login, Assistente, 5sim)
└── tests/
    ├── conftest.py
    ├── test_auth.py
    ├── test_payment.py
    └── test_waha_webhook.py
```

---

## 3. Comandos de Setup e Desenvolvimento

### Criar e ativar ambiente virtual:
```bash
python -m venv venv
# Linux / macOS:
source venv/bin/activate
# Windows:
.\venv\Scripts\Activate.ps1
```

### Instalar dependências:
```bash
pip install -r requirements.txt
```

### Configurar variáveis de ambiente:
```bash
cp .env.example .env
# Preencha as credenciais no .env
```

### Executar migrações do banco de dados:
```bash
alembic upgrade head
```

### Executar a aplicação localmente:
```bash
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

---

## 4. Comandos de Testes e Qualidade

### Rodar a suite completa de testes unitários:
```bash
pytest -v
```

### Rodar testes específicos com cobertura:
```bash
pytest --cov=app tests/
```

### Verificação de formatação e análise estática (Ruff):
```bash
ruff check app tests
ruff format --check app tests
```

### Auditoria de Segurança SAST (Bandit):
```bash
ruff check --select S app
```

---

## 5. Convenções de Código e Engenharia
- **Assincronismo:** Todas as rotas I/O bound e acessos a banco devem ser `async/await`.
- **Injeção de Dependências:** Sessões de banco de dados e provedores devem ser injetados via `fastapi.Depends`.
- **Multi-tenancy:** Nenhuma entidade de tenant pode ser acessada ou alterada sem validação do `tenant_id` correspondente.
- **Segurança de Segredos:**
  - Chaves de API das LLMs dos clientes são criptografadas no banco via `cryptography.fernet.Fernet` utilizando a chave mestra `ENCRYPTION_KEY`.
  - Assinaturas de webhooks do WAHA utilizam validação rigorosa com `HMAC-SHA512` em tempo constante (`hmac.compare_digest`).
- **Tratamento de Exceções:** Sem exceções genéricas desgovernadas. Uso de logs estruturados com `logging` padrão ou `structlog`.

---

## 6. Instruções de Deploy na Altare
- A plataforma Altare atribui portas dinamicamente através da variável de ambiente `PORT`. O servidor deve sempre escutar em `0.0.0.0` com fallback para a porta 8000 se `PORT` não estiver definida.
- Não há terminação HTTPS nativa gerenciada: utilizar Caddy ou Cloudflare Tunnel para expor o domínio público com TLS/HTTPS válido para os webhooks do Telegram e Mercado Pago.
- Persistência: Usar SQLite montado em volume `/data/database.sqlite3` ou URL de conexão externa para PostgreSQL (`DATABASE_URL`).
