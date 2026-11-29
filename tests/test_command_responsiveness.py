"""Background commands acknowledge promptly, respect capacity, and stop at deadlines."""

import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import hamyar_bot.application as bot
from hamyar_bot.core.commands import CURRENT_COMMAND, CommandTimedOut


def update_for(topic):
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-42, title="test"), message_thread_id=topic,
        reply_to_message=None, reply_text=AsyncMock(),
    )
    return SimpleNamespace(message=message)


class CommandResponsivenessTests(unittest.IsolatedAsyncioTestCase):
    def test_model_commands_do_not_block_telegram_update_processing(self):
        application = Mock()
        bot.register_ai_command_handlers(application)
        handlers = [call.args[0] for call in application.add_handler.call_args_list]
        self.assertEqual(len(handlers), 5)
        self.assertTrue(all(handler.block is False for handler in handlers))

    async def test_duplicate_topic_is_rejected_but_other_topic_is_acknowledged(self):
        release = asyncio.Event()
        started = asyncio.Event()
        calls = []

        async def handler(update, context):
            topic = update.message.message_thread_id
            calls.append(topic)
            await update.message.reply_text("started")
            if topic == 7:
                started.set()
                await release.wait()

        context = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        wrapped = bot.responsive_ai_command(handler)
        first = asyncio.create_task(wrapped(update_for(7), context))
        await asyncio.wait_for(started.wait(), 1)
        duplicate = update_for(7)
        other = update_for(8)
        try:
            await asyncio.wait_for(wrapped(duplicate, context), 1)
            await asyncio.wait_for(wrapped(other, context), 1)
            duplicate.message.reply_text.assert_awaited_once()
            other.message.reply_text.assert_awaited_once_with("started")
            self.assertEqual(calls, [7, 8])
        finally:
            release.set()
            await first
        self.assertFalse(context.application.bot_data["active_ai_commands"])

    async def test_progress_is_updated_while_model_is_running(self):
        progress = SimpleNamespace(edit_text=AsyncMock())

        async def worker(*args):
            run = CURRENT_COMMAND.get()
            run.set_expected_calls(2)
            run.call_completed()
            await asyncio.sleep(0.06)
            return "final", ()

        with patch.object(bot, "run_private_analysis_with_usage", side_effect=worker), patch.object(
            bot, "command_progress_interval", return_value=0.01
        ):
            result = await bot.run_command_with_progress(
                Mock(), progress=progress, action_name="خلاصه"
            )
        self.assertEqual(result, ("final", ()))
        self.assertTrue(any("1 از 2" in call.args[0] for call in progress.edit_text.await_args_list))

    async def test_global_capacity_is_bounded_and_waiter_gets_queue_progress(self):
        release = asyncio.Event()
        started = []
        filled = asyncio.Event()
        queue_seen = asyncio.Event()
        gate = asyncio.Semaphore(2)
        progress = SimpleNamespace(edit_text=AsyncMock())

        async def on_progress(text):
            if "در صف پردازش" in text:
                queue_seen.set()

        progress.edit_text.side_effect = on_progress

        async def worker(function, identifier):
            started.append(identifier)
            if len(started) == 2:
                filled.set()
            await release.wait()
            return "final", ()

        with patch.object(bot, "command_gate", return_value=gate), patch.object(
            bot, "run_private_analysis_with_usage", side_effect=worker
        ), patch.object(bot, "command_progress_interval", return_value=0.01):
            tasks = [asyncio.create_task(bot.run_command_with_progress(
                Mock(), index, progress=progress, action_name="خلاصه"
            )) for index in range(3)]
            try:
                await asyncio.wait_for(filled.wait(), 2)
                await asyncio.wait_for(queue_seen.wait(), 2)
                self.assertEqual(len(started), 2)
                self.assertTrue(any("در صف پردازش" in call.args[0] for call in progress.edit_text.await_args_list))
            finally:
                release.set()
                await asyncio.gather(*tasks)
        self.assertEqual(len(started), 3)
        self.assertEqual(gate._value, 2)

    async def test_timeout_prevents_further_pipeline_calls_without_releasing_busy_capacity(self):
        release = threading.Event()
        started = threading.Event()
        calls = []
        gate = asyncio.Semaphore(1)

        def worker():
            run = CURRENT_COMMAND.get()
            run.check()
            calls.append("first")
            started.set()
            # Expire the deadline only after the real worker thread has started.
            run.started_at -= 60
            release.wait(5)
            run.check()
            calls.append("second")
            return "unexpected"

        with patch.object(bot, "command_gate", return_value=gate), patch.object(
            bot, "command_timeout_seconds", return_value=30
        ), patch.object(bot, "command_progress_interval", return_value=0.01):
            try:
                with self.assertRaises(CommandTimedOut):
                    await bot.run_command_with_progress(
                        worker, progress=SimpleNamespace(edit_text=AsyncMock()), action_name="خلاصه"
                    )
                self.assertTrue(started.is_set())
                self.assertEqual(calls, ["first"])
                self.assertEqual(gate._value, 0)
            finally:
                release.set()
                await asyncio.gather(*list(bot._COMMAND_WORKERS), return_exceptions=True)
        self.assertEqual(calls, ["first"])
        self.assertEqual(gate._value, 1)
