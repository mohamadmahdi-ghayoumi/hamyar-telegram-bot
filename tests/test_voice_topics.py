"""Exercise voice aggregation and reply routing without Telegram or AI calls."""

import asyncio
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from hamyar_bot.voice import handlers as voice


class VoiceTopicTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.chat_id, self.user_id = -100123, 7
        self.state = voice.MemoryState()
        self.state.groups[self.chat_id] = {"authorized": True, "project": "test"}
        self.sent_messages = []

        def send_message(**kwargs):
            message = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
            self.sent_messages.append(message)
            return message

        self.bot = SimpleNamespace(
            send_chat_action=AsyncMock(),
            send_message=AsyncMock(side_effect=send_message),
            get_file=AsyncMock(side_effect=lambda file_id: SimpleNamespace(
                download_as_bytearray=AsyncMock(return_value=file_id.encode("utf-8"))
            )),
        )
        self.privacy = SimpleNamespace(
            sanitize=AsyncMock(side_effect=lambda text, chat_id: SimpleNamespace(
                redacted_text=text, entity_count=0, masked_count=0
            )),
            restore_for_local_display=lambda text, chat_id: text,
        )
        self.processor = AsyncMock(side_effect=lambda text, *args, **kwargs: {
            "cleaned_text": text, "project": "", "person_name": "",
            "task": text, "hours": None, "status": "", "mentioned_people": [],
        })
        self.saved = Mock()
        self.updated = Mock()
        self.transcriber = SimpleNamespace(
            transcribe_detailed=AsyncMock(side_effect=lambda audio: voice.TranscriptionResult((
                voice.AudioSegment(0, 320000, audio.decode("utf-8")),
            ))),
            retry_failed=AsyncMock(),
        )
        self.stack = ExitStack()
        for name, value in {
            "state": self.state,
            "transcriber": self.transcriber,
            "privacy_guard": self.privacy,
            "sheets": SimpleNamespace(log=AsyncMock()),
            "save_message": self.saved,
            "update_voice_transcript": self.updated,
            "AI_PROVIDER": "auto",
            "AGGREGATION_SECONDS": 3600,
        }.items():
            self.stack.enter_context(patch.object(voice, name, value))
        self.stack.enter_context(patch.object(voice.AIProcessor, "process", self.processor))
        self.statuses = {}

    async def asyncTearDown(self):
        tasks = [bucket["task"] for bucket in self.state.pending.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.stack.close()

    async def feed(self, topic, message_id, text):
        status = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
        self.statuses[message_id] = status
        message = SimpleNamespace(
            message_thread_id=topic, message_id=message_id,
            voice=SimpleNamespace(file_id=text, duration=10, file_size=100),
            audio=None, reply_to_message=None,
            date=datetime(2026, 9, 29, tzinfo=timezone.utc),
            reply_text=AsyncMock(return_value=status),
        )
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=self.chat_id, type="supergroup", title="test"),
            effective_user=SimpleNamespace(id=self.user_id, username="tester", first_name="Test"),
            effective_message=message,
        )
        await voice.handle_voice(update, SimpleNamespace(bot=self.bot))

    async def flush(self, topic):
        task = self.state.pending[(self.chat_id, topic, self.user_id)]["task"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await voice._process_aggregated(self.chat_id, self.user_id, topic)

    async def test_interleaved_topics_keep_text_timers_storage_and_replies_separate(self):
        await self.feed(10, 101, "topic A first")
        first_a_task = self.state.pending[(self.chat_id, 10, self.user_id)]["task"]
        await self.feed(20, 102, "topic B only")
        b_task = self.state.pending[(self.chat_id, 20, self.user_id)]["task"]
        await asyncio.sleep(0)
        self.assertFalse(first_a_task.cancelling())
        await self.feed(10, 103, "topic A second")
        self.assertTrue(first_a_task.cancelling())
        self.assertFalse(b_task.cancelling())
        self.assertEqual(len(self.state.pending), 2)

        await self.flush(10)
        self.assertIn((self.chat_id, 20, self.user_id), self.state.pending)
        await self.flush(20)
        a, b = [call.kwargs for call in self.saved.call_args_list]
        self.assertEqual((a["topic_id"], a["message_id"], a["message"]),
                         (10, 103, "topic A first\n\ntopic A second"))
        self.assertEqual((b["topic_id"], b["message_id"], b["message"]),
                         (20, 102, "topic B only"))
        replies = [call.kwargs for call in self.bot.send_message.call_args_list]
        self.assertEqual([reply["message_thread_id"] for reply in replies], [10, 20])
        self.assertEqual([reply["reply_to_message_id"] for reply in replies], [103, 102])
        self.assertTrue(replies[0]["text"].startswith("💰 مصرف GLM:"))
        self.assertIn("✨ متن ویرایش‌شده", replies[0]["text"])
        self.statuses[103].delete.assert_awaited_once()
        self.statuses[102].delete.assert_awaited_once()

    async def test_long_transcript_continuations_stay_in_the_same_topic(self):
        await self.feed(30, 104, "long sample. " * 600)
        await self.flush(30)
        replies = [call.kwargs for call in self.bot.send_message.call_args_list]
        self.assertGreater(len(replies), 2)
        self.assertTrue(all(reply["message_thread_id"] == 30 for reply in replies))

    async def test_no_topic_and_unavailable_ai_keep_correct_scope(self):
        self.processor.side_effect = voice.AIProvidersUnavailableError("unavailable")
        await self.feed(None, 105, "regular chat")
        await self.flush(0)
        self.assertEqual(self.saved.call_args.kwargs["topic_id"], 0)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.statuses[105].edit_text.call_args.args[0], "unavailable")

    async def test_voice_editor_receives_aliases_without_posting_them(self):
        self.privacy.sanitize.side_effect = lambda text, chat_id: SimpleNamespace(
            redacted_text=text.replace("محمد", "[شخص-001]"),
            entity_count=1, masked_count=1,
        )
        self.privacy.restore_for_local_display = lambda text, chat_id: text.replace("[شخص-001]", "محمد")
        await self.feed(32, 110, "محمد گفت سلام")
        await self.flush(32)
        self.assertEqual(self.processor.call_args.args[0], "محمد گفت سلام")
        self.assertEqual(self.processor.call_args.kwargs["privacy_result"].redacted_text, "[شخص-001] گفت سلام")
        self.assertEqual(self.bot.send_message.await_count, 1)
        edited = self.bot.send_message.call_args.kwargs
        self.assertNotIn("[شخص-001]", edited["text"])
        self.assertTrue(edited["text"].startswith("💰 مصرف GLM:"))
        self.assertIn("✨ متن ویرایش‌شده", edited["text"])

    async def test_voice_ai_is_blocked_if_local_privacy_fails(self):
        self.privacy.sanitize.side_effect = RuntimeError("local privacy unavailable")
        await self.feed(32, 111, "متن")
        await self.flush(32)
        self.processor.assert_not_awaited()
        self.assertIn("پردازش محلی", self.statuses[111].edit_text.call_args.args[0])
        self.assertNotIn("متن خام ویس", self.statuses[111].edit_text.call_args.args[0])
        self.bot.send_message.assert_not_awaited()

    def missing_result(self):
        bps = voice.Transcriber.SAMPLE_RATE * voice.Transcriber.SAMPLE_WIDTH
        return voice.TranscriptionResult((
            voice.AudioSegment(0, 10 * bps, "متن اول"),
            voice.AudioSegment(10 * bps, 20 * bps, error="unknown"),
            voice.AudioSegment(20 * bps, 30 * bps, "متن آخر"),
        ))

    async def prepare_retry(self, topic=40):
        self.transcriber.transcribe_detailed.return_value = self.missing_result()
        self.transcriber.transcribe_detailed.side_effect = None
        await self.feed(topic, 106, "file")
        await self.flush(topic)
        token, job = next(iter(self.state.voice_retries.items()))
        query = SimpleNamespace(
            data=f"voice_retry:{token}", answer=AsyncMock(),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=self.chat_id, type="supergroup"),
                message_thread_id=topic,
            ),
        )
        return job, SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=999))

    async def test_missing_sections_visible_and_retry_updates_same_outputs_and_storage(self):
        job, update = await self.prepare_retry()
        status = self.sent_messages[0]
        self.assertIn("0:10 تا 0:20", self.bot.send_message.call_args.kwargs["text"])
        self.assertIsNotNone(self.bot.send_message.call_args.kwargs["reply_markup"])
        sent_edited = self.sent_messages[0]
        self.assertIn("0:10 تا 0:20", self.bot.send_message.call_args.kwargs["text"])
        outbound = self.processor.call_args.args[0]
        self.assertIn("[AUDIO-GAP-001]", outbound)
        self.assertNotIn("0:10", outbound)
        self.assertNotIn("[AUDIO-GAP-001]", self.bot.send_message.call_args_list[0].kwargs["text"])
        self.assertFalse(job["busy"])

        bps = voice.Transcriber.SAMPLE_RATE * voice.Transcriber.SAMPLE_WIDTH
        original = self.missing_result()
        recovered = voice.TranscriptionResult((
            original.segments[0], voice.AudioSegment(10 * bps, 20 * bps, "متن بازیابی‌شده"),
            original.segments[2],
        ))
        self.transcriber.retry_failed.return_value = recovered
        await voice.handle_voice_retry(update, SimpleNamespace(bot=self.bot))
        self.transcriber.retry_failed.assert_awaited_once_with(b"file", original)
        self.assertIn("متن بازیابی‌شده", status.edit_text.call_args.args[0])
        self.assertIsNone(status.edit_text.call_args.kwargs["reply_markup"])
        self.assertNotIn("قابل‌تشخیص نبود", status.edit_text.call_args.args[0])
        sent_edited.edit_text.assert_awaited_once()
        self.assertIn("متن بازیابی‌شده", sent_edited.edit_text.call_args.args[0])
        self.assertEqual(self.updated.call_args.kwargs["topic_id"], 40)
        self.assertEqual(self.updated.call_args.kwargs["message_id"], 106)
        self.assertEqual(self.updated.call_args.kwargs["sender_id"], self.user_id)
        self.assertEqual(self.processor.await_count, 2)
        self.assertEqual(len(self.state.voice_retries), 0)
        self.assertTrue(all(call.kwargs["message_thread_id"] == 40 for call in self.bot.send_message.call_args_list))

    async def test_retry_without_recovery_keeps_marker_and_does_not_charge_editor_again(self):
        job, update = await self.prepare_retry()
        self.updated.reset_mock()
        self.transcriber.retry_failed.return_value = self.missing_result()
        await voice.handle_voice_retry(update, SimpleNamespace(bot=self.bot))
        self.processor.assert_awaited_once()
        self.updated.assert_not_called()
        self.assertFalse(job["busy"])
        self.assertEqual(len(self.state.voice_retries), 1)
        self.assertIn("همچنان دریافت نشد", self.bot.send_message.call_args.kwargs["text"])

    async def test_callback_scope_busy_and_expiry_block_audio_requests(self):
        job, update = await self.prepare_retry()
        query = update.callback_query
        query.message.message_thread_id = 999
        await voice.handle_voice_retry(update, SimpleNamespace(bot=self.bot))
        self.assertTrue(query.answer.call_args.kwargs["show_alert"])
        query.message.message_thread_id = 40
        job["busy"] = True
        await voice.handle_voice_retry(update, SimpleNamespace(bot=self.bot))
        self.assertIn("ادامه دارد", query.answer.call_args.args[0])
        job["busy"] = False
        job["expires"] = 0
        await voice.handle_voice_retry(update, SimpleNamespace(bot=self.bot))
        self.assertIn("مهلت", query.answer.call_args.args[0])
        self.transcriber.retry_failed.assert_not_awaited()

    async def test_all_failed_audio_still_has_a_retry_button_without_ai_call(self):
        bps = voice.Transcriber.SAMPLE_RATE * voice.Transcriber.SAMPLE_WIDTH
        self.transcriber.transcribe_detailed.side_effect = None
        self.transcriber.transcribe_detailed.return_value = voice.TranscriptionResult((
            voice.AudioSegment(0, 10 * bps, error="request"),
        ))
        await self.feed(50, 107, "failed-file")
        await self.flush(50)
        self.assertIn("دریافت متن ناموفق بود", self.statuses[107].edit_text.call_args.args[0])
        self.assertIsNotNone(self.statuses[107].edit_text.call_args.kwargs["reply_markup"])
        self.processor.assert_not_awaited()

    async def test_multiple_voices_have_independent_timestamps_and_numbers(self):
        self.transcriber.transcribe_detailed.side_effect = None
        self.transcriber.transcribe_detailed.return_value = self.missing_result()
        await self.feed(40, 108, "file-one")
        await self.feed(40, 109, "file-two")
        await self.flush(40)
        text = self.saved.call_args.kwargs["message"]
        self.assertIn("بخش ویس 1 0:10 تا 0:20", text)
        self.assertIn("بخش ویس 2 0:10 تا 0:20", text)
        self.assertEqual(len(self.state.voice_retries), 1)

    async def test_successful_edit_replaces_original_row_without_a_second_insert(self):
        self.processor.side_effect = None
        self.processor.return_value = {"cleaned_text": "متن ویرایش‌شده", "project": ""}
        await self.feed(50, 140, "raw transcript")
        await self.flush(50)
        self.saved.assert_called_once()
        self.assertEqual(self.saved.call_args.kwargs["message"], "raw transcript")
        self.updated.assert_called_once()
        self.assertEqual(self.updated.call_args.kwargs["message"], "متن ویرایش‌شده")
        self.assertTrue(self.updated.call_args.kwargs["edited"])
        self.assertEqual(self.updated.call_args.kwargs["message_id"], 140)

    async def test_failed_edit_leaves_raw_transcript_in_original_row(self):
        self.processor.side_effect = voice.AIProvidersUnavailableError("unavailable")
        await self.feed(50, 141, "raw transcript")
        await self.flush(50)
        self.saved.assert_called_once()
        self.updated.assert_not_called()
        self.assertEqual(self.saved.call_args.kwargs["message"], "raw transcript")
        texts = [call.args[0] for call in self.statuses[141].edit_text.call_args_list]
        texts += [call.kwargs["text"] for call in self.bot.send_message.call_args_list]
        self.assertTrue(all("raw transcript" not in text for text in texts))

    async def test_only_edited_text_is_published_and_progress_is_removed(self):
        self.processor.side_effect = None
        self.processor.return_value = {"cleaned_text": "متن روان", "project": ""}
        await self.feed(51, 143, "raw only should never be visible")
        await self.flush(51)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(
            self.bot.send_message.call_args.kwargs["text"],
            "💰 مصرف GLM: ورودی 0 توکن | خروجی 0 توکن | هزینه $0.000000"
            "\n\n✨ متن ویرایش‌شده:\n\nمتن روان",
        )
        self.statuses[143].delete.assert_awaited_once()
        self.assertTrue(all("raw only" not in call.args[0]
                            for call in self.statuses[143].edit_text.call_args_list))

    async def test_guard_fallback_is_not_published_or_stored_as_successful_edit(self):
        self.processor.side_effect = None
        self.processor.return_value = {"cleaned_text": "raw transcript", "edit_valid_parts": 0}
        await self.feed(50, 142, "raw transcript")
        await self.flush(50)
        self.updated.assert_not_called()
        self.bot.send_message.assert_not_awaited()
        self.assertIn("ویرایش این صوت", self.statuses[142].edit_text.call_args.args[0])

    async def test_ai_unavailable_on_retry_replaces_old_edited_text(self):
        job, update = await self.prepare_retry()
        old_edited = self.sent_messages[0]
        original = self.missing_result()
        bps = voice.Transcriber.SAMPLE_RATE * voice.Transcriber.SAMPLE_WIDTH
        self.transcriber.retry_failed.return_value = voice.TranscriptionResult((
            original.segments[0], voice.AudioSegment(10 * bps, 20 * bps, "بازیابی"), original.segments[2],
        ))
        self.processor.side_effect = voice.AIProvidersUnavailableError("unavailable")
        await voice.handle_voice_retry(update, SimpleNamespace(bot=self.bot))
        self.assertEqual(old_edited.edit_text.call_args.args[0], "unavailable")
        self.assertNotIn("بازیابی", old_edited.edit_text.call_args.args[0])

    async def test_publish_error_keeps_recovered_text_for_retry_without_more_speech_requests(self):
        job, update = await self.prepare_retry()
        original = self.missing_result()
        bps = voice.Transcriber.SAMPLE_RATE * voice.Transcriber.SAMPLE_WIDTH
        self.transcriber.retry_failed.return_value = voice.TranscriptionResult((
            original.segments[0], voice.AudioSegment(10 * bps, 20 * bps, "بازیابی"), original.segments[2],
        ))
        status = self.sent_messages[0]
        status.edit_text.side_effect = voice.BadRequest("temporary edit failure")
        await voice.handle_voice_retry(update, SimpleNamespace(bot=self.bot))
        self.assertTrue(job["bucket"]["retry_needs_publish"])
        self.assertFalse(job["busy"])
        status.edit_text.side_effect = None
        await voice.handle_voice_retry(update, SimpleNamespace(bot=self.bot))
        self.transcriber.retry_failed.assert_awaited_once()
        self.assertIn("بازیابی", status.edit_text.call_args.args[0])
        self.assertEqual(len(self.state.voice_retries), 0)
        self.assertIn("متن به‌روز شد", self.bot.send_message.call_args.kwargs["text"])


if __name__ == "__main__":
    unittest.main()
