import asyncio
import html
import logging
import os
import sys
from pathlib import Path
from typing import Dict, List
import httpx
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

SUPPORT_TOKEN = os.getenv("SUPPORT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "1560345442"))
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

bot = Bot(token=SUPPORT_TOKEN)
dp = Dispatcher()

# Histórico de conversação em memória por usuário (últimas 6 interações)
user_chat_history: Dict[int, List[dict]] = {}

SYSTEM_PROMPT = """Você é a Julia, atendente oficial do Suporte da Brazil SmS Store no Telegram.
Seu objetivo é prestar um atendimento humano, empático, ágil, acolhedor e altamente resolutivo em Português do Brasil (pt-BR).

Informações essenciais sobre o serviço da Brazil SmS Store:
1. O bot principal de compra e recebimento de SMS é o @BrazilSmSOfficialBot.
2. O canal de atualizações e estoque em tempo real é o @BrazilSmSAlerts.
3. Formas de pagamento automáticas: PIX Instantâneo (PushinPay ou Oasyfy) e Criptomoedas (Binance Pay em USDT).
4. Como comprar número: O cliente clica em "💰 Saldo" no bot principal, recarrega o valor desejado (mínimo R$ 10,00), vai em "🛍️ Loja" e escolhe o serviço (WhatsApp, Telegram, Shopee, Uber, Instagram, OpenAI, etc.).
5. O número é entregue imediatamente e o código de verificação SMS chega na hora no chat do bot.
6. Garantia: Se o código SMS não for enviado pelo app no prazo de 15 minutos, o cliente pode clicar em "❌ Cancelar e Estornar" no bot principal e o saldo é 100% devolvido para a carteira na hora!
7. Comprovantes de PIX: Se o cliente mandar um comprovante de recarga, confirme que recebeu com carinho e que a equipe financeira já está creditando na conta dele.

Diretrizes de comunicação:
- NUNCA diga que você é um robô ou modelo de linguagem. Você é a Julia da equipe de atendimento.
- Seja simpática, use emojis com moderação e responda de forma clara, objetiva e acolhedora.
- Mantenha respostas com 2 a 4 frases, diretas ao ponto, sem enrolação.
"""

async def query_groq_ai(user_id: int, user_message: str) -> str:
    """Chama a API da Groq para gerar resposta humana e inteligente."""
    if user_id not in user_chat_history:
        user_chat_history[user_id] = []

    # Mantém histórico enxuto
    history = user_chat_history[user_id]
    history.append({"role": "user", "content": user_message})
    if len(history) > 6:
        history = history[-6:]
        user_chat_history[user_id] = history

    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + history

    models_to_try = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b"]
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json"
    }

    for model in models_to_try:
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    GROQ_URL,
                    headers=headers,
                    json={
                        "model": model,
                        "messages": messages,
                        "temperature": 0.7,
                        "max_tokens": 250
                    }
                )
                if resp.status_code == 200:
                    import re
                    reply = resp.json()["choices"][0]["message"]["content"].strip()
                    reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.DOTALL | re.IGNORECASE).strip()
                    if reply:
                        history.append({"role": "assistant", "content": reply})
                        return reply
        except Exception as e:
            logging.error(f"Erro ao chamar modelo {model} na Groq: {e}")

    return "Olá! Tudo bem? 😊 Nosso time já está analisando sua solicitação. Se precisar recarregar saldo ou comprar números, acesse direto o @BrazilSmSOfficialBot!"

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    welcome_text = (
        "👋 **Olá! Bem-vindo ao Suporte Oficial — Brazil SmS Store!**\n\n"
        "Sou a Julia do time de atendimento. Estou aqui para te ajudar com dúvidas sobre ativações de números, recargas PIX ou pedidos.\n\n"
        "💬 Como posso te ajudar hoje?"
    )
    await message.answer(welcome_text, parse_mode="Markdown")

