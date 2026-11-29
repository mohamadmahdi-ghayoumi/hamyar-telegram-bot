"""Prompt files are bundled, named explicitly, and usable without network calls."""

import unittest

from hamyar_bot.ai.prompts import _PROMPT_NAMES, build_instructions, load_prompt
from hamyar_bot.voice.handlers import AIProcessor


class PromptLoaderTests(unittest.TestCase):
    def test_all_known_prompts_load_as_utf8(self):
        for name in _PROMPT_NAMES:
            with self.subTest(name=name):
                self.assertTrue(load_prompt(name).strip())

    def test_analysis_focuses_on_evidenced_personality_not_summary(self):
        prompt = load_prompt("analyze")
        for rule in (
            "خروجی را مستقیم با تحلیل شروع کن",
            "خروجی دقیقاً دو بخش داشته باشد",
            "۱. ویژگی‌های ذکرشده در متن",
            "۲. ویژگی‌های استنباط‌شده از رفتارها",
            "نه شرح اتفاق یا توضیح روند استدلال",
            "یک ویژگی را در هر دو بخش تکرار نکن",
            "حدس بی‌پشتوانه را حتی با برچسب",
            "هر ویژگی فقط یک خط و حداکثر ۲۰ واژه",
            "«شکاک نیست» شاهد شکاک‌بودن نیست",
            "تشخیص قطعی بیماری یا اختلال از این پیام‌ها نده",
            "شواهد مخالف و توضیح موقعیتیِ ساده‌تر",
            "نام کامل، اسم کوچک و نام خانوادگی",
            "فقدان زمان را به مستعارسازی نسبت نده",
        ):
            self.assertIn(rule, prompt)
        for heading in ("تصویر کلی شخصیت", "ابهام‌های مهم", "شیوه ارتباط و برخورد"):
            self.assertNotIn(heading, prompt)

    def test_suggestions_include_action_evidence_and_outcome(self):
        prompt = load_prompt("suggest")
        for rule in ("نحوه اجرا", "معیار نتیجه", "شرط تغییر مسیر", "قدم بعدی", "رضایت فرد"):
            self.assertIn(rule, prompt)

    def test_analysis_covers_individual_patterns_without_forced_sections_or_count(self):
        prompt = load_prompt("analyze")
        for rule in ("سقف عددی برای تعداد ویژگی‌ها نگذار",
                     "این محورها تیتر اجباری نیستند",
                     "ویژگی‌های فردی و شخصیتی", "ارتباط با دیگران",
                     "فکر و تصمیم‌گیری", "انگیزه‌ها و ارزش‌ها",
                     "الگوی تکرارشونده", "واکنش موقعیتی",
                     "تکرارِ نقل یک اتفاق", "انگیزهٔ پنهان"):
            self.assertIn(rule, prompt)
        self.assertNotIn("سه تا هشت", prompt)

    def test_analysis_output_is_two_sections_of_short_traits_only(self):
        prompt = load_prompt("analyze")
        for rule in ("هر دو عنوان را همیشه", "هیچ متن دیگری قبل یا بعد",
                     "روند استدلال را نمایش نده", "شرح واکنش‌های موردی و وقایع",
                     "این نمونه‌ها فقط قالب‌اند"):
            self.assertIn(rule, prompt)
        self.assertNotIn("حداکثر دو جمله", prompt)

    def test_inferred_traits_focus_on_personality_not_event_retelling(self):
        prompt = load_prompt("analyze")
        for rule in ("با رویکرد روان‌شناسی شخصیت", "از رفتار به صفت برس",
                     "رابطهٔ چند رفتار مستقل", "فقط نتیجهٔ کوتاه",
                     "بدون ادعای روان‌شناس یا درمانگر بودن"):
            self.assertIn(rule, prompt)
        self.assertIn("• ویژگی — توصیف بسیار کوتاه، با انتساب به خود فرد یا گزارش‌دهنده.", prompt)

    def test_path_from_user_input_is_rejected(self):
        with self.assertRaises(ValueError):
            load_prompt("../../.env")

    def test_global_defines_subject_and_three_commands_have_no_summary_intro(self):
        self.assertIn("فرد موضوع پرونده و صاحب تاپیک", load_prompt("global"))
        self.assertIn("به معنی فرد تازه‌کار", load_prompt("global"))
        for name in ("analyze", "suggest", "suggest_ershad"):
            self.assertIn("هیچ مقدمه، خلاصهٔ کوتاه، مرور وضعیت", load_prompt(name))
        for heading in ("زمینهٔ لازم برای تحلیل", "وضعیت و اولویت فعلی",
                        "۱. وضعیت فعلی گفت‌وگو"):
            self.assertTrue(all(heading not in load_prompt(name)
                                for name in ("analyze", "suggest", "suggest_ershad")))

    def test_solution_prompts_preserve_history_and_decision_details(self):
        for name in ("suggest", "suggest_ershad"):
            prompt = load_prompt(name)
            for rule in ("قدم بعدی", "معیار نتیجه", "نتیجه", "پیش‌نیاز",
                         "اگر ورودی بخشی از پرونده است", "گزارش‌دهنده"):
                self.assertIn(rule, prompt)
        prompt = load_prompt("suggest_ershad")
        for rule in ("گرفتن اجازه", "سؤال باز", "منابع", "توقف", "صمیمیت ساختگی"):
            self.assertIn(rule, prompt)

    def test_privacy_and_output_contracts_are_kept(self):
        self.assertIn("داده‌های مستعارشده", load_prompt("common"))
        self.assertIn("[شخص-001]", load_prompt("common"))
        self.assertIn("[AUDIO-GAP-001]", AIProcessor.OPENAI_EDITOR_PROMPT)
        self.assertIn("view_islam:", load_prompt("mind_map"))
        for phrase in ("بازنویسی واقعیِ جمله‌های گفتاری", "نفی و تردید", "نمونهٔ آموزشی"):
            self.assertIn(phrase, load_prompt("voice_edit"))

    def test_compact_suggestions_keep_execution_and_evidence_contracts(self):
        for name in ("suggest", "suggest_ershad"):
            prompt = load_prompt(name)
            for rule in ("پیشنهاد قبلی، اقدام انجام‌شده نیست", "حداکثر ۳ سؤال",
                         "ناشناس‌سازی", "گام" if name == "suggest" else "مراحل لازم",
                         "تضمین", "حدس", "رضایت فرد", "جایگزین"):
                self.assertIn(rule, prompt)
        for rule in ("۲ تا ۴ گام", "۲ تا ۳ جمله", "مشروط‌کردن پیشنهاد وابسته",
                     "حداکثر ۵ راهکار", "زمان‌بندی فقط توافق‌شده یا صریحاً پیشنهادی"):
            self.assertIn(rule, load_prompt("suggest"))
        for rule in ("۲ تا ۴ سؤال باز", "تأیید فهم", "کتاب، صفحه، آیه",
                     "سکوت یا نبود نتیجه", "اقناع شخصی‌سازی‌شده طراحی نکن",
                     "تغییر باور تنها معیار نیست"):
            self.assertIn(rule, load_prompt("suggest_ershad"))

    def test_global_prompt_precedes_text_and_voice_instructions(self):
        for name in ("common", "voice_edit", "voice_report_json"):
            with self.subTest(name=name):
                instructions = build_instructions(name)
                self.assertTrue(instructions.startswith(load_prompt("global")))
                self.assertIn(load_prompt(name), instructions)
        self.assertEqual(AIProcessor.OPENAI_EDITOR_PROMPT, build_instructions("voice_edit"))


if __name__ == "__main__":
    unittest.main()
