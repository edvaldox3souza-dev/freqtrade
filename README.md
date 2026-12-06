# Brazil IPTV Bot (`@BrazilIPTVBot`)

Bot Telegram em **aiogram 3.x + SQLAlchemy 2.0 Async + Supabase PostgreSQL + Dispatcharr / Xtream Codes API** para **venda de assinaturas IPTV** e **gestão de revendedores por créditos**.

## Funcionalidades
- **Integração Nativa com Dispatcharr (`https://dispatcharr.go.altare.global`):**
  - Provisionamento automático de usuários XC/M3U com `stream_limit` e `xc_password` ao ativar Teste Grátis, Plano ou Revenda.
  - Catálogo ao vivo (`Canais`, `Filmes`, `Séries`) e busca de títulos em tempo real via `/catalogo`.
  - Remoção automática de contas de teste expiradas e notificação proativa ao cliente.
- **Xtream Codes API (`player_api.php`):** Consulta de status online, conexões ativas (`active_cons / max_connections`), expiração e links M3U/XMLTV direto em `Meus Acessos`.
- **Banco de Dados Supabase (PostgreSQL):** Schema isolado `brazil_iptv` com RLS ativo e role dedicado `brazil_iptv_app`.
- **Venda para Cliente Final & Revenda:** Planos configuráveis, Teste Grátis 6h (1x por usuário), Área do Revendedor por créditos, PIX (PushinPay ou EMV estático + QR Code) e Painel Admin (`/admin`).

## Como executar
```powershell
cd brazil_iptv_bot
..\.venv\Scripts\python.exe -m bot.main
```

## Testes e Qualidade
```powershell
cd brazil_iptv_bot
..\.venv\Scripts\python.exe -m pytest -v
..\.venv\Scripts\python.exe -m ruff check --config ruff.toml bot tests
```
