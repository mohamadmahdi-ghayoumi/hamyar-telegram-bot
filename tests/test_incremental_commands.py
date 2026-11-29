"""Exercise repeated commands with real SQLite source selection and checkpoints."""

import tempfile
import unittest
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import hamyar_bot.application as bot
import hamyar_bot.storage.sqlite as storage


class IncrementalCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(bot, "SUGGESTIONS_ENABLED", True))
        directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.db = str(Path(directory) / "messages.db")
        storage.init_db(self.db)
        for name in (
            "load_messages", "get_latest_message_id", "get_command_snapshot",
            "save_command_snapshot",
        ):
            self.stack.enter_context(patch.object(
                bot, name, partial(getattr(storage, name), db_file=self.db)
            ))
        self.route = ("OpenRouter", "openrouter", "test/model", "light", "medium")
        self.stack.enter_context(patch.object(bot, "suggest_ershad_routes", return_value=[self.route]))
        self.stack.enter_context(patch.object(bot, "TELEGRAM_TOKEN", "999:test"))
        self.message = SimpleNamespace(
            chat_id=-42, chat=SimpleNamespace(id=-42, title="group"),
            message_thread_id=7, message_id=1000, reply_to_message=None,
            reply_text=AsyncMock(), reply_document=AsyncMock(),
        )
        self.update = SimpleNamespace(message=self.message)
        self.context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
        self.worker = self.stack.enter_context(patch.object(
            bot, "run_private_analysis_with_usage", AsyncMock(return_value=("RESULT", ()))
        ))
        self.render = self.stack.enter_context(patch.object(
            bot, "render_mind_map_pdf_bytes", return_value=b"%PDF-test"
        ))
        self.diagram = self.stack.enter_context(patch.object(
            bot, "render_result_diagram", return_value=b"png"
        ))
        self.summary_documents = self.stack.enter_context(patch.object(
            bot, "render_summary_documents", return_value=([b"page1", b"page2"], b"%PDF-test")
        ))

    def save(self, message_id, text, topic_id=7):
        storage.save_message(
            chat_id=-42, group_name="group", topic_id=topic_id,
            message_id=message_id, reply_to_message_id=None, sender_id=1,
            sender="reporter", date="1405/08/06", sent_at=None,
            message=text, source="bot-live", db_file=self.db,
        )

    async def test_all_commands_reuse_real_snapshots_and_ignore_punctuation(self):
        self.save(10, "OLD REPORT")
        for command in ("summarize", "analyze", "suggest_ershad", "mind_map"):
            with self.subTest(command=command):
                self.worker.reset_mock()
                self.worker.return_value = ({"name": "test"}, ()) if command == "mind_map" else ("RESULT", ())
                handler = getattr(bot, "handle_" + command)
                await handler(self.update, self.context)
                self.assertEqual(self.worker.await_count, 1)
                self.save(11, ".")
                self.save(12, "... ؟ !")
                self.save(13, "UNRELATED TOPIC REPORT", topic_id=8)
                with patch.object(bot, "generate_text", side_effect=AssertionError("API forbidden")):
                    await handler(self.update, self.context)
                    await handler(self.update, self.context)
                self.assertEqual(self.worker.await_count, 1)
                snapshot = storage.get_command_snapshot(
                    -42, 7, command, bot.command_route_key(self.route), db_file=self.db
                )
                self.assertIsNotNone(snapshot)

    async def test_new_report_is_combined_with_previous_output_only(self):
        self.save(10, "OLD REPORT")
        await bot.handle_analyze(self.update, self.context)
        self.save(11, "NEW REPORT")
        await bot.handle_analyze(self.update, self.context)
        self.assertEqual(self.worker.await_count, 2)
        args = self.worker.await_args.args
        self.assertEqual([row[2] for row in args[1]], ["NEW REPORT"])
        self.assertEqual(args[-1], "RESULT")
        self.assertEqual(storage.get_command_snapshot(
            -42, 7, "analyze", bot.command_route_key(self.route), db_file=self.db
        )["last_message_id"], 11)
        await bot.handle_analyze(self.update, self.context)
        self.assertEqual(self.worker.await_count, 2)

    async def test_ask_still_reads_full_history(self):
        self.save(10, "OLD REPORT")
        await bot.handle_analyze(self.update, self.context)
        self.save(11, "NEW REPORT")
        self.context.args = ["question"]
        await bot.handle_question(self.update, self.context)
        self.assertEqual(
            [row[2] for row in self.worker.await_args.args[1]],
            ["OLD REPORT", "NEW REPORT"],
        )

    async def test_failed_update_does_not_replace_previous_checkpoint(self):
        self.save(10, "OLD REPORT")
        await bot.handle_analyze(self.update, self.context)
        self.save(11, "NEW REPORT")
        self.worker.side_effect = RuntimeError("provider failure")
        await bot.handle_analyze(self.update, self.context)
        snapshot = storage.get_command_snapshot(
            -42, 7, "analyze", bot.command_route_key(self.route), db_file=self.db
        )
        self.assertEqual(snapshot["last_message_id"], 10)
        self.assertEqual(snapshot["result_text"], "RESULT")

    async def test_messages_arriving_during_processing_remain_for_next_command(self):
        self.save(10, "OLD REPORT")
        await bot.handle_analyze(self.update, self.context)
        self.save(11, "CURRENT REPORT")

        async def during_processing(*args):
            self.save(12, "LATER REPORT")
            return "UPDATED", ()

        self.worker.side_effect = during_processing
        await bot.handle_analyze(self.update, self.context)
        self.assertEqual([row[2] for row in self.worker.await_args.args[1]], ["CURRENT REPORT"])
        snapshot = storage.get_command_snapshot(
            -42, 7, "analyze", bot.command_route_key(self.route), db_file=self.db
        )
        self.assertEqual(snapshot["last_message_id"], 11)
        self.worker.side_effect = None
        await bot.handle_analyze(self.update, self.context)
        self.assertEqual([row[2] for row in self.worker.await_args.args[1]], ["LATER REPORT"])
        self.assertEqual(self.worker.await_args.args[-1], "UPDATED")
