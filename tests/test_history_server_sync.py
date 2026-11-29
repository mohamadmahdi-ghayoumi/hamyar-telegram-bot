import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from hamyar_bot.history.sync import (
    get_local_voice_text, make_group_snapshot, merge_group_locally,
    sync_group_to_server,
)
from hamyar_bot.storage.sqlite import (
    init_db, save_historical_voice_edited, save_historical_voice_transcript,
    save_message,
)


class HistoryServerSyncTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.db = Path(self.temporary.name) / "messages.db"
        init_db(self.db)
        for chat_id, message_id in ((-1001, 7), (-1002, 8)):
            save_message(
                chat_id=chat_id, group_name="Test", topic_id=2,
                message_id=message_id, reply_to_message_id=None,
                sender_id=3, sender="Sender", date="1405/07/15",
                sent_at="2026-10-07T09:00:00+00:00", message="Sample",
                source="telethon-history", db_file=self.db,
            )

    def tearDown(self):
        self.temporary.cleanup()

    def test_snapshot_contains_only_selected_chat(self):
        snapshot = Path(self.temporary.name) / "snapshot.db"
        self.assertEqual(make_group_snapshot(self.db, snapshot, -1001), 1)
        with closing(sqlite3.connect(snapshot)) as connection:
            rows = connection.execute("SELECT chat_id, message_id FROM messages").fetchall()
        self.assertEqual(rows, [(-1001, 7)])

    def test_server_sync_uses_scp_and_ssh_without_shell(self):
        with patch("hamyar_bot.history.sync._run") as run, patch("hamyar_bot.history.sync.time.sleep"):
            run.side_effect = ["", '{"source_count":1,"inserted":1,"existing":0,"server_group_total":1,"backup":"backup"}', ""]
            result = sync_group_to_server(self.db, -1001, "r00t@example.com")
        self.assertEqual(result["inserted"], 1)
        self.assertEqual(run.call_args_list[0].args[0][0], "scp")
        self.assertEqual(run.call_args_list[1].args[0][0], "ssh")
        self.assertEqual(run.call_args_list[2].args[0][0], "ssh")

    def test_invalid_target_fails_before_transfer(self):
        with self.assertRaises(ValueError):
            sync_group_to_server(self.db, -1001, "bad target")

    def test_local_merge_is_idempotent_and_upgrades_only_selected_voice(self):
        target = Path(self.temporary.name) / "server.db"
        init_db(target)
        save_historical_voice_transcript(
            chat_id=-1001, group_name="Test", topic_id=2, message_id=9,
            reply_to_message_id=None, sender_id=3, sender="Sender",
            date="1405/07/15", sent_at="2026-10-07T09:00:00+00:00",
            caption="", transcript="Raw", db_file=target,
        )
        save_historical_voice_transcript(
            chat_id=-1001, group_name="Test", topic_id=2, message_id=9,
            reply_to_message_id=None, sender_id=3, sender="Sender",
            date="1405/07/15", sent_at="2026-10-07T09:00:00+00:00",
            caption="", transcript="Raw", db_file=self.db,
        )
        self.assertTrue(save_historical_voice_edited(-1001, 9, "Raw", "Edited", self.db))
        first = merge_group_locally(self.db, target, -1001)
        self.assertEqual((first["inserted"], first["upgraded"]), (1, 1))
        self.assertEqual(get_local_voice_text(-1001, 9, target), "Edited")
        second = merge_group_locally(self.db, target, -1001)
        self.assertEqual((second["inserted"], second["upgraded"]), (0, 0))
        self.assertIsNone(second["backup"])
        with closing(sqlite3.connect(target)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(1) FROM messages WHERE chat_id=-1002"
            ).fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
