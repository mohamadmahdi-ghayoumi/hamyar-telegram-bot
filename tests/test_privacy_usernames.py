"""Conversation IDs must be hidden in cloud input, including IDs without @."""

import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import hamyar_bot.privacy.guard
import hamyar_bot.application as main
from hamyar_bot.storage.sqlite import (
    init_db, load_privacy_name_hints, record_private_entity,
    restore_privacy_aliases, save_message, set_chat_setting,
)


class UsernamePrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = str(Path(self.temp_dir.name) / "privacy-test.db")
        init_db(self.db_file)
        self.guard = hamyar_bot.privacy.guard.LocalPrivacyGuard()
        self.guard.enabled = True
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(
            main, "render_summary_documents", return_value=([b"png"], b"%PDF-test"),
        ))
        self.stack.enter_context(patch.object(self.guard, "_ner_entities", return_value=[]))
        self.stack.enter_context(patch.object(
            hamyar_bot.privacy.guard, "load_privacy_name_hints",
            side_effect=lambda chat_id: load_privacy_name_hints(chat_id, db_file=self.db_file),
        ))
        self.stack.enter_context(patch.object(
            hamyar_bot.privacy.guard, "record_private_entity",
            side_effect=lambda **kwargs: record_private_entity(db_file=self.db_file, **kwargs),
        ))
        self.stack.enter_context(patch.object(
            hamyar_bot.privacy.guard, "restore_privacy_aliases",
            side_effect=lambda text, chat_id: restore_privacy_aliases(text, chat_id, db_file=self.db_file),
        ))

    async def asyncTearDown(self):
        self.stack.close()
        self.temp_dir.cleanup()

    async def test_bare_at_prefixed_and_contextual_ids_are_pseudonymized(self):
        text = (
            "۱۴۰۵/۰۷/۱۱: sa-mo-66 - با @sa_mo_66 گفتگو کرد؛ "
            "آیدی m0hamadgh96 و شناسه ali_77 هم ثبت شد. "
            "شناسهٔ داخل کروشه [sa-mo-66] است."
        )
        protected = self.guard.sanitize_sync(text, 42).redacted_text
        for original in ("sa-mo-66", "@sa_mo_66", "m0hamadgh96", "ali_77"):
            self.assertNotIn(original, protected)
        self.assertGreaterEqual(protected.count("[شناسه-"), 4)
        self.assertNotIn("[sa-mo-66]", protected)
        self.assertEqual(self.guard.restore_for_local_display(protected, 42), text)

    async def test_sender_id_without_at_or_separator_is_protected(self):
        text = "۱۴۰۵/۰۷/۱۱: m0hamadgh96 - پیام کوتاه"
        protected = self.guard.sanitize_sync(text, 42).redacted_text
        self.assertNotIn("m0hamadgh96", protected)
        self.assertIn("[شناسه-001]", protected)

    async def test_same_id_keeps_its_chat_scoped_alias(self):
        first = self.guard.sanitize_sync("sa-mo-66", 42).redacted_text
        second = self.guard.sanitize_sync("sa-mo-66", 42).redacted_text
        different_chat = self.guard.sanitize_sync("sa-mo-66", 43).redacted_text
        self.assertEqual(first, second)
        self.assertEqual(different_chat, "[شناسه-001]")

    async def test_product_names_dates_and_links_are_not_mistaken_for_bare_usernames(self):
        text = "COVID-19، gpt-6-sol، 2026-09-29، [AUDIO-GAP-001] و t.me/sa-mo-66"
        protected = self.guard.sanitize_sync(text, 42).redacted_text
        self.assertIn("COVID-19", protected)
        self.assertIn("gpt-6-sol", protected)
        self.assertIn("2026-09-29", protected)
        self.assertIn("[AUDIO-GAP-001]", protected)
        self.assertNotIn("t.me/sa-mo-66", protected)
        self.assertIn("[پیوند-001]", protected)

    async def test_summary_hides_aliases_in_group_but_sends_them_to_ai(self):
        chat_id, topic_id = -10012, 5
        rows = [("۱۴۰۵/۰۷/۱۱", "sa-mo-66", "آیدی m0hamadgh96 را گفت")]
        events = []

        async def send_message(**kwargs):
            events.append(("telegram", kwargs["text"]))
            return SimpleNamespace()

        def generate(content, **kwargs):
            events.append(("api", content))
            return SimpleNamespace(text="گزارش برای [شناسه-001]")

        bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message))
        update = SimpleNamespace(message=SimpleNamespace(
            chat_id=chat_id, message_id=99, message_thread_id=topic_id,
            reply_text=AsyncMock(),
        ))
        with patch.object(main, "privacy_guard", self.guard), patch.object(
            main, "messages_for_update", return_value=(rows, topic_id)
        ), patch.object(main, "generate_text", Mock(side_effect=generate)), patch.object(
            main, "suggest_ershad_routes",
            return_value=(("OpenAI API", "openai", "gpt-6.1-sol", "deep", "medium"),),
        ):
            await main.handle_summarize(update, SimpleNamespace(bot=bot))

        self.assertEqual([event[0] for event in events], ["api", "telegram"])
        self.assertNotIn("sa-mo-66", events[0][1])
        self.assertNotIn("m0hamadgh96", events[0][1])
        self.assertIn("[شناسه-", events[0][1])
        self.assertIn("sa-mo-66", events[1][1])
        self.assertNotIn("[شناسه-", events[1][1])

    async def test_sender_and_topic_names_are_masked_but_dates_remain_readable(self):
        save_message(
            chat_id=42, group_name="آزمایش", topic_id=5, message_id=1,
            reply_to_message_id=None, sender_id=7, sender="مجتبی", date="۱۴۰۵/۰۷/۱۱",
            sent_at=None, message="مجتبی با مرتضی رضایی صحبت کرد", source="test",
            db_file=self.db_file,
        )
        set_chat_setting(42, "privacy_topic_name:5", "مرتضی رضایی", db_file=self.db_file)
        text = "۱۴۰۵/۰۷/۱۱: مجتبی - مجتبی با مرتضی رضایی صحبت کرد"
        self.guard.mask_dates = False
        protected = self.guard.sanitize_sync(text, 42).redacted_text
        for value in ("مجتبی", "مرتضی", "رضایی"):
            self.assertNotIn(value, protected)
        self.assertIn("۱۴۰۵/۰۷/۱۱", protected)
        self.assertNotIn("[تاریخ-", protected)
        self.assertIn("[شخص-", protected)

    async def test_numeric_and_ner_dates_remain_readable_while_identifiers_are_hidden(self):
        self.guard.mask_dates = False
        text = "۱۴۰۵/۰۷/۱۱: @test_user77 - در ۲۰ شهریور دیدار داشت."
        start = text.index("۲۰ شهریور")
        date = hamyar_bot.privacy.guard.DetectedEntity(start, start + len("۲۰ شهریور"), "DAT", "۲۰ شهریور", "local-ner")
        with patch.object(self.guard, "_ner_entities", return_value=[date]):
            protected = self.guard.sanitize_sync(text, 42).redacted_text
        self.assertIn("۱۴۰۵/۰۷/۱۱", protected)
        self.assertIn("۲۰ شهریور", protected)
        self.assertNotIn("[تاریخ-", protected)
        self.assertNotIn("@test_user77", protected)

    async def test_time_expressions_follow_the_date_preservation_setting(self):
        text = "تماس ساعت ۱۰ صبح بود."
        value = "ساعت ۱۰ صبح"
        start = text.index(value)
        time = hamyar_bot.privacy.guard.DetectedEntity(start, start + len(value), "TIM", value, "local-ner")
        for enabled in (False, True):
            self.guard.mask_dates = enabled
            with patch.object(self.guard, "_ner_entities", return_value=[time]):
                protected = self.guard.sanitize_sync(text, 42).redacted_text
            if enabled:
                self.assertIn("[زمان-", protected)
                self.assertNotIn(value, protected)
            else:
                self.assertIn(value, protected)
                self.assertNotIn("[زمان-", protected)

    async def test_date_masking_can_still_be_explicitly_enabled(self):
        self.guard.mask_dates = True
        protected = self.guard.sanitize_sync("۱۴۰۵/۰۷/۱۱: @test_user77 - متن", 42).redacted_text
        self.assertNotIn("۱۴۰۵/۰۷/۱۱", protected)
        self.assertIn("[تاریخ-", protected)

    async def test_existing_aliases_are_not_masked_again_or_recorded(self):
        text = "گزارش از [سازمان-011] و [شخص-001]"
        start = text.index("سازمان")
        entity = hamyar_bot.privacy.guard.DetectedEntity(start, start + len("سازمان"),
                                              "ORG", "سازمان", "local-ner")
        with patch.object(self.guard, "_ner_entities", return_value=[entity]), patch.object(
            hamyar_bot.privacy.guard, "record_private_entity"
        ) as record:
            result = self.guard.sanitize_sync(text, 42)
        self.assertEqual(result.redacted_text, text)
        record.assert_not_called()

    async def test_manually_registered_name_is_masked_without_title_or_sender(self):
        set_chat_setting(42, "privacy_name:مجتبی", "مجتبی", db_file=self.db_file)
        protected = self.guard.sanitize_sync("امروز با مجتبی صحبت کردم", 42).redacted_text
        self.assertNotIn("مجتبی", protected)
        self.assertIn("[شخص-001]", protected)

    async def test_only_group_admin_can_register_a_topic_name(self):
        message = SimpleNamespace(message_thread_id=5, reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=42, type="supergroup"),
            effective_user=SimpleNamespace(id=7),
        )
        context = SimpleNamespace(
            args=["مرتضی", "رضایی"],
            bot=SimpleNamespace(get_chat_member=AsyncMock(
                return_value=SimpleNamespace(status="member")
            )),
        )
        with patch.object(main, "set_chat_setting") as save:
            await main.handle_privacy_topic(update, context)
            save.assert_not_called()
            context.bot.get_chat_member.return_value.status = "administrator"
            await main.handle_privacy_topic(update, context)
            save.assert_called_once_with(42, "privacy_topic_name:5", "مرتضی رضایی")


if __name__ == "__main__":
    unittest.main()
