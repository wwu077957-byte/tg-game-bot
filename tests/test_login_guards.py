from __future__ import annotations

import asyncio
import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet


_TEST_DIR = tempfile.TemporaryDirectory(prefix="tgvault-login-guard-tests-")
os.environ["BOT_TOKEN"] = "123456:unit-test-token"
os.environ["TELEGRAM_API_ID"] = "12345"
os.environ["TELEGRAM_API_HASH"] = "unit-test-hash"
os.environ["ALLOWED_TELEGRAM_USER_IDS"] = "101"
os.environ["DATABASE_PATH"] = str(Path(_TEST_DIR.name) / "guard-tests.sqlite3")
os.environ["SESSION_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")

from tg_manager import bot  # noqa: E402


class FakeMessage:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.replies: list[str] = []

    async def reply_text(self, text: str, **kwargs: object) -> None:
        self.replies.append(text)


class HandlerRecorder:
    def __init__(self) -> None:
        self.handlers: list[object] = []

    def add_handler(self, handler: object, group: int = 0) -> None:
        self.handlers.append(handler)


class LoginFlowGuardTests(unittest.IsolatedAsyncioTestCase):
    user_id = 101

    def setUp(self) -> None:
        bot.flows.pop(self.user_id, None)
        gate = patch.object(bot, "require_private", new=AsyncMock(return_value=True))
        gate.start()
        self.addCleanup(gate.stop)

    def tearDown(self) -> None:
        bot.flows.pop(self.user_id, None)

    def update(self, message: FakeMessage | None = None):
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=self.user_id),
            effective_chat=SimpleNamespace(type="private"),
            effective_message=message or FakeMessage(),
        )

    async def test_qr_command_starts_with_explicit_consent(self) -> None:
        message = FakeMessage()
        await bot.qr_start(self.update(message), SimpleNamespace(bot=object()))

        self.assertEqual(bot.flows[self.user_id].state, "consent")
        self.assertTrue(any("/consent" in text for text in message.replies))
        self.assertTrue(any("二维码" in text or "QR" in text for text in message.replies))

    async def test_consent_continues_only_the_pending_qr_flow(self) -> None:
        bot.flows[self.user_id] = bot.Flow(state="consent", login_method="qr")
        mock_qr_start = AsyncMock()
        qr_start = patch.object(bot, "qr_start", new=mock_qr_start)
        qr_start.start()
        self.addCleanup(qr_start.stop)

        await bot.consent_login(self.update(), SimpleNamespace(bot=object()))

        self.assertEqual(bot.flows[self.user_id].state, "qr_authorized")
        mock_qr_start.assert_awaited_once()

    async def test_consent_without_a_pending_flow_offers_both_login_methods(self) -> None:
        message = FakeMessage()
        await bot.consent_login(self.update(message), SimpleNamespace(bot=object()))

        self.assertTrue(any("/qr" in text for text in message.replies))
        self.assertTrue(any("/add" in text for text in message.replies))

    async def test_phone_add_requires_consent_before_country_selection(self) -> None:
        message = FakeMessage()
        await bot.add_start(self.update(message), SimpleNamespace(bot=object()))

        self.assertEqual(bot.flows[self.user_id].state, "consent")
        self.assertEqual(bot.flows[self.user_id].login_method, "phone")
        self.assertTrue(any("/consent" in text for text in message.replies))
        self.assertTrue(any("手机号验证码" in text or "phone-code" in text for text in message.replies))

    async def test_phone_consent_enters_country_selection(self) -> None:
        bot.flows[self.user_id] = bot.Flow(state="consent", login_method="phone")
        message = FakeMessage()

        await bot.consent_login(self.update(message), SimpleNamespace(bot=object()))

        flow = bot.flows[self.user_id]
        self.assertEqual(flow.state, "country")
        self.assertEqual(flow.country_matches, ["US", "CA", "CN", "GB"])
        self.assertIsNone(flow.selected_country)

    async def test_country_selection_distinguishes_us_and_canada(self) -> None:
        bot.flows[self.user_id] = bot.Flow(
            state="country",
            login_method="phone",
            country_matches=["US", "CA", "CN", "GB"],
        )
        query = SimpleNamespace(
            data="ctry:select:CA",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=FakeMessage(),
        )
        update = self.update()
        update.callback_query = query
        access = patch.object(bot, "require_callback_access", new=AsyncMock(return_value=True))
        access.start()
        self.addCleanup(access.stop)

        await bot.country_picker_callback(update, SimpleNamespace(bot=object()))

        self.assertEqual(bot.flows[self.user_id].selected_country, "CA")
        self.assertEqual(bot.flows[self.user_id].state, "phone")
        self.assertIn("加拿大", query.edit_message_text.await_args.args[0])

    async def test_registered_routes_expose_phone_and_qr_login(self) -> None:
        app = HandlerRecorder()
        bot.register_handlers(app)  # type: ignore[arg-type]

        commands: set[str] = set()
        callback_patterns: list[str] = []
        for handler in app.handlers:
            if isinstance(handler, bot.CommandHandler):
                commands.update(handler.commands)
            elif isinstance(handler, bot.CallbackQueryHandler):
                pattern = handler.pattern
                callback_patterns.append(getattr(pattern, "pattern", str(pattern)))

        self.assertIn("qr", commands)
        self.assertIn("add", commands)
        self.assertIn("resend", commands)
        self.assertIn("consent", commands)
        self.assertIn("code", commands)
        self.assertIn("status", commands)
        self.assertTrue(any("ctry:" in pattern for pattern in callback_patterns))
        self.assertIn("^qr:refresh$", callback_patterns)

    async def test_auth_cooldown_prevents_submitting_code_to_telegram(self) -> None:
        client = SimpleNamespace(sign_in=AsyncMock())
        flow = bot.Flow(state="code", login_method="phone", client=client, phone="+14155552671", phone_code_hash="hash")
        bot.flows[self.user_id] = flow
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), application=object())
        with patch.object(bot.store, "begin_auth_attempt", return_value=8):
            await bot.submit_login_code(self.update(FakeMessage("12345")), context, flow, "12345")

        client.sign_in.assert_not_awaited()
        context.bot.send_message.assert_awaited_once()

    async def test_mocked_phone_code_delivery_waits_and_only_resends_on_user_command(self) -> None:
        initial = SimpleNamespace(
            type=bot.types.auth.SentCodeTypeApp(length=5),
            phone_code_hash="first-hash",
            next_type=bot.types.auth.CodeTypeSms(),
            timeout=90,
        )
        resent = SimpleNamespace(
            type=bot.types.auth.SentCodeTypeSms(length=5),
            phone_code_hash="second-hash",
            next_type=None,
            timeout=None,
        )
        client = AsyncMock()
        client.send_code_request.return_value = initial
        client.return_value = resent
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), application=object())
        bot.flows[self.user_id] = bot.Flow(state="phone", login_method="phone", selected_country="US")
        reserve = patch.object(bot.store, "reserve_phone_code_request", side_effect=[(0, 1), (0, 2)])
        defer = patch.object(bot.store, "defer_phone_code_request")
        audit = patch.object(bot.store, "audit")
        reserve_mock = reserve.start()
        defer_mock = defer.start()
        audit.start()
        self.addCleanup(reserve.stop)
        self.addCleanup(defer.stop)
        self.addCleanup(audit.stop)

        with patch.object(bot, "TelegramClient", return_value=client):
            await bot.handle_text(self.update(FakeMessage("+1 415 555 2671")), context)

            flow = bot.flows[self.user_id]
            self.assertEqual(flow.state, "code")
            self.assertEqual(flow.phone_code_hash, "first-hash")
            self.assertGreater(flow.resend_ready_at, bot.time.monotonic())
            defer_mock.assert_called_once_with(self.user_id, "+14155552671", 90)
            delivery_message = context.bot.send_message.await_args.kwargs["text"]
            self.assertIn("Telegram 官方服务消息", delivery_message)
            self.assertIn("下一通道：短信", delivery_message)

            await bot.resend_code(self.update(FakeMessage("/resend")), context)
            client.assert_not_awaited()

            flow.resend_ready_at = 0
            await bot.resend_code(self.update(FakeMessage("/resend")), context)

        client.assert_awaited_once()
        request = client.await_args.args[0]
        self.assertIsInstance(request, bot.functions.auth.ResendCodeRequest)
        self.assertEqual(flow.phone_code_hash, "second-hash")
        self.assertEqual(flow.resend_attempts, 1)
        self.assertIsNone(flow.next_code_type)
        reserve_mock.assert_has_calls([unittest.mock.call(self.user_id, "+14155552671")] * 2)

    async def test_mocked_flood_wait_stops_phone_flow_without_retry_or_account_switch(self) -> None:
        client = AsyncMock()
        client.send_code_request.side_effect = bot.FloodWaitError(request=None, capture=120)
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), application=object())
        bot.flows[self.user_id] = bot.Flow(state="phone", login_method="phone", selected_country="US")
        reserve = patch.object(bot.store, "reserve_phone_code_request", return_value=(0, 1))
        defer = patch.object(bot.store, "defer_phone_code_request")
        audit = patch.object(bot.store, "audit")
        reserve.start()
        defer_mock = defer.start()
        audit.start()
        self.addCleanup(reserve.stop)
        self.addCleanup(defer.stop)
        self.addCleanup(audit.stop)

        with patch.object(bot, "TelegramClient", return_value=client):
            await bot.handle_text(self.update(FakeMessage("+1 415 555 2671")), context)

        self.assertNotIn(self.user_id, bot.flows)
        client.send_code_request.assert_awaited_once_with("+14155552671")
        defer_mock.assert_called_once_with(self.user_id, "+14155552671", 120)
        message = context.bot.send_message.await_args.kwargs["text"]
        self.assertIn("120", message)
        self.assertIn("不会自动重试或切换账号", message)

    async def test_qr_refresh_button_is_bilingual(self) -> None:
        chinese = [button.text for row in bot.qr_refresh_keyboard("zh").inline_keyboard for button in row]
        english = [button.text for row in bot.qr_refresh_keyboard("en").inline_keyboard for button in row]

        self.assertIn("🔁 刷新二维码", chinese)
        self.assertIn("🔁 Refresh QR code", english)
        self.assertIn("刷新二维码", bot.qr_login_caption("zh"))
        self.assertIn("Refresh QR code", bot.qr_login_caption("en"))

    async def test_qr_refresh_recreates_code_in_the_active_flow(self) -> None:
        old_wait = asyncio.create_task(asyncio.Event().wait())
        qr_login = SimpleNamespace(url="tg://login?token=renewed", recreate=AsyncMock())
        flow = bot.Flow(state="qr_wait", client=object(), qr_login=qr_login, task=old_wait)
        bot.flows[self.user_id] = flow
        query = SimpleNamespace(
            answer=AsyncMock(),
            edit_message_media=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
            message=FakeMessage(),
        )
        update = self.update()
        update.callback_query = query
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), application=object())

        with patch.object(bot, "qr_code_buffer", return_value=io.BytesIO(b"qr")), patch.object(
            bot, "wait_for_qr", new=AsyncMock()
        ):
            await bot.qr_refresh_callback(update, context)

        qr_login.recreate.assert_awaited_once()
        query.edit_message_media.assert_awaited_once()
        media = query.edit_message_media.await_args.kwargs["media"]
        self.assertIsInstance(media, bot.InputMediaPhoto)
        self.assertEqual(flow.state, "qr_wait")
        self.assertIsNot(flow.task, old_wait)
        self.assertEqual(query.answer.await_count, 1)
        if flow.task and not flow.task.done():
            flow.task.cancel()
            await asyncio.gather(flow.task, return_exceptions=True)

    async def test_qr_password_flow_expiry_clears_old_state(self) -> None:
        message = FakeMessage("a message")
        bot.flows[self.user_id] = bot.Flow(
            state="qr_password",
            started_at=time.monotonic() - bot.FLOW_TTL_SECONDS - 1,
        )

        await bot.handle_text(self.update(message), SimpleNamespace(bot=object()))

        self.assertNotIn(self.user_id, bot.flows)
        self.assertTrue(any("/qr" in text for text in message.replies))

    async def test_menus_expose_both_login_methods(self) -> None:
        for language, qr_label, phone_label in (
            ("zh", "QR 登录", "手机号验证码"),
            ("en", "QR login", "Phone code login"),
        ):
            with self.subTest(language=language):
                markup = bot.menu_for(language)
                labels = {bot.normalize_menu_text(button.text) for row in markup.keyboard for button in row}
                self.assertIn(qr_label, labels)
                self.assertIn(phone_label, labels)

    async def test_start_and_empty_account_prompt_offer_both_login_methods(self) -> None:
        start_message = FakeMessage()
        start_update = self.update(start_message)
        start_update.effective_user.first_name = "Friend"
        empty_message = FakeMessage()
        context = SimpleNamespace(bot=object())

        with patch.object(bot.store, "get_language", return_value="zh"), patch.object(
            bot.store, "list_accounts", return_value=[]
        ):
            await bot.start(start_update, context)
            await bot.accounts(self.update(empty_message), context)

        self.assertTrue(any("手机号验证码" in text and "/add" in text for text in start_message.replies))
        self.assertTrue(any("二维码" in text and "/qr" in text for text in start_message.replies))
        self.assertTrue(any("/add" in text and "/qr" in text for text in empty_message.replies))

    async def test_mocked_phone_code_and_2fa_success_preserves_existing_accounts_and_secrets(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tgvault-login-success-") as directory:
            isolated_store = bot.Store(
                str(Path(directory) / "accounts.sqlite3"), Fernet.generate_key().decode("ascii")
            )
            existing_id = isolated_store.add_account(
                self.user_id, "+12125550101", "existing", "existing-session"
            )
            phone = "+447700900321"
            login_code = "24680"
            password = "example-2fa-password"
            client = AsyncMock()
            client.sign_in.side_effect = [bot.SessionPasswordNeededError(None), None]
            client.get_me.return_value = SimpleNamespace(phone=phone, id=9001)
            client.session = object()
            flow = bot.Flow(
                state="code", login_method="phone", client=client,
                phone=phone, phone_code_hash="mocked-phone-code-hash",
            )
            bot.flows[self.user_id] = flow
            bot_api = SimpleNamespace(send_message=AsyncMock())
            application = SimpleNamespace(bot=bot_api)
            context = SimpleNamespace(bot=bot_api, application=application)
            code_message = SimpleNamespace(text=login_code, delete=AsyncMock())
            code_update = self.update(code_message)
            password_message = SimpleNamespace(text=password, delete=AsyncMock())
            password_update = self.update(password_message)

            with patch.object(bot, "store", isolated_store), patch.object(
                isolated_store, "alerts_enabled", return_value=False
            ), patch.object(bot, "start_monitor") as start_monitor, patch.object(
                bot.StringSession, "save", return_value="new-encrypted-session-input"
            ):
                await bot.handle_text(code_update, context)
                self.assertEqual(flow.state, "password")
                await bot.handle_text(password_update, context)

            accounts_after = isolated_store.list_accounts(self.user_id)
            self.assertEqual([row["id"] for row in accounts_after], [existing_id, existing_id + 1])
            self.assertEqual(isolated_store.get_session(self.user_id, existing_id), "existing-session")
            self.assertEqual(
                isolated_store.get_session(self.user_id, existing_id + 1),
                "new-encrypted-session-input",
            )
            self.assertEqual(client.sign_in.await_args_list[0].kwargs, {
                "phone": phone,
                "code": login_code,
                "phone_code_hash": "mocked-phone-code-hash",
            })
            self.assertEqual(client.sign_in.await_args_list[1].kwargs, {"password": password})
            self.assertEqual(code_message.delete.await_count, 1)
            self.assertEqual(password_message.delete.await_count, 1)
            self.assertFalse(any(login_code in str(row) or password in str(row) for row in isolated_store.list_audit(self.user_id)))
            self.assertNotIn(login_code, str(accounts_after))
            self.assertNotIn(password, str(accounts_after))
            sent_texts = [call.kwargs.get("text", "") for call in bot_api.send_message.await_args_list]
            self.assertTrue(all(login_code not in text and password not in text for text in sent_texts))
            start_monitor.assert_not_called()
            client.disconnect.assert_awaited_once()
            self.assertNotIn(self.user_id, bot.flows)


if __name__ == "__main__":
    unittest.main()
