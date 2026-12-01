# SaaS AI WhatsApp Assistant • Multi-tenant Platform

Plataforma SaaS multi-tenant para monetização, onboarding automatizado e orquestração de Assistentes Virtuais de Inteligência Artificial para WhatsApp, com processamento via modelos **OpenAI (GPT-4o-mini)** e **Google Gemini Flash**.

---

## 🏗 Arquitetura do Sistema

```mermaid
flowchart TD
    subgraph Aquisição e Onboarding
        U[Cliente no Telegram] -->|/start e /planos| TB[Bot aiogram v3]
        TB -->|Gera Cobrança PIX| PIP[PushinPay / Mercado Pago]
        PIP -->|Webhook Pagamento Aprovado| WH_PIP[FastAPI /webhooks/pushinpay]
        WH_PIP -->|Ativa Assinatura & Cria Tenant| DB[(Banco de Dados)]
        WH_PIP -->|Envia Credenciais de Acesso| TB
    end

    subgraph Painel do Cliente
        C[Cliente Web] -->|Login JWT + Cookies| DASH[Painel Jinja2 + HTMX]
        DASH -->|Configura Prompt, LLM e Horários| API[FastAPI Core]
        DASH -->|Conectar via QR ou Pairing Code| WPROV[WAHA Gateway]
        DASH -->|Beta: Compra Número Virtual| FS[5sim.net Provider]
    end

    subgraph Operação do Assistente WhatsApp
        WAPP[Usuário no WhatsApp] -->|Envia Mensagem| WAHA[WAHA Docker]
        WAHA -->|Webhook com HMAC-SHA512| WH_WAHA[FastAPI /webhooks/waha]
        WH_WAHA -->|1. Valida Assinatura Ativa| ORCH[Bot Orchestrator]
        ORCH -->|2. Valida Horário Comercial| HC{Dentro do Horário?}
        HC -->|Não| MSG_HORA[Responde Mensagem de Ausência]
        HC -->|Sim| MEM[Memória de Contexto Recente]
        MEM -->|3. Histórico + Prompt| LLM[LLM Provider: OpenAI / Gemini]
        LLM -->|Gera Resposta| ORCH
        ORCH -->|Envia Mensagem| WAHA
        WAHA -->|Entrega Resposta| WAPP
    end
```

---

## 🚀 Decisões Técnicas Fundamentadas

1. **FastAPI + SQLAlchemy 2.0 Async + Alembic:**
   - Comunicação 100% não bloqueante (`async/await`) em todas as operações de banco e clientes HTTP (`httpx`), permitindo alto throughput com baixo consumo de memória.
   - Suporte unificado tanto para **SQLite** em volume persistente quanto para **PostgreSQL** externo sem nenhuma alteração no código de negócio, bastando alterar `DATABASE_URL`.

2. **Frontend com Jinja2 + HTMX + Tailwind CSS:**
   - Abordagem *Hypermedia-Driven*: permite reatividade e transições suaves de estado (QR Code em tempo real, atualização de badges e feedback de salvamento) sem o overhead de build chains Node.js, empacotadores ou quebras de hydration.
   - Design 100% *mobile-first*, adaptado para empresários gerenciarem seus assistentes diretamente pelo smartphone.

3. **Segurança Extrema (Zero Trust):**
   - **Autenticação:** Hashing de senhas com `bcrypt` (12 rounds) e tokens JWT de curta duração (15 minutos) com `refresh_token` seguro de 7 dias.
   - **Criptografia Simétrica Fernet:** As chaves de API dos clientes (OpenAI e Gemini) são criptografadas no banco de dados em repouso com `cryptography.fernet.Fernet`, utilizando a chave mestra `ENCRYPTION_KEY`.
   - **Assinatura HMAC-SHA512:** Todos os webhooks recebidos do gateway WAHA passam por validação estrita de integridade contra o segredo compartilhado `WAHA_WEBHOOK_SECRET` com `hmac.compare_digest` (prevenção de timing attacks).
   - **Isolamento Multi-tenant:** Todas as consultas, alterações e orquestrações filtram estritamente pelo `tenant_id` autenticado. Mensagens de WhatsApp são bloqueadas instantaneamente se a assinatura estiver expirada (`subscription_active_until < now`).

