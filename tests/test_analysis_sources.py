import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hamyar_bot.storage.sqlite import (
    get_command_snapshot,
    get_latest_message_id,
    init_db,
    load_messages,
    save_command_snapshot,
    save_message,
)


class AnalysisSourceTests(unittest.TestCase):
    def test_reply_to_bot_answer_is_not_captured_and_selection_excludes_bot_id(self):
        import hamyar_bot.application as bot
        reply = SimpleNamespace(text="OLD ANALYSIS", caption=None,
                                from_user=SimpleNamespace(is_bot=True))
        update = SimpleNamespace(message=SimpleNamespace(reply_to_message=reply))
        with patch.object(bot, "get_message_scope", return_value=(-42, "group", 7)), patch.object(
            bot, "TELEGRAM_TOKEN", "999:test-only"
        ), patch.object(bot, "save_message") as save, patch.object(
            bot, "load_messages", return_value=[]
        ) as load:
            self.assertEqual(bot.messages_for_update(update), ([], 7))
        save.assert_not_called()
        load.assert_called_once_with(
            -42, 7, "group", exclude_sender_id=999,
            exclude_unedited_voice=True, after_message_id=None,
            content_only=False,
            before_message_id=None,
        )

    def test_bot_answers_and_published_voice_copies_are_excluded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "messages.db")
            init_db(path)
            def save(id, sender, text, source, reply=None):
                return save_message(
                    chat_id=-42, group_name="group", topic_id=7, message_id=id,
                    reply_to_message_id=reply, sender_id=sender, sender="reporter",
                    date="1405/07/23", sent_at=None, message=text, source=source, db_file=path,
                )
            save(1, 100, "USER REPORT", "telethon-history")
            save(2, 100, "VOICE TRANSCRIPT", "bot-live-voice-local-raw")
            save(3, 999, "PREVIOUS ANALYSIS", "telethon-history")
            save(4, 999, "PREVIOUS SUMMARY", "bot-reply-capture")
            save(5, 999, "PUBLISHED VOICE COPY", "telethon-history", 2)
            save(6, 999, "EDITED VOICE COPY", "telethon-history", 2)
            self.assertFalse(save(2, 100, "VOICE TRANSCRIPT", "telethon-history"))
            for group in (None, "group"):
                rows = load_messages(-42, 7, group, db_file=path, exclude_sender_id=999)
                self.assertEqual([row[2] for row in rows], ["USER REPORT", "VOICE TRANSCRIPT"])
                rows = load_messages(-42, 7, group, db_file=path, exclude_sender_id=999,
                                     exclude_unedited_voice=True)
                self.assertEqual([row[2] for row in rows], ["USER REPORT"])
            from hamyar_bot.storage.sqlite import update_voice_transcript
            self.assertTrue(update_voice_transcript(chat_id=-42, topic_id=7, message_id=2,
                                                   sender_id=100, message="EDITED VOICE",
                                                   edited=True, db_file=path))
            rows = load_messages(-42, 7, db_file=path, exclude_sender_id=999, exclude_unedited_voice=True)
            self.assertEqual([r[2] for r in rows], ["USER REPORT", "EDITED VOICE"])
            self.assertEqual(get_latest_message_id(
                -42, 7, db_file=path, exclude_sender_id=999,
                exclude_unedited_voice=True,
            ), 2)

    def test_incremental_messages_and_command_snapshot_are_topic_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "messages.db")
            init_db(path)
            for message_id, text in ((10, "OLD"), (11, "NEW ONE"), (12, "NEW TWO")):
                save_message(
                    chat_id=-42, group_name="group", topic_id=7,
                    message_id=message_id, reply_to_message_id=None,
                    sender_id=100, sender="reporter", date="1405/08/06",
                    sent_at=None, message=text, source="test", db_file=path,
                )

            rows = load_messages(-42, 7, db_file=path, after_message_id=10)
            self.assertEqual([row[2] for row in rows], ["NEW ONE", "NEW TWO"])
            self.assertEqual(get_latest_message_id(-42, 7, db_file=path), 12)

            save_command_snapshot(
                -42, 7, "analyze", "openrouter|model|light|medium",
                12, "PREVIOUS RESULT", db_file=path,
            )
            snapshot = get_command_snapshot(
                -42, 7, "analyze", "openrouter|model|light|medium",
                db_file=path,
            )
            self.assertEqual(snapshot["last_message_id"], 12)
            self.assertEqual(snapshot["result_text"], "PREVIOUS RESULT")
            self.assertIsNone(get_command_snapshot(
                -42, 8, "analyze", "openrouter|model|light|medium",
                db_file=path,
            ))


if __name__ == "__main__":
    unittest.main()
