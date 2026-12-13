import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("BOT_TOKEN", "123456:TEST_BOT_TOKEN_FOR_UNIT_TESTS")
if "qrcode" not in sys.modules:
    try:
        import qrcode  # noqa: F401
    except ImportError:
        sys.modules["qrcode"] = ModuleType("qrcode")

import bot_service as bs


def test_main_menu_has_saldo_instead_of_language_button(monkeypatch):
    monkeypatch.setattr(bs, "get_user_language", lambda uid: "pt-BR")
    kb = bs.main_menu_kb(123456)
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    callbacks = [btn.callback_data for btn in buttons]
    texts = [btn.text for btn in buttons]

    assert "toggle_lang" not in callbacks
    assert "💰 Saldo" in texts
    assert any(btn.text == "💰 Saldo" and btn.callback_data == "balance" for btn in buttons)


def test_balance_kb_minimum_10_reais(monkeypatch):
    monkeypatch.setattr(bs, "get_setting", lambda k, d="": "10.0" if k == "min_topup_amount" else d)
    kb = bs.balance_kb()
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    callbacks = [btn.callback_data for btn in buttons]

    assert "topup:5" not in callbacks
    assert "topup:10" in callbacks
    assert "topup_custom" in callbacks


def test_payment_options_kb_only_wallet_balance_no_direct_pix(monkeypatch):
    monkeypatch.setattr(bs, "get_setting", lambda k, d="": "1" if "active" in k else "tok_test")
    kb = bs.payment_options_kb("whatsapp", "brazil", 15.0, 5.0)
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    callbacks = [btn.callback_data for btn in buttons]

    assert "po:b:w:brazil" in callbacks
    assert "balance" in callbacks
    assert not any(cb and cb.startswith(("po:p:", "po:o:", "po:m:", "po:n:")) for cb in callbacks)


@pytest.mark.asyncio
async def test_handle_order_payment_blocks_direct_pix_on_product(monkeypatch):
    monkeypatch.setattr(bs, "get_user_or_create", lambda uid, uname: ((uid, 0.0, 0, 0, ""), False))
    monkeypatch.setattr(bs, "get_setting", lambda k, d="": "10.0" if k == "min_topup_amount" else d)
    replace_mock = AsyncMock()
    monkeypatch.setattr(bs, "_safe_replace_or_answer", replace_mock)

    query = SimpleNamespace(
        from_user=SimpleNamespace(id=999, username="tester"),
        message=SimpleNamespace(chat=SimpleNamespace(id=999)),
        answer=AsyncMock(),
    )

    await bs._handle_order_payment(query, "pushinpay", "whatsapp", "brazil")

    replace_mock.assert_awaited_once()
    sent_text = replace_mock.call_args.args[1]
    assert "Pagamento Direto no Produto Desativado" in sent_text
    assert "R$ 10.00" in sent_text
    query.answer.assert_awaited_once()
