import tempfile
import unittest
from pathlib import Path

from hamyar_bot.history.viewer import read_messages
from hamyar_bot.storage.sqlite import init_db, save_message


class HistoryViewerTests(unittest.TestCase):
    def test_voice_and_message_filters(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            db_file = str(Path(temporary_dir) / "history.db")
            init_db(db_file)
            common = dict(
                chat_id=-1009, group_name="آزمایش", topic_id=12,
                reply_to_message_id=None, sender_id=1, sender="فرستنده",
                date="۱۴۰۵/۰۷/۱۴", sent_at="2026-10-06T00:00:00+00:00",
                db_file=db_file,
            )
            save_message(message_id=1, message="متن معمولی", source="telethon-history", **common)
            save_message(message_id=2, message="متن ویس", source="telethon-history-voice-google", **common)

            voices = read_messages(db_file, chat_id=-1009, topic_id=12)
            self.assertEqual([row[3] for row in voices], [2])
            all_rows = read_messages(db_file, chat_id=-1009, topic_id=12, voice_only=False)
            self.assertEqual([row[3] for row in all_rows], [1, 2])
            one = read_messages(db_file, chat_id=-1009, message_id=1, voice_only=False)
            self.assertEqual(one[0][-1], "متن معمولی")
            self.assertEqual(read_messages(db_file, chat_id=-1008), [])

    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            path = Path(temporary_dir) / "missing.db"
            with self.assertRaises(FileNotFoundError):
                read_messages(path)
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