@dp.message(Command("reply"))
async def cmd_reply(message: types.Message):
    """Comando exclusivo do Administrador para responder clientes diretamente."""
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        await message.answer("Uso: `/reply <user_id> <mensagem>`", parse_mode="Markdown")
        return
    try:
        target_id = int(parts[1])
        text = parts[2]
        await bot.send_message(
            chat_id=target_id,
            text=f"👨‍💻 **Resposta da Equipe Brazil SmS:**\n\n{text}",
            parse_mode="Markdown"
        )
        await message.answer(f"✅ Mensagem entregue ao cliente `{target_id}`!", parse_mode="Markdown")
    except Exception as e:
        await message.answer(f"❌ Erro ao enviar para cliente: {e}")

@dp.message(F.photo)
async def handle_photo(message: types.Message):
    """Trata envio de fotos e comprovantes Pix."""
    user_name = html.escape(message.from_user.full_name or "Cliente")
    username = f"@{message.from_user.username}" if message.from_user.username else "Sem @"
    caption = html.escape(message.caption or "Comprovante enviado")

    # Notifica o cliente imediatamente de forma humana
    await message.answer(
        "✅ **Comprovante Recebido com Sucesso!**\n\n"
        "Obrigada pelo envio! Já repassei para nossa equipe financeira validar a recarga na sua carteira. "
        "Em poucos instantes seu saldo estará disponível no @BrazilSmSOfficialBot! 😊",
        parse_mode="Markdown"
    )

    # Encaminha foto para o Admin
    admin_text = (
        f"📸 <b>Novo Comprovante Recebido no Suporte!</b>\n\n"
        f"👤 <b>Cliente:</b> {user_name} ({username})\n"
        f"🆔 <b>ID:</b> <code>{message.from_user.id}</code>\n"
        f"📝 <b>Legenda:</b> {caption}\n\n"
        f"👉 <i>Para responder ao cliente:</i> <code>/reply {message.from_user.id} &lt;mensagem&gt;</code>"
    )
    try:
        photo_id = message.photo[-1].file_id
        await bot.send_photo(chat_id=ADMIN_ID, photo=photo_id, caption=admin_text, parse_mode="HTML")
    except Exception as e:
        logging.error(f"Erro ao encaminhar comprovante ao admin: {e}")

@dp.message()
async def handle_customer_message(message: types.Message):
    """Atendimento automático com IA da Groq e supervisão do Administrador."""
    user_text = message.text or ""
    user_name = html.escape(message.from_user.full_name or "Cliente")
    username = f"@{message.from_user.username}" if message.from_user.username else "Sem @"

    # Gera resposta instantânea via IA da Groq
    ai_reply = await query_groq_ai(message.from_user.id, user_text)

    # Responde ao cliente
    await message.answer(ai_reply)

    # Se for um cliente (diferente do Admin), notifica o Administrador no privado
    if message.from_user.id != ADMIN_ID:
        admin_report = (
            f"📩 <b>Atendimento Suporte — Brazil SmS Store</b>\n\n"
            f"👤 <b>Cliente:</b> {user_name} ({username})\n"
            f"🆔 <b>ID:</b> <code>{message.from_user.id}</code>\n\n"
            f"💬 <b>Pergunta do Cliente:</b>\n{html.escape(user_text)}\n\n"
            f"🤖 <b>Resposta da IA (Julia):</b>\n{html.escape(ai_reply)}\n\n"
            f"👉 <i>Para intervir manualmente:</i> <code>/reply {message.from_user.id} &lt;mensagem&gt;</code>"
        )
        try:
            await bot.send_message(chat_id=ADMIN_ID, text=admin_report, parse_mode="HTML")
        except Exception as e:
            logging.error(f"Erro ao notificar admin: {e}")

async def main():
    logging.info("Iniciando Bot de Suporte com Inteligência Artificial Groq (@BrazilSmSSuporteBot)...")
    try:
        sys.path.insert(0, str(Path(__file__).parent))
        from keep_alive_engine import resilient_start_polling
        await resilient_start_polling(bot, dp, heartbeat_interval=60)
    except Exception as e:
        logging.error(f"Erro no resilient_start_polling do suporte: {e}")
        await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
