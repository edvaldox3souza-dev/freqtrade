from bot.models import IPTVAccount, Plan, ResellerPackage
from bot.services.order_service import format_account_card
from bot.services.pix_service import build_pix_qr_png, build_static_pix_payload, crc16_ccitt
from bot.ui import (
    admin_home_keyboard,
    admin_pix_keyboard,
    admin_stock_type_keyboard,
    back_home_keyboard,
    catalog_keyboard,
    main_menu_keyboard,
    payment_keyboard,
    plan_detail_keyboard,
    plans_keyboard,
    reseller_menu_keyboard,
    reseller_pack_detail_keyboard,
    reseller_packs_keyboard,
    subscriptions_keyboard,
    web_auth_keyboard,
)


def _assert_keyboard_mobile_rules(markup):
    for row in markup.inline_keyboard:
        max_len = 15 if len(row) >= 2 else 25
        for btn in row:
            assert len(btn.text) <= max_len, f"Botão excede {max_len} chars: {btn.text!r}"
            if btn.callback_data:
                assert len(btn.callback_data.encode("utf-8")) <= 64


def test_all_keyboards_respect_mobile_and_callback_limits():
    dummy_plans = [
        Plan(
            id=1,
            name="Mensal 1 Tela VIP Super Longo",
            price_cents=2990,
            duration_days=30,
            screens=1,
        ),
        Plan(id=2, name="Anual", price_cents=26990, duration_days=365, screens=1),
    ]
    dummy_packs = [
        ResellerPackage(
            id=1,
            name="100 Créditos Turbo",
            credits=100,
            bonus_credits=15,
            price_cents=80000,
        ),
    ]

    keyboards = [
        main_menu_keyboard(1560345442),
        catalog_keyboard(),
        subscriptions_keyboard([1, 2, 3]),
        plans_keyboard(dummy_plans, page=2, total_pages=3),
        plan_detail_keyboard(1),
        reseller_menu_keyboard(5),
        reseller_packs_keyboard(dummy_packs, page=1, total_pages=2),
        reseller_pack_detail_keyboard(1),
        payment_keyboard(42, allow_check=True),
        back_home_keyboard(),
        admin_home_keyboard(),
        admin_stock_type_keyboard(),
        admin_pix_keyboard(),
        web_auth_keyboard("https://brazil-iptv-bot.onrender.com"),
    ]
    for kb in keyboards:
        _assert_keyboard_mobile_rules(kb)

    main_texts = [btn.text for row in main_menu_keyboard(1).inline_keyboard for btn in row]
    assert "WebPainel" in main_texts
    assert "🌐 Acessar Website" not in main_texts
    assert "🔐 Login do Site" not in main_texts
    web_texts = [
        btn.text
        for row in web_auth_keyboard("https://brazil-iptv-bot.onrender.com").inline_keyboard
        for btn in row
    ]
    assert "🌐 Abrir Website" in web_texts


def test_pix_static_emv_crc16_and_qr_png():
    payload = build_static_pix_payload(
        pix_key="contato@braziliptv.com.br",
        amount_cents=2990,
        receiver_name="Brazil IPTV",
        city="SAO PAULO",
        txid="IPTV123",
    )
    assert payload.startswith("000201")
    assert "540529.90" in payload
    assert crc16_ccitt(payload[:-4]) == payload[-4:]

    png = build_pix_qr_png(payload)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 200


def test_html_sanitization_in_account_card():
    acc = IPTVAccount(
        host="http://iptv.local:8080",
        username="user<script>",
        password="p&ss>123",
        client_label="João <VIP>",
    )
    card = format_account_card(acc, title="Teste <HTML>")
    assert "<script>" not in card
    assert "&lt;script&gt;" in card
    assert "&amp;" in card
