"""Exercise application startup and message storage without external services."""

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import hamyar_bot.application as bot


class BotStartupTests(unittest.TestCase):
    def test_startup_registers_handlers_and_polls_without_auxiliary_data(self):
        application = Mock(bot_data={})
        builder = Mock()
        builder.token.return_value = builder
        builder.post_init.return_value = builder
        builder.build.return_value = application
        with patch.object(bot.Application, "builder", return_value=builder), patch.object(
            bot, "TELEGRAM_TOKEN", "123:test-token",
        ), patch.object(bot, "ALLOWED_USER_IDS", {7}), patch(
            "hamyar_bot.voice.handlers.register_voice_handlers",
        ) as register_voice:
            bot.main()
        builder.token.assert_called_once_with("123:test-token")
        register_voice.assert_called_once_with(application)
        self.assertGreater(application.add_handler.call_count, 5)
        self.assertEqual(application.bot_data, {})
        application.run_polling.assert_called_once_with(bootstrap_retries=-1)


class MessageStorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_text_is_stored_without_sending_unsolicited_messages(self):
        message = SimpleNamespace(
            text="پیام آزمایشی", message_id=99, message_thread_id=7,
            reply_to_message=None, forward_origin=None,
            date=datetime(2026, 11, 28, tzinfo=timezone.utc),
            chat=SimpleNamespace(id=-42, title="گروه آزمایشی", type="supergroup"),
            from_user=SimpleNamespace(id=7, first_name="گزارش‌دهنده", is_bot=False),
        )
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "save_message", return_value=True) as save:
            await bot.handle_message(SimpleNamespace(message=message), SimpleNamespace(bot=telegram))
        self.assertEqual(save.call_args.kwargs["chat_id"], -42)
        self.assertEqual(save.call_args.kwargs["message_id"], 99)
        self.assertEqual(save.call_args.kwargs["topic_id"], 7)
        self.assertEqual(save.call_args.kwargs["message"], "پیام آزمایشی")
        self.assertEqual(save.call_args.kwargs["source"], "bot-live")
        telegram.send_message.assert_not_awaited()
