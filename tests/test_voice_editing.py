import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hamyar_bot.voice.editing import split_voice_edit_source, voice_edit_is_safe, normalize_voice_edit, voice_edit_issues
from hamyar_bot.voice import handlers as voice


class VoiceEditSafetyTests(unittest.TestCase):
    def test_split_preserves_all_words_and_protected_tokens(self):
        source = ("کلمه " * 50 + "[شخص-001] [AUDIO-GAP-001] 20 مهر 1405. ") * 3
        chunks = split_voice_edit_source(source, max_chars=180)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 180 for c in chunks))
        self.assertEqual(" ".join(chunks).split(), source.split())

    def test_short_text_is_not_reformatted_before_editing(self):
        source = "یک جمله.\n\nجملهٔ بعدی."
        self.assertEqual(split_voice_edit_source(source), [source])

    def test_lost_alias_numbers_empty_and_guessed_gap_are_rejected(self):
        source = "[شخص-001] در 20 مهر [AUDIO-GAP-001] گفت نمی‌آید."
        self.assertTrue(voice_edit_is_safe(source, source.replace("20", "۲۰")))
        for edited in ("", source.replace("[شخص-001]", "شخص"),
                       source.replace("20", "21"),
                       source.replace("[AUDIO-GAP-001]", "متن حدسی")):
            self.assertFalse(voice_edit_is_safe(source, edited))

    def test_repeated_mentions_and_digit_format_do_not_reject_valid_edit(self):
        source = "[شخص-001] گفت ساعت 10 می‌آید. بعد [شخص-001] دوباره گفت ساعت 10."
        edited = "[شخص-001] گفت ساعت ۱۰ می‌آید و دوباره تأکید کرد."
        self.assertTrue(voice_edit_is_safe(source, edited))
        self.assertEqual(voice_edit_issues(source, edited.replace("۱۰", "۱۱")), ["changed_numbers"])

    def test_known_id_format_is_repaired_without_restoring_private_names(self):
        source = "[سازمان-011] و [شخص-001]"
        edited = "[سازمان ۰۱۱] و شخص-1"
        self.assertEqual(normalize_voice_edit(source, edited), source)
        self.assertFalse(voice_edit_is_safe(source, normalize_voice_edit(source, "[سازمان-012]")))


class VoiceEditorRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_first_edit_is_repaired_before_returning(self):
        text = "[شخص-001] ساعت 20 گفت نمی‌آید."
        privacy = SimpleNamespace(redacted_text=text, entity_count=1, masked_count=1)
        api = AsyncMock(side_effect=[SimpleNamespace(text=text.replace("20", "21")),
                                   SimpleNamespace(text=text)])
        with patch.object(voice, "AI_PROVIDER", "auto"), patch.object(voice, "generate_text_async", api):
            result = await voice.AIProcessor().process(text, 0, privacy_result=privacy)
        self.assertEqual(api.call_count, 2)
        self.assertEqual(result["cleaned_text"], text)
        self.assertEqual(result["edit_valid_parts"], 1)
        self.assertEqual(api.call_args.kwargs["operation"], "voice_edit_repair")

    async def test_long_transcript_uses_deep_editing_and_reassembles_every_part(self):
        text = "گزارش آزمایشی درباره [شخص-001]. " * 250
        privacy = SimpleNamespace(redacted_text=text, entity_count=1, masked_count=1)
        api = AsyncMock(side_effect=lambda text, **kwargs: SimpleNamespace(text=text))
        with patch.object(voice, "AI_PROVIDER", "auto"), patch.object(voice, "generate_text_async", api):
            result = await voice.AIProcessor().process(text, 0, privacy_result=privacy)
        self.assertGreater(api.call_count, 1)
        self.assertEqual(result["cleaned_text"].split(), text.split())
        for call in api.call_args_list:
            self.assertEqual(call.kwargs["tier"], "deep")
            self.assertEqual(call.kwargs["max_output_tokens"], 8192)
            self.assertIn("بازنویسی واقعیِ جمله‌های گفتاری", call.kwargs["instructions"])


if __name__ == "__main__":
    unittest.main()
