"""Missing audio ranges, selective retry and editing guards; no network calls."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import speech_recognition as sr

from hamyar_bot.voice import handlers as voice
from hamyar_bot.storage.sqlite import init_db, save_message, update_voice_transcript


BPS = voice.Transcriber.SAMPLE_RATE * voice.Transcriber.SAMPLE_WIDTH


class TranscriptionTests(unittest.TestCase):
    def setUp(self):
        self.transcriber = voice.Transcriber()

    def tearDown(self):
        self.transcriber._executor.shutdown(wait=True)
        self.transcriber._request_executor.shutdown(wait=True)

    def test_failed_half_keeps_absolute_time_and_other_half_text(self):
        def recognize(recognizer, audio, **kwargs):
            if len(audio.frame_data) == 30 * BPS or audio.frame_data[:1] == b"b":
                raise sr.UnknownValueError()
            return "نیمه سالم"

        with patch.object(sr.Recognizer, "recognize_google", recognize):
            segments = self.transcriber._recognize_chunk(
                b"a" * (15 * BPS) + b"b" * (15 * BPS), 3, 4, 80 * BPS
            )
        self.assertEqual(segments[0], voice.AudioSegment(80 * BPS, 95 * BPS, "نیمه سالم"))
        self.assertEqual(segments[1], voice.AudioSegment(95 * BPS, 110 * BPS, error="unknown"))
        text = voice.TranscriptionResult(tuple(segments)).render()
        self.assertIn("نیمه سالم", text)
        self.assertIn("[بخش 1:35 تا 1:50: قابل‌تشخیص نبود]", text)

    def test_overlap_and_absorbed_tail_have_exact_pcm_ranges(self):
        with patch.object(voice, "GOOGLE_SPEECH_CHUNK_SECONDS", 30), patch.object(
            voice, "GOOGLE_SPEECH_OVERLAP_SECONDS", 2
        ):
            ranges = self.transcriber._split_pcm_ranges(b"a" * (100 * BPS))
        self.assertEqual(ranges, [(0, 30 * BPS), (28 * BPS, 58 * BPS), (56 * BPS, 100 * BPS)])
        result = voice.TranscriptionResult((
            voice.AudioSegment(*ranges[0], text="شروع ادامه"),
            voice.AudioSegment(*ranges[1], text="ادامه پایان"),
            voice.AudioSegment(*ranges[2], error="request"),
        ))
        self.assertEqual(result.render(), "شروع ادامه پایان\n\n[بخش 0:56 تا 1:40: دریافت متن ناموفق بود]")

    def test_retry_sends_only_failed_bytes_and_preserves_successful_segments(self):
        pcm = b"a" * (10 * BPS) + b"b" * (10 * BPS) + b"c" * (10 * BPS)
        original = voice.TranscriptionResult((
            voice.AudioSegment(0, 10 * BPS, "اول"),
            voice.AudioSegment(10 * BPS, 20 * BPS, error="unknown"),
            voice.AudioSegment(20 * BPS, 30 * BPS, "آخر"),
        ))
        received = []

        def recognize(recognizer, audio, **kwargs):
            received.append(audio.frame_data)
            return "وسط"

        with patch.object(self.transcriber, "_decode_to_pcm", return_value=pcm), patch.object(
            sr.Recognizer, "recognize_google", recognize
        ):
            updated = self.transcriber._sync_retry(b"compressed", original)
        self.assertEqual(received, [b"b" * (10 * BPS)])
        self.assertIs(updated.segments[0], original.segments[0])
        self.assertIs(updated.segments[2], original.segments[2])
        self.assertEqual(updated.render(), "اول وسط آخر")
        self.assertFalse(updated.has_failures)

    def test_no_deduplication_across_failed_or_nonoverlapping_parts(self):
        result = voice.TranscriptionResult((
            voice.AudioSegment(0, BPS, "سلام"),
            voice.AudioSegment(BPS, 2 * BPS, "سلام"),
            voice.AudioSegment(2 * BPS, 3 * BPS, error="unknown"),
            voice.AudioSegment(3 * BPS, 4 * BPS, "سلام"),
        ))
        self.assertEqual(result.render().count("سلام"), 3)

    def test_wholly_unsuccessful_retry_keeps_original_range_without_spurious_changes(self):
        original = voice.TranscriptionResult((voice.AudioSegment(0, 30 * BPS, error="unknown"),))
        with patch.object(self.transcriber, "_decode_to_pcm", return_value=b"a" * (30 * BPS)), patch.object(
            sr.Recognizer, "recognize_google", side_effect=sr.RequestError("offline")
        ):
            updated = self.transcriber._sync_retry(b"compressed", original)
        self.assertEqual(updated, original)

    def test_network_timeout_has_failure_marker_instead_of_aborting(self):
        with patch.object(sr.Recognizer, "recognize_google", side_effect=TimeoutError()):
            result = voice.TranscriptionResult(tuple(self.transcriber._recognize_chunk(b"a" * BPS, 1, 1)))
        self.assertTrue(result.has_failures)
        self.assertIn("دریافت متن ناموفق بود", result.render())

    def test_successful_edit_and_retry_update_one_original_voice_row(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = str(Path(temp_dir) / "messages.db")
            init_db(db)
            save_message(chat_id=1, group_name="test", topic_id=2, message_id=11,
                         reply_to_message_id=None, sender_id=3, sender="test",
                         date="1405/07/23", sent_at=None, message="raw",
                         source="bot-live-voice-local-raw", db_file=db)
            for text, edited, source in (
                ("edited", True, "bot-live-voice-local-ai"),
                ("recovered raw", False, "bot-live-voice-local-raw"),
                ("edited recovered", True, "bot-live-voice-local-ai"),
            ):
                self.assertTrue(update_voice_transcript(
                    chat_id=1, topic_id=2, message_id=11, sender_id=3,
                    message=text, edited=edited, db_file=db,
                ))
                with closing(sqlite3.connect(db)) as connection:
                    self.assertEqual(connection.execute(
                        "SELECT message_id, sender_id, message, source FROM messages"
                    ).fetchall(), [(11, 3, text, source)])
            self.assertFalse(update_voice_transcript(
                chat_id=1, topic_id=2, message_id=11, sender_id=3,
                message="", edited=True, db_file=db,
            ))

    def test_storage_update_cannot_overwrite_other_topic_sender_or_nonvoice_source(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = str(Path(temp_dir) / "messages.db")
            init_db(db)
            for message_id, source in ((11, "bot-live-voice-local-raw"), (12, "bot-live-text")):
                save_message(
                    chat_id=1, group_name="test", topic_id=2, message_id=message_id,
                    reply_to_message_id=None, sender_id=3, sender="test", date="2026/09/29",
                    sent_at=None, message="before", source=source, db_file=db,
                )
            for topic, sender, message_id in ((9, 3, 11), (2, 9, 11), (2, 3, 12)):
                self.assertFalse(update_voice_transcript(
                    chat_id=1, topic_id=topic, sender_id=sender, message_id=message_id, message="wrong", db_file=db
                ))
            self.assertTrue(update_voice_transcript(
                chat_id=1, topic_id=2, sender_id=3, message_id=11, message="recovered", db_file=db
            ))
            with closing(sqlite3.connect(db)) as connection:
                rows = connection.execute("SELECT message FROM messages ORDER BY message_id").fetchall()
            self.assertEqual(rows, [("recovered",), ("before",)])


class EditorGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        provider = patch.object(voice, "AI_PROVIDER", "auto")
        provider.start()
        self.addCleanup(provider.stop)

    async def test_dropped_duplicated_and_reordered_markers_fall_back_without_guessed_text(self):
        text = "متن [AUDIO-GAP-001] ادامه [AUDIO-GAP-002] پایان"
        privacy = SimpleNamespace(redacted_text=text, entity_count=0, masked_count=0)
        for edited in (
            "متن حدسی بدون نشانگر",
            "[AUDIO-GAP-001] [AUDIO-GAP-001] [AUDIO-GAP-002]",
            "[AUDIO-GAP-002] [AUDIO-GAP-001]",
        ):
            with self.subTest(edited=edited), patch.object(
                voice, "generate_text_async", AsyncMock(return_value=SimpleNamespace(text=edited))
            ):
                report = await voice.AIProcessor().process(text, 1, privacy_result=privacy)
                self.assertEqual(report["cleaned_text"], text)
                self.assertEqual(report["edit_valid_parts"], 0)

    async def test_direct_edit_protects_and_locally_restores_gap_markers(self):
        marker = "[بخش 1:20 تا 1:45: قابل‌تشخیص نبود]"
        privacy = SimpleNamespace(sanitize=AsyncMock(side_effect=lambda text, chat_id: SimpleNamespace(
            redacted_text=text.replace("محمد", "[شخص-001]"), entity_count=1, masked_count=1
        )))
        generate = AsyncMock(side_effect=lambda text, **kwargs: SimpleNamespace(text=text))
        with patch.object(voice, "privacy_guard", privacy), patch.object(voice, "generate_text_async", generate):
            report = await voice.AIProcessor().process(f"محمد گفت {marker} ادامه", 1)
        outbound = generate.call_args.args[0]
        self.assertNotIn("محمد", outbound)
        self.assertNotIn(marker, outbound)
        self.assertIn("[AUDIO-GAP-001]", outbound)
        self.assertIn(marker, report["cleaned_text"])


if __name__ == "__main__":
    unittest.main()