4. **Gateway WhatsApp Abstraído (WAHA):**
   - Cada cliente/tenant possui sua própria sessão isolada com nome padronizado `tenant_<uuid>`.
   - Suporte a conexão tradicional por **QR Code** e por **Pairing Code** (código numérico de 8 dígitos sem necessidade de câmera).

---

## ⚠️ Análise do Módulo 5sim.net (Números Virtuais)

O módulo de números virtuais foi implementado como uma opção **BETA** e **complementar**:

1. **Risco Crítico de Banimento:**
   - Provedores como 5sim.net utilizam números temporários/reciclados de VOIP ou chips descartáveis. A Meta/WhatsApp possui algoritmos heurísticos agressivos que identificam e banem essas faixas rapidamente.
   - O painel exibe um termo de responsabilidade obrigatório onde o usuário confirma estar ciente do risco antes de realizar a compra.
2. **Eliminação do SMS via Pairing Code:**
   - O sistema utiliza a API do WAHA para gerar o código de pareamento (*pairing code*) diretamente para o número adquirido no 5sim, eliminando o gargalo de esperar e decodificar SMS de confirmação.

---

## 🌐 Guia de Deploy na Plataforma Altare

A plataforma **Altare** fornece ambientes Linux com portas dinâmicas e sem terminação HTTPS gerenciada nativamente.

### 1. Configuração do Runtime Altare
A aplicação foi desenvolvida para respeitar as variáveis de ambiente do runtime Altare:
- O servidor faz bind automático em `0.0.0.0` e lê a porta da variável `$PORT` (com fallback para 8000).
- Dados do SQLite devem ser gravados em volume persistente (ex: `/data/database.sqlite3` ou `/app/data/data.db`).

### 2. Configuração de Proxy Reverso (Caddy) com HTTPS
Os webhooks do **Telegram Bot API** e do **Mercado Pago** exigem obrigatoriamente um endpoint público com certificado TLS/HTTPS válido.

Exemplo de `Caddyfile` para rodar na máquina Altare ou VPS:
```caddy
meuassistente.seudominio.com {
    reverse_proxy localhost:8000 {
        header_up X-Forwarded-Proto https
        header_up Host {host}
    }
}
```

Ou via **Cloudflare Tunnel**:
```bash
cloudflared tunnel --url http://localhost:8000
```

### 3. Deploy via Docker Compose
No seu servidor Altare:
```bash
# 1. Clone o repositório
git clone <seu-repositorio>
cd render_quant_deploy

# 2. Crie o arquivo .env de produção
cp .env.example .env
# Preencha JWT_SECRET, ENCRYPTION_KEY, MERCADO_PAGO_ACCESS_TOKEN e TELEGRAM_BOT_TOKEN

# 3. Suba os containers
docker-compose up -d --build
```

---

## 🧪 Suíte de Testes Automatizados

Para executar os testes com banco isolado em memória:

```bash
# Rodar todos os testes
pytest -v

# Rodar com relatório de cobertura
pytest --cov=app tests/

# Auditoria de segurança SAST (Bandit)
ruff check --select S app
```

### Casos de Teste Validados:
- ✅ `test_login_invalid_credentials_returns_401`: Rejeição imediata de credenciais incorretas com status 401.
- ✅ `test_login_success_and_protected_route`: Autenticação e emissão de JWT com acesso a rotas protegidas.
- ✅ `test_pushinpay_provider_cents_conversion_and_mock`: Conversão exata de valores para centavos inteiros e criação de PIX na PushinPay.
- ✅ `test_pushinpay_pix_order_generation_and_webhook_approval`: Fluxo completo de cobrança PushinPay, notificação de webhook, idempotência e ativação de tenant.
- ✅ `test_payment_pix_order_generation_and_webhook_approval`: Compatibilidade com Mercado Pago.
- ✅ `test_waha_webhook_rejects_missing_hmac_signature`: Bloqueio de webhooks sem HMAC.
- ✅ `test_waha_webhook_rejects_invalid_hmac_signature`: Bloqueio de webhooks com HMAC incorreto.
- ✅ `test_waha_webhook_accepts_valid_hmac_and_updates_status`: Validação de HMAC legítimo e atualização de sessão.
- ✅ `test_waha_webhook_rejects_expired_subscription`: Bloqueio de mensagens do WhatsApp para tenants com assinatura vencida.
