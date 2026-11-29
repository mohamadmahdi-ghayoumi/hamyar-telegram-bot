import tempfile
import sqlite3
from contextlib import closing
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hamyar_bot.history.companion import (
    HELP,
    HistoryCompanion,
    allowed_chat_ids,
    format_voice_list,
    load_transcribe_only_names,
    parse_command,
    save_ai_approval,
    save_approval,
    saved_approvals,
    split_text,
)
from hamyar_bot.storage.sqlite import get_chat_setting, init_db, save_historical_voice_transcript


class HistoryCompanionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "history.db"
        init_db(self.db)
        self.client = SimpleNamespace(send_message=AsyncMock())
        self.companion = HistoryCompanion(
            self.client, self_id=123, db_file=self.db, allowed_chats={-100456}
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_parsing_and_chunking(self):
        self.assertEqual(parse_command("/h_voice -100456 42"), ("/h_voice", ["-100456", "42"]))
        self.assertEqual(parse_command("/h-allow -100456 رضایت-همه"), ("/h_allow", ["-100456", "رضایت-همه"]))
        self.assertEqual(parse_command("/h"), ("/h", []))
        self.assertEqual(parse_command("/menu"), ("/menu", []))
        self.assertEqual(parse_command("/hadi_sync"), ("/hadi_sync", []))
        for new, old in (("hadi", "h"), ("hadi_help", "h_help"), ("hadi_groups", "h_groups"),
                         ("hadi_allow", "h_allow"), ("hadi_voices", "h_voices"),
                         ("hadi_voice", "h_voice"), ("start", "h")):
            self.assertEqual(parse_command(f"/{new}"), (f"/{old}", []))
        self.assertIsNone(parse_command("ordinary message"))
        self.assertEqual(allowed_chat_ids("-100456, -100789"), {-100456, -100789})
        self.assertEqual(split_text("abcdef", 2), ["ab", "cd", "ef"])
        self.assertIn("هنوز", format_voice_list([]))
        self.assertIn("/hadi_groups", HELP)
        self.assertIn("نام یا شناسهٔ تاپیک لازم نیست", HELP)
        self.assertIn("فقط مجوز ورود", HELP)
        self.assertEqual(
            load_transcribe_only_names("گروه اول, گروه دوم", config_file="missing.txt"),
            frozenset({"گروه اول", "گروه دوم"}),
        )

    def test_approval_persists_in_local_database(self):
        self.assertEqual(saved_approvals(self.db), set())
        save_approval(self.db, -100456)
        self.assertEqual(saved_approvals(self.db), {-100456})

    def test_publishes_signed_in_account_identity_to_shared_bot_database(self):
        self.companion.server_db = str(Path(self.temp.name) / "bot.db")
        self.companion.publish_account_identity()
        self.assertEqual(get_chat_setting(0, "history_account_user_id", db_file=self.companion.server_db), "123")

    async def test_refreshes_real_topic_titles_with_chat_and_topic_scope(self):
        self.companion.server_db = str(Path(self.temp.name) / "bot.db")
        init_db(self.companion.server_db)
        with closing(sqlite3.connect(self.companion.server_db)) as connection:
            connection.execute("INSERT INTO messages(chat_id, topic_id, message) VALUES(-100456, 2, 'test')")
            connection.commit()
        client = AsyncMock(return_value=SimpleNamespace(topics=[SimpleNamespace(id=2, title="فرد موضوع پرونده")]))
        client.get_entity = AsyncMock(return_value=SimpleNamespace(forum=True))
        self.companion.client = client
        await self.companion.refresh_topic_titles(-100456)
        for database in (self.db, self.companion.server_db):
            self.assertEqual(get_chat_setting(-100456, "privacy_topic_name:2", db_file=database), "فرد موضوع پرونده")
            self.assertIsNone(get_chat_setting(-100789, "privacy_topic_name:2", db_file=database))

    async def test_only_own_saved_messages_are_accepted(self):
        await self.companion.handle(SimpleNamespace(chat_id=999, sender_id=123, out=True, raw_text="/h_help"))
        await self.companion.handle(SimpleNamespace(chat_id=123, sender_id=999, out=False, raw_text="/h_help"))
        self.client.send_message.assert_not_awaited()
        await self.companion.handle(SimpleNamespace(chat_id=123, sender_id=123, out=False, raw_text="/h"))
        self.client.send_message.assert_awaited_once()

    async def test_large_audio_is_automatically_imported_once_and_published(self):
        message = SimpleNamespace(
            id=77, voice=None, audio=None,
            document=SimpleNamespace(size=25 * 1024 * 1024),
            file=SimpleNamespace(mime_type="audio/mpeg", size=25 * 1024 * 1024),
            reply_to_top_id=None, reply_to_msg_id=None, reply_to=None,
        )
        event = SimpleNamespace(
            is_group=True, chat_id=-100456, message=message,
        )
        self.client.get_entity = AsyncMock(return_value=SimpleNamespace(forum=False))
        self.companion.bot_token = "test-token"
        self.companion.group_send = AsyncMock(
            return_value=SimpleNamespace(message_id=88)
        )
        self.companion.group_edit = AsyncMock()
        with patch(
            "hamyar_bot.history.companion.get_local_voice_text",
            side_effect=[None, None, "متن فایل"],
        ), patch(
            "hamyar_bot.history.companion.import_chat", new_callable=AsyncMock,
            return_value={"voice_imported": 1},
        ) as importer, patch("hamyar_bot.voice.handlers.Transcriber"):
            await self.companion.handle_auto_large_audio(event)

        importer.assert_awaited_once()
        self.assertEqual(importer.await_args.kwargs["only_message_id"], 77)
        self.assertFalse(importer.await_args.kwargs["ai_edit"])
        self.assertIn("تمام شد", self.companion.group_edit.await_args.args[2])
        published = [call.args[1] for call in self.companion.group_send.await_args_list]
        self.assertTrue(any("متن فایل" in text for text in published))

    async def test_small_audio_stays_on_normal_bot_path(self):
        message = SimpleNamespace(
            id=78, voice=SimpleNamespace(size=1_000_000), audio=None,
            document=None, file=SimpleNamespace(mime_type="audio/ogg", size=1_000_000),
        )
        with patch.object(self.companion, "process_large_audio", new_callable=AsyncMock) as process:
            await self.companion.handle_auto_large_audio(SimpleNamespace(
                is_group=True, chat_id=-100456, message=message,
            ))
        process.assert_not_awaited()

    async def test_transcribe_only_short_audio_publishes_without_database_write(self):
        self.client.send_message = AsyncMock(return_value=SimpleNamespace(id=90))
        self.client.edit_message = AsyncMock()
        message = SimpleNamespace(
            id=79, file=SimpleNamespace(mime_type="audio/mpeg", size=1234),
            voice=None, audio=None, document=SimpleNamespace(size=1234),
            download_media=AsyncMock(return_value=b"audio"),
        )
        transcriber = SimpleNamespace(transcribe_detailed=AsyncMock(
            return_value=SimpleNamespace(render=lambda: "متن کوتاه")
        ))
        with patch(
            "hamyar_bot.voice.handlers.Transcriber", return_value=transcriber
        ):
            await self.companion.process_transcribe_only_audio(message, -100456)
        self.client.edit_message.assert_awaited_once()
        self.assertIn("متن کوتاه", self.client.edit_message.await_args.args[2])
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(
                connection.execute("SELECT count(1) FROM messages").fetchone()[0], 0
            )

    async def test_transcribe_only_long_audio_sends_temporary_word(self):
        self.client.send_message = AsyncMock(return_value=SimpleNamespace(id=91))
        self.client.edit_message = AsyncMock()
        self.client.send_file = AsyncMock()
        self.companion.transcribe_only_word_chars = 10
        message = SimpleNamespace(
            id=80, file=SimpleNamespace(mime_type="audio/mpeg", size=1234),
            voice=None, audio=None, document=SimpleNamespace(size=1234),
            download_media=AsyncMock(return_value=b"audio"),
        )
        transcriber = SimpleNamespace(transcribe_detailed=AsyncMock(
            return_value=SimpleNamespace(render=lambda: "این متن برای پیام تلگرام طولانی است")
        ))
        with patch(
            "hamyar_bot.voice.handlers.Transcriber", return_value=transcriber
        ):
            await self.companion.process_transcribe_only_audio(message, -100456)
        self.client.send_file.assert_awaited_once()
        self.assertTrue(self.client.send_file.await_args.args[1].endswith(".docx"))
        self.assertFalse(Path(self.client.send_file.await_args.args[1]).exists())

    async def test_voice_returns_saved_transcript(self):
        save_historical_voice_transcript(
            chat_id=-100456,
            group_name="Test",
            topic_id=2,
            message_id=42,
            reply_to_message_id=None,
            sender_id=7,
            sender="Someone",
            date="1405/07/15",
            sent_at="2026-10-07T10:00:00+00:00",
            caption="",
            transcript="متن آزمایشی",
            db_file=self.db,
        )
        await self.companion.voice(["-100456", "42"])
        self.assertIn("متن آزمایشی", self.client.send_message.await_args.args[1])

    async def test_unapproved_group_never_imports(self):
        with patch("hamyar_bot.history.companion.import_chat", new_callable=AsyncMock) as importer:
            await self.companion.handle(
                SimpleNamespace(chat_id=123, sender_id=123, out=True, raw_text="/h_sync -100999")
            )
            importer.assert_not_awaited()
        self.assertIn("تأیید نشده", self.client.send_message.await_args.args[1])

    async def test_group_sync_uses_current_chat_and_imports_before_command(self):
        save_ai_approval(self.db, -100456)
        self.companion.bot_token = "test-token"
        self.companion.server_target = "r00t@example.com"
        self.client.get_entity = AsyncMock(return_value=SimpleNamespace(megagroup=True))
        self.companion.group_send = AsyncMock(return_value=SimpleNamespace(message_id=60))
        self.companion.group_edit = AsyncMock()
        event = SimpleNamespace(
            chat_id=-100456, sender_id=123, is_group=True, fwd_from=None,
            raw_text="/h_sync", id=50, message=SimpleNamespace(),
        )
        import_result = {
            "checked": 12, "text_imported": 2, "voice_imported": 1,
            "voice_failed": 0,
        }
        with patch("hamyar_bot.history.companion.utils.get_peer_id", return_value=-100456), \
                patch("hamyar_bot.history.companion.import_chat", new_callable=AsyncMock, return_value=import_result) as importer, \
                patch("hamyar_bot.history.companion.sync_group_to_server", return_value={"inserted": 3, "server_group_total": 15}), \
                patch("hamyar_bot.voice.handlers.Transcriber"):
            await self.companion.handle(event)
        self.assertEqual(importer.await_args.args[1], "-100456")
        self.assertEqual(importer.await_args.kwargs["before_message_id"], 50)
        self.assertIn("رکورد تازه در دیتابیس بات: 3", self.companion.group_edit.await_args.args[2])

    async def test_group_voice_replies_to_original_voice(self):
        self.companion.bot_token = "test-token"
        self.companion.group_send = AsyncMock()
        self.client.get_entity = AsyncMock(return_value=SimpleNamespace(forum=False))
        save_historical_voice_transcript(
            chat_id=-100456, group_name="Test", topic_id=2, message_id=42,
            reply_to_message_id=None, sender_id=7, sender="Someone",
            date="1405/07/15", sent_at="2026-10-07T10:00:00+00:00",
            caption="", transcript="متن آزمایشی", db_file=self.db,
        )
        event = SimpleNamespace(
            chat_id=-100456, sender_id=123, is_group=True, fwd_from=None,
            raw_text="/h_voice", id=50, message=SimpleNamespace(),
            get_reply_message=AsyncMock(return_value=SimpleNamespace(id=42, voice=object())),
        )
        await self.companion.handle(event)
        self.assertEqual(self.companion.group_send.await_args.args[2], 42)
        self.assertIn("متن آزمایشی", self.companion.group_send.await_args.args[1])

    async def test_hadi_sync_imports_new_group_without_arguments_only_for_owner(self):
        self.companion.allowed_chats = frozenset()
        self.companion.bot_token = "test-token"
        self.companion.server_db = str(Path(self.temp.name) / "server.db")
        self.client.get_entity = AsyncMock(return_value=SimpleNamespace(megagroup=True, forum=True))
        self.companion.group_send = AsyncMock(return_value=SimpleNamespace(message_id=60))
        self.companion.group_edit = AsyncMock()
        event = SimpleNamespace(
            chat_id=-100456, sender_id=999, is_group=True, fwd_from=None,
            raw_text="/hadi_sync", id=50,
            message=SimpleNamespace(reply_to=SimpleNamespace(reply_to_top_id=2)),
        )
        result = {"checked": 12, "text_imported": 2, "voice_imported": 1, "voice_failed": 0}
        with patch("hamyar_bot.history.companion.utils.get_peer_id", return_value=-100456), \
                patch("hamyar_bot.history.companion.import_chat", new_callable=AsyncMock, return_value=result) as importer, \
                patch("hamyar_bot.history.companion.merge_group_locally", return_value={"inserted": 3, "server_group_total": 15}), \
                patch("hamyar_bot.voice.handlers.Transcriber"):
            await self.companion.handle(event)
            importer.assert_not_awaited()
            event.sender_id = 123
            event.raw_text = "/hadi_sync متن"
            await self.companion.handle(event)
            importer.assert_not_awaited()
            event.raw_text = "/hadi_sync"
            await self.companion.handle(event)
            importer.assert_awaited_once()
            self.assertTrue(importer.await_args.kwargs["ai_edit"])
            self.assertEqual(importer.await_args.kwargs["before_message_id"], 50)
            self.assertIsNotNone(importer.await_args.args[4])
        self.assertEqual(saved_approvals(self.db), {-100456})

    async def test_start_only_replies_in_saved_messages_and_hadi_help_keeps_topic(self):
        await self.companion.handle(SimpleNamespace(
            chat_id=123, sender_id=123, raw_text="/start", fwd_from=None,
        ))
        self.assertEqual(self.client.send_message.await_args.args[1], HELP)
        self.client.get_entity = AsyncMock(return_value=SimpleNamespace(forum=True))
        self.companion.group_send = AsyncMock()
        event = SimpleNamespace(
            chat_id=-100456, sender_id=123, is_group=True, raw_text="/start",
            id=50, fwd_from=None,
            message=SimpleNamespace(reply_to=SimpleNamespace(reply_to_top_id=2)),
        )
        for command in ("/start", "/start@haamyaar_bot"):
            event.raw_text = command
            await self.companion.handle(event)
        self.companion.group_send.assert_not_awaited()
        self.client.get_entity.assert_not_awaited()
        event.raw_text = "/hadi"
        await self.companion.handle(event)
        self.assertEqual(self.companion.group_send.await_args.args, (-100456, HELP, 50, 2))


if __name__ == "__main__":
    unittest.main()
