"""Diagrams reuse the exact answer without generating new findings."""
import unittest
from unittest.mock import patch

from hamyar_bot.documents.result_diagram import answer_sections, answer_outline, diagram_html
from tests.test_incremental_commands import IncrementalCommandTests
import hamyar_bot.application as bot


class DiagramContentTests(unittest.TestCase):
    def test_analysis_keeps_both_sections_and_qualifiers(self):
        text = (
            "۱. ویژگی‌های ذکرشده در متن\n• مهربان — به توصیف گزارش‌دهنده.\n"
            "۲. ویژگی‌های استنباط‌شده از رفتارها\n• مسئولیت‌پذیر — احتمالی؛ در گزارش‌های اخیر."
        )
        sections = answer_sections(text)
        self.assertEqual(len(sections), 2)
        page = diagram_html(text, "analyze")
        self.assertIn("به توصیف گزارش‌دهنده", page)
        self.assertIn("احتمالی؛ در گزارش‌های اخیر", page)
        self.assertIn('direction:rtl; text-align:right; unicode-bidi:isolate', page)
        self.assertNotIn('unicode-bidi:plaintext', page)

    def test_numbered_short_steps_are_not_dropped(self):
        sections = answer_sections("۱. مرحله نخست\n۲. مرحله دوم\n۳. مرحله سوم")
        self.assertEqual([title for title, _ in sections], ["مرحله نخست", "مرحله دوم", "مرحله سوم"])

    def test_long_answer_preserves_all_words_and_escapes_html(self):
        text = "### مرحله اول\n" + "متن نمونه " * 300 + "<img src=https://example.com>"
        sections = answer_sections(text)
        self.assertGreater(len(sections), 1)
        content = " ".join(item for _, items in sections for item in items)
        self.assertEqual(content.split(), text.splitlines()[1].split())
        self.assertNotIn("<img src=", diagram_html(text, "suggest_ershad"))

    def test_main_and_nested_headings_follow_the_original_order(self):
        text = (
            "# عنوان پرونده\n## وضعیت فعلی\n• نکته نخست\n"
            "## راهکارهای پیشنهادی\n**۱. تکمیل اطلاعات:**\n• اقدام اول\n"
            "**۲. تقویت صمیمیت:**\n• اقدام دوم\n## جمع‌بندی\nنتیجه"
        )
        title, sections = answer_outline(text)
        self.assertEqual(title, "عنوان پرونده")
        self.assertEqual([section["title"] for section in sections], [
            "وضعیت فعلی", "راهکارهای پیشنهادی", "جمع‌بندی",
        ])
        self.assertEqual(sections[1]["blocks"], [
            ("heading", "تکمیل اطلاعات"), ("text", "اقدام اول"),
            ("heading", "تقویت صمیمیت"), ("text", "اقدام دوم"),
        ])
        page = diagram_html(text, "suggest_ershad")
        self.assertNotIn("ترتیب خواندن", page)
        self.assertNotIn("بخش ۲ از ۳", page)
        self.assertIn('<span class="sub-number">۲.۱</span>', page)
        self.assertLess(page.index("تکمیل اطلاعات"), page.index("تقویت صمیمیت"))


class DiagramDeliveryTests(IncrementalCommandTests):
    async def test_analysis_and_suggestion_send_unchanged_text_and_only_pdf(self):
        self.save(10, "REPORT")
        for command in ("analyze", "suggest_ershad"):
            with self.subTest(command=command):
                self.message.reply_document.reset_mock()
                self.diagram.reset_mock()
                self.summary_documents.reset_mock()
                self.worker.reset_mock()
                self.context.bot.send_message.reset_mock()
                await getattr(bot, "handle_" + command)(self.update, self.context)
                self.context.bot.send_message.assert_awaited()
                self.assertIn("RESULT", self.context.bot.send_message.await_args.kwargs["text"])
                self.diagram.assert_not_called()
                self.summary_documents.assert_called_once()
                self.assertEqual(self.summary_documents.call_args.args, ("RESULT",))
                self.assertEqual(self.summary_documents.call_args.kwargs["command_name"], command)
                self.assertIs(self.summary_documents.call_args.kwargs["include_images"], False)
                self.assertEqual([
                    call.kwargs["filename"] for call in self.message.reply_document.await_args_list
                ], [f"{command}.pdf"])
                await getattr(bot, "handle_" + command)(self.update, self.context)
                self.assertEqual(self.worker.await_count, 1)
                self.assertEqual(self.message.reply_document.await_count, 2)

    async def test_summary_sends_unchanged_text_and_only_pdf_and_reuses_snapshot(self):
        self.save(10, "REPORT")
        for iteration in range(2):
            self.message.reply_document.reset_mock()
            await bot.handle_summarize(self.update, self.context)
            self.assertIn("RESULT", self.context.bot.send_message.await_args.kwargs["text"])
            self.assertEqual(self.summary_documents.call_args.args, ("RESULT",))
            self.assertIs(self.summary_documents.call_args.kwargs["include_images"], False)
            self.assertEqual([
                call.kwargs["filename"] for call in self.message.reply_document.await_args_list
            ], ["summary.pdf"])
            self.assertEqual([
                call.kwargs["document"].getvalue() for call in self.message.reply_document.await_args_list
            ], [b"%PDF-test"])
            self.assertEqual(self.worker.await_count, 1)
        self.diagram.assert_not_called()

    async def test_summary_render_failure_keeps_snapshot_and_retry_avoids_ai(self):
        self.save(10, "REPORT")
        self.summary_documents.side_effect = RuntimeError("browser failed")
        await bot.handle_summarize(self.update, self.context)
        self.assertTrue(bot.has_command_snapshot(-42, 7, "summarize"))
        self.assertIn("RESULT", self.context.bot.send_message.await_args.kwargs["text"])
        self.summary_documents.side_effect = None
        await bot.handle_summarize(self.update, self.context)
        self.assertEqual(self.worker.await_count, 1)
        self.assertEqual(self.message.reply_document.await_count, 1)

    async def test_diagram_failure_keeps_text_and_checkpoint(self):
        self.save(10, "REPORT")
        self.summary_documents.side_effect = RuntimeError("browser failed")
        await bot.handle_analyze(self.update, self.context)
        self.assertIn("RESULT", self.context.bot.send_message.await_args.kwargs["text"])
        self.assertTrue(bot.has_command_snapshot(-42, 7, "analyze"))
        self.worker.reset_mock()
        self.summary_documents.side_effect = None
        await bot.handle_analyze(self.update, self.context)
        self.worker.assert_not_awaited()
        self.assertEqual(self.message.reply_document.await_count, 1)
