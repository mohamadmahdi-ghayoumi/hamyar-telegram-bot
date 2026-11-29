"""Checks for the read-only discovery and topic mapping used by history import."""

import sys
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hamyar_bot.history.importer import (
    audio_file_size, edit_historical_voice, get_topic_id, import_chat,
    is_audio_message, parse_args,
)
from hamyar_bot.storage.sqlite import (
    get_historical_voice_raw, init_db, save_historical_voice_edited,
    save_historical_voice_transcript,
)


class HistoryImporterTests(unittest.TestCase):
    def test_audio_file_detection_includes_regular_audio_documents(self):
        message = SimpleNamespace(
            voice=None, audio=None, document=SimpleNamespace(size=25_000_000),
            file=SimpleNamespace(mime_type="audio/mpeg", size=25_000_000),
        )
        self.assertTrue(is_audio_message(message))
        self.assertEqual(audio_file_size(message), 25_000_000)

    def test_ordinary_reply_remains_in_main_chat(self):
        message = SimpleNamespace(reply_to_top_id=None, reply_to_msg_id=42, reply_to=None)
        self.assertEqual(get_topic_id(message, is_forum=False), 0)

    def test_forum_reply_uses_topic_root(self):
        message = SimpleNamespace(
            reply_to_top_id=None,
            reply_to_msg_id=88,
            reply_to=SimpleNamespace(reply_to_top_id=12),
        )
        self.assertEqual(get_topic_id(message, is_forum=True), 12)

    def test_forum_direct_reply_uses_anchor(self):
        message = SimpleNamespace(reply_to_top_id=None, reply_to_msg_id=12, reply_to=None)
        self.assertEqual(get_topic_id(message, is_forum=True), 12)

    def test_list_chats_needs_no_chat_argument(self):
        with patch.object(sys, "argv", ["hamyar_bot.history.importer.py", "--list-chats"]):
            args = parse_args()
        self.assertTrue(args.list_chats)
        self.assertIsNone(args.chat)

    def test_import_requires_explicit_chat(self):
        with patch.object(sys, "argv", ["hamyar_bot.history.importer.py"]):
            with self.assertRaises(SystemExit) as raised:
                parse_args()
        self.assertEqual(raised.exception.code, 2)


class HistoricalVoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_ai_edit_uses_local_privacy_before_promoting_text(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            db_file = str(Path(temporary_dir) / "history.db")
            init_db(db_file)
            save_historical_voice_transcript(
                chat_id=-1009, group_name="Test", topic_id=12, message_id=78,
                reply_to_message_id=None, sender_id=100, sender="Sender",
                date="1405/07/14", sent_at="2026-10-06T00:00:00+00:00",
                caption="", transcript="محمد صحبت کرد", db_file=db_file,
            )
            privacy = SimpleNamespace(redacted_text="[شخص-001] صحبت کرد", entity_count=1, masked_count=1)
            with patch("hamyar_bot.voice.handlers.AI_PROVIDER", "auto"), patch(
                "hamyar_bot.privacy.guard.privacy_guard.sanitize", new_callable=AsyncMock, return_value=privacy
            ) as sanitize, patch(
                "hamyar_bot.voice.handlers.AIProcessor.process", new_callable=AsyncMock,
                return_value={"cleaned_text": "[شخص-001] صحبت کرد."}
            ) as process, patch(
                "hamyar_bot.privacy.guard.privacy_guard.restore_for_local_display",
                return_value="محمد صحبت کرد."
            ):
                self.assertTrue(await edit_historical_voice(-1009, 78, "محمد صحبت کرد", db_file))
            sanitize.assert_awaited_once_with("محمد صحبت کرد", -1009, db_file=db_file)
            self.assertIs(process.await_args.kwargs["privacy_result"], privacy)
            with closing(sqlite3.connect(db_file)) as connection:
                self.assertEqual(connection.execute(
                    "SELECT message, source FROM messages WHERE message_id=78"
                ).fetchone(), ("محمد صحبت کرد.", "telethon-history-voice-ai"))

    async def test_edited_voice_replaces_primary_text_but_preserves_raw_once(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            db_file = str(Path(temporary_dir) / "history.db")
            init_db(db_file)
            saved = save_historical_voice_transcript(
                chat_id=-1009, group_name="Test", topic_id=12, message_id=77,
                reply_to_message_id=None, sender_id=100, sender="Sender",
                date="1405/07/14", sent_at="2026-10-06T00:00:00+00:00",
                caption="", transcript="متن خام", db_file=db_file,
            )
            self.assertTrue(saved)
            self.assertTrue(save_historical_voice_edited(-1009, 77, "متن خام", "متن روان", db_file))
            self.assertFalse(save_historical_voice_edited(-1009, 77, "متن خام", "تکراری", db_file))
            self.assertEqual(get_historical_voice_raw(-1009, 77, db_file), "متن خام")
            with closing(sqlite3.connect(db_file)) as connection:
                self.assertEqual(connection.execute(
                    "SELECT message, source FROM messages WHERE chat_id=-1009 AND message_id=77"
                ).fetchone(), ("متن روان", "telethon-history-voice-ai"))

    async def test_repeated_group_sync_skips_existing_text_and_honors_command_boundary(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            db_file = str(Path(temporary_dir) / "history.db")
            init_db(db_file)
            message = SimpleNamespace(
                id=45, voice=None, raw_text="متن پیشین", file=None,
                date=datetime(2026, 10, 6, tzinfo=timezone.utc),
                reply_to_top_id=None, reply_to=None, reply_to_msg_id=None,
                get_sender=AsyncMock(return_value=SimpleNamespace(id=100, first_name="هادی", last_name=None)),
            )
            boundaries = []
            bot_message = SimpleNamespace(
                id=46, raw_text="OLD BOT ANSWER",
                get_sender=AsyncMock(return_value=SimpleNamespace(id=999, bot=True)),
            )

            class FakeClient:
                async def get_entity(self, lookup):
                    return SimpleNamespace(title="گروه آزمایشی", forum=False)

                async def iter_messages(self, entity, limit=None, reverse=False, max_id=None):
                    boundaries.append(max_id)
                    yield message
                    yield bot_message

            with patch("hamyar_bot.history.importer.utils.get_peer_id", return_value=-1009):
                first = await import_chat(FakeClient(), "-1009", None, db_file, before_message_id=50)
                second = await import_chat(FakeClient(), "-1009", None, db_file, before_message_id=50)
            self.assertEqual((first["text_imported"], second["text_imported"]), (1, 0))
            self.assertEqual(boundaries, [50, 50])
            self.assertEqual(message.get_sender.await_count, 2)
            self.assertEqual(bot_message.get_sender.await_count, 2)
            with closing(sqlite3.connect(db_file)) as connection:
                self.assertEqual(connection.execute("SELECT count(1) FROM messages").fetchone()[0], 1)

    async def test_voice_uses_original_message_and_topic_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            db_file = str(Path(temporary_dir) / "history.db")
            init_db(db_file)
            message = SimpleNamespace(
                id=77,
                voice=object(),
                raw_text="یادداشت صوتی",
                date=datetime(2026, 10, 6, tzinfo=timezone.utc),
                reply_to_top_id=None,
                reply_to=SimpleNamespace(reply_to_top_id=12),
                reply_to_msg_id=12,
                download_media=AsyncMock(return_value=b"audio"),
                get_sender=AsyncMock(return_value=SimpleNamespace(
                    id=100, first_name="فرستنده", last_name=None,
                )),
            )

            class FakeClient:
                async def get_entity(self, lookup):
                    return SimpleNamespace(title="گروه آزمایشی", forum=True)

                async def iter_messages(self, entity, limit=None, reverse=False):
                    yield message

            transcriber = SimpleNamespace(transcribe_detailed=AsyncMock(
                return_value=SimpleNamespace(render=lambda: "متن پیاده‌شده")
            ))
            with patch("hamyar_bot.history.importer.utils.get_peer_id", return_value=-1009), patch(
                "hamyar_bot.history.importer.edit_historical_voice", new_callable=AsyncMock, return_value=False
            ):
                await import_chat(FakeClient(), "-1009", None, db_file, transcriber)
                await import_chat(FakeClient(), "-1009", None, db_file, transcriber)

            with closing(sqlite3.connect(db_file)) as connection:
                rows = connection.execute(
                    "SELECT chat_id, topic_id, message_id, message, source FROM messages"
                ).fetchall()
            self.assertEqual(rows, [
                (-1009, 12, 77, "یادداشت صوتی\n\nمتن پیاده‌شده", "telethon-history-voice-google")
            ])
            transcriber.transcribe_detailed.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
