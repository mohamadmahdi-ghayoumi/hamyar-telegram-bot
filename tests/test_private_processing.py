"""Keep pseudonymized AI inputs private while delivering normal bot results."""

import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import hamyar_bot.application as main


class PrivateProcessingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.real_suggest_routes = main.suggest_ershad_routes
        self.chat_id = -100123
        self.topic_id = 88
        self.raw_name = "محمد"
        self.alias = "[شخص-001]"
        self.events = []
        self.bot = SimpleNamespace(send_message=AsyncMock(side_effect=self.send))
        self.context = SimpleNamespace(bot=self.bot, args=["پرسش؟"])
        self.message = SimpleNamespace(
            chat_id=self.chat_id, message_id=55, message_thread_id=self.topic_id,
            chat=SimpleNamespace(id=self.chat_id, type="supergroup", title="test"),
            reply_text=AsyncMock(),
            reply_document=AsyncMock(),
        )
        self.update = SimpleNamespace(message=self.message, effective_user=SimpleNamespace(id=7))
        self.rows = [("۱۴۰۵/۰۷/۱۱", self.raw_name, "متن آزمایشی")]
        self.privacy = SimpleNamespace(
            sanitize_sync=Mock(side_effect=lambda text, chat_id: SimpleNamespace(
                redacted_text=text.replace("۱۴۰۵/۰۷/۱۱", "[تاریخ-001]").replace(
                    self.raw_name, self.alias
                )
            )),
            restore_for_local_display=Mock(side_effect=lambda text, chat_id: text.replace(
                self.alias, self.raw_name
            )),
        )
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(main, "render_result_diagram", return_value=b"png"))
        self.stack.enter_context(patch.object(main, "render_summary_documents", return_value=([b"png"], b"%PDF-test")))
        self.stack.enter_context(patch.object(main, "privacy_guard", self.privacy))
        self.stack.enter_context(patch.object(
            main, "messages_for_update", return_value=(self.rows, self.topic_id)
        ))
        self.stack.enter_context(patch.object(
            main, "suggest_ershad_routes",
            return_value=(("OpenAI API", "openai", "gpt-6.1-sol", "deep", "medium"),),
        ))
        self.snapshot = self.stack.enter_context(patch.object(
            main, "get_command_snapshot", return_value=None
        ))
        self.latest_message_id = self.stack.enter_context(patch.object(
            main, "get_latest_message_id", return_value=100
        ))
        self.save_snapshot = self.stack.enter_context(patch.object(
            main, "save_command_snapshot"
        ))
        self.generated = Mock(side_effect=self.generate)
        self.stack.enter_context(patch.object(main, "generate_text", self.generated))

    async def asyncTearDown(self):
        self.stack.close()

    async def send(self, **kwargs):
        self.events.append(("telegram", kwargs))
        return SimpleNamespace()

    def generate(self, content, **kwargs):
        self.events.append(("api", content))
        return SimpleNamespace(text=f"پاسخ برای {self.alias}")

    async def test_text_commands_send_only_final_output_to_group(self):
        handlers = (
            main.handle_analyze, main.handle_suggest_ershad, main.handle_question,
        )
        for handler in handlers:
            with self.subTest(handler=handler.__name__):
                self.events.clear()
                await handler(self.update, self.context)
                self.assertEqual([kind for kind, _ in self.events], ["api", "telegram"])
                protected = self.events[0][1]
                self.assertTrue(self.generated.call_args.kwargs["instructions"].startswith(
                    main.load_prompt("global")
                ))
                final = self.events[1][1]
                self.assertIn(self.alias, protected)
                self.assertNotIn(self.raw_name, protected)
                self.assertIn(self.raw_name, final["text"])
                self.assertNotIn(self.alias, final["text"])
                self.assertEqual(final["message_thread_id"], self.topic_id)

    async def test_summary_hides_source_and_aliases_but_sends_final_answer(self):
        await main.handle_summarize(self.update, self.context)
        self.assertEqual([kind for kind, _ in self.events], ["api", "telegram"])
        self.assertNotIn(self.raw_name, self.events[0][1])
        self.assertIn(self.alias, self.events[0][1])
        self.assertTrue(self.events[1][1]["text"].startswith("توکن: ورودی 0 | خروجی 0\n"))
        self.assertNotIn("مدل:", self.events[1][1]["text"])
        self.assertNotIn("سطح استدلال:", self.events[1][1]["text"])
        self.assertIn("🧾 خلاصهٔ نهایی:", self.events[1][1]["text"])
        self.assertIn(self.raw_name, self.events[1][1]["text"])

    async def test_cached_text_is_restored_again_at_group_boundary(self):
        self.snapshot.return_value = {
            "last_message_id": 100,
            "result_text": f"خروجی ذخیره‌شده برای {self.alias}",
            "updated_at": "2026-11-04T00:00:00+00:00",
        }
        with patch.object(main, "messages_for_update", side_effect=[
            (self.rows, self.topic_id), ([], self.topic_id),
        ]):
            await main.handle_summarize(self.update, self.context)
        sent = self.events[-1][1]["text"]
        self.assertIn(self.raw_name, sent)
        self.assertNotIn(self.alias, sent)
        self.generated.assert_not_called()

    async def test_group_boundary_never_displays_unknown_internal_alias(self):
        await main.send_long_message(
            self.context, self.chat_id, "خروجی برای سازمان ۹۹۹", 55, self.topic_id
        )
        sent = self.events[-1][1]["text"]
        self.assertNotIn("سازمان ۹۹۹", sent)
        self.assertIn("نام اصلی قابل بازیابی نیست", sent)

    async def test_suggest_ershad_hides_route_details_from_every_output(self):
        routes = (
            ("OpenAI API", "openai", "gpt-6.1-sol", "deep", "medium"),
            ("OpenRouter API", "openrouter", "test/model", "light", "high"),
        )
        with patch.object(main, "suggest_ershad_routes", return_value=routes):
            await main.handle_suggest_ershad(self.update, self.context)
        self.assertEqual(self.generated.call_count, 2)
        self.assertEqual(
            {call.kwargs["providers"] for call in self.generated.call_args_list},
            {("openai",), ("openrouter",)},
        )
        self.assertEqual(
            {call.kwargs["reasoning_effort"] for call in self.generated.call_args_list},
            {"medium", "high"},
        )
        sent = [payload["text"] for kind, payload in self.events if kind == "telegram"]
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(text.startswith("توکن: ورودی 0 | خروجی 0\n") for text in sent))
        self.assertTrue(all("API:" not in text for text in sent))
        self.assertTrue(all("مدل:" not in text for text in sent))
        self.assertTrue(all("سطح استدلال:" not in text for text in sent))

    async def test_single_route_progress_hides_model_and_reasoning(self):
        route = (("OpenRouter API", "openrouter", "z-ai/glm-5.3-flash", "light", "medium"),)
        with patch.object(main, "suggest_ershad_routes", return_value=route):
            await main.handle_suggest_ershad(self.update, self.context)
        progress_text = self.message.reply_text.await_args.args[0]
        self.assertEqual(
            progress_text,
            "در حال آماده‌سازی پیشنهاد ارشادی…",
        )
        self.assertNotIn("GLM", progress_text)
        self.assertNotIn("medium", progress_text)
        progress = self.message.reply_text.return_value
        progress.edit_text.assert_awaited_with("پیشنهاد ارشادی ارسال شد.")

    async def test_second_analysis_uses_previous_result_and_only_new_messages(self):
        old_row = ("قدیمی", "گزارش‌دهنده", "پیام قدیمی")
        new_row = ("جدید", "گزارش‌دهنده", "پیام جدید")
        self.snapshot.return_value = {
            "last_message_id": 90,
            "result_text": "تحلیل قبلی محفوظ",
            "updated_at": "2026-10-28T00:00:00+00:00",
        }

        def selected_messages(update, after_message_id=None, command_name=None, **kwargs):
            return ([new_row] if after_message_id == 90 else [old_row, new_row], self.topic_id)

        with patch.object(main, "messages_for_update", side_effect=selected_messages):
            await main.handle_analyze(self.update, self.context)

        api_content = next(value for kind, value in self.events if kind == "api")
        self.assertIn("تحلیل قبلی محفوظ", api_content)
        self.assertIn("پیام جدید", api_content)
        self.assertNotIn("پیام قدیمی", api_content)
        self.save_snapshot.assert_called_once()
        self.assertEqual(self.save_snapshot.call_args.args[2], "analyze")
        self.assertEqual(self.save_snapshot.call_args.args[4], 100)

    async def test_repeated_analysis_without_new_messages_reuses_snapshot_without_api(self):
        self.snapshot.return_value = {
            "last_message_id": 100,
            "result_text": "همان تحلیل قبلی",
            "updated_at": "2026-10-28T00:00:00+00:00",
        }

        def selected_messages(update, after_message_id=None, command_name=None, **kwargs):
            return ([] if after_message_id == 100 else self.rows, self.topic_id)

        with patch.object(main, "messages_for_update", side_effect=selected_messages):
            await main.handle_analyze(self.update, self.context)

        self.generated.assert_not_called()
        self.save_snapshot.assert_not_called()
        sent = [payload["text"] for kind, payload in self.events if kind == "telegram"]
        self.assertEqual(len(sent), 1)
        self.assertIn("همان تحلیل قبلی", sent[0])
        progress = self.message.reply_text.return_value
        progress.edit_text.assert_awaited_with(
            "تحلیل قبلی ارسال شد؛ پیام تازه‌ای وجود نداشت."
        )

    def test_default_comparison_routes_have_requested_models_and_efforts(self):
        with patch.dict(main.os.environ, {
            "SUGGEST_ERSHAD_ROUTES": main.DEFAULT_SUGGEST_ERSHAD_ROUTES,
        }):
            routes = self.real_suggest_routes()
        self.assertEqual(routes, [
            ("OpenRouter API", "openrouter", "z-ai/glm-5.3-flash", "light", "medium"),
        ])

    def test_usage_header_hides_provider_model_and_reasoning(self):
        header = main.format_usage_header(
            (), label="OpenRouter API", model="z-ai/glm-5.3-flash",
            reasoning_effort="high",
        )
        self.assertEqual(
            header,
            "توکن: ورودی 0 | خروجی 0\n"
            "هزینه این درخواست: ثبت نشد\n\n",
        )

    async def test_status_reports_usage_for_the_active_command_provider(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=123, type="private"),
            effective_user=SimpleNamespace(id=7),
            effective_message=message,
        )
        status = {
            "usage": {
                "openrouter": {
                    "today_requests": 2,
                    "month_requests": 9,
                    "month_cost_usd": 0.1234,
                },
                "openai": {
                    "today_requests": 99,
                    "month_requests": 99,
                    "month_cost_usd": 99.0,
                    "daily_limit": 20,
                    "monthly_limit_usd": 1.0,
                },
            },
            "openai": {},
        }
        route = (("OpenRouter API", "openrouter", "z-ai/glm-5.3-flash", "light", "medium"),)
        privacy = SimpleNamespace(runtime_status=Mock(return_value="ready"))
        with patch.object(main, "ALLOWED_USER_IDS", {7}), patch.object(
            main, "suggest_ershad_routes", return_value=route
        ), patch.object(main, "get_ai_runtime_status", return_value=status), patch.object(
            main, "privacy_guard", privacy
        ):
            await main.handle_status(update, SimpleNamespace(bot=SimpleNamespace()))

        output = message.reply_text.await_args.args[0]
        self.assertIn("💳 مصرف پردازش", output)
        self.assertIn("• امروز: 2 درخواست", output)
        self.assertIn("• این ماه: 9 درخواست / $0.1234", output)
        self.assertNotIn("OpenRouter", output)
        self.assertNotIn("GLM", output)

    async def test_mind_map_sends_one_labeled_pdf_per_comparison_route(self):
        self.message.reply_document = AsyncMock()
        routes = (
            ("OpenAI API", "openai", "gpt-6.1-sol", "deep", "medium"),
            ("OpenRouter API", "openrouter", "z-ai/glm-5.3-flash", "light", "low"),
        )
        with patch.object(main, "suggest_ershad_routes", return_value=routes), patch.object(
            main, "run_private_analysis_with_usage",
            AsyncMock(return_value=({"name": self.alias}, [])),
        ) as analyze, patch.object(main, "render_mind_map_pdf_bytes", return_value=b"%PDF-test"):
            await main.handle_mind_map(self.update, self.context)
        self.assertEqual(analyze.await_count, 2)
        self.assertEqual(self.message.reply_document.await_count, 2)
        for call in self.message.reply_document.await_args_list:
            self.assertEqual(call.kwargs["filename"], "mind_map.pdf")
            self.assertTrue(call.kwargs["document"].getvalue().startswith(b"%PDF-"))
        captions = [call.kwargs["caption"] for call in self.message.reply_document.await_args_list]
        self.assertTrue(all("مدل:" not in value for value in captions))
        self.assertTrue(all("سطح استدلال:" not in value for value in captions))
        self.assertTrue(all("API:" not in value for value in captions))

    async def test_summary_and_analysis_distinguish_subject_from_reporter_per_topic(self):
        for handler in (main.handle_summarize, main.handle_analyze):
            self.events.clear()
            with patch.object(main, "get_chat_setting", return_value="فرد آزمایشی") as setting:
                await handler(self.update, self.context)
            setting.assert_called_with(self.chat_id, f"privacy_topic_name:{self.topic_id}", "")
            content = next(value for kind, value in self.events if kind == "api")
            self.assertIn("عنوان تاپیک / فرد موضوع پرونده: فرد آزمایشی", content)
            self.assertIn(f"فرستنده / گزارش‌دهنده: {self.alias}", content)
            self.assertNotIn(self.raw_name, content)

    async def test_subject_name_references_stay_linked_in_every_chunk(self):
        title = "مجتبی ناطقی"
        for handler in (main.summarize_messages, main.analyze_messages,
                        main.suggest_solutions_ershad):
            with patch.object(main, "get_chat_setting", return_value=title), patch.object(
                main, "MAX_TOKENS", 5
            ), patch.object(main, "chat_with_api", return_value="test") as api:
                handler([("", "گزارش‌دهنده", "مجتبی آمد و ناطقی صحبت کرد " * 10)],
                        self.chat_id, self.topic_id)
            self.assertGreater(api.call_count, 1)
            for call in api.call_args_list:
                self.assertIn(title, call.args[0])
                self.assertIn("اشاره‌های مختلف به همین یک نفرند", call.args[0])
                self.assertIn("اجزای عنوان متعلق به یک فردند", call.args[0])
                self.assertIn("گزارش‌دهنده هم‌نام", call.args[0])

    async def test_long_text_commands_return_only_the_final_merged_answer(self):
        rows = [("", "reporter", "event one"), ("", "reporter", "event two")]
        for handler in (main.summarize_messages, main.analyze_messages,
                        main.suggest_solutions_ershad):
            with patch.object(main, "MAX_TOKENS", 10), patch.object(
                main, "chat_with_api", side_effect=["PART A", "PART B", "ONE FINAL"]
            ) as api:
                result = handler(rows, self.chat_id, self.topic_id)
            self.assertEqual(result, "ONE FINAL")
            self.assertIn("PART A", api.call_args.args[0])
            self.assertIn("PART B", api.call_args.args[0])
            self.assertTrue(api.call_args.kwargs["restore_output"])
            self.assertTrue(all(not c.kwargs["restore_output"]
                                for c in api.call_args_list[:-1]))

    async def test_long_question_keeps_question_in_all_calls_and_merges(self):
        rows = [("", "reporter", "event one"), ("", "reporter", "event two")]
        question = "نتیجه چه بود؟"
        with patch.object(main, "MAX_TOKENS", 10), patch.object(
            main, "chat_with_api", side_effect=["PART A", "PART B", "ONE ANSWER"]
        ) as api:
            result = main.ask_question(rows, question, self.chat_id, self.topic_id)
        self.assertEqual(result, "ONE ANSWER")
        self.assertTrue(all(question in c.args[0] for c in api.call_args_list))
        self.assertIn("پاسخ به سؤال کاربر", api.call_args.args[0])

    async def test_long_summary_never_posts_intermediate_chunks(self):
        self.rows = [("۱۴۰۵/۰۷/۱۱", "محمد", " ".join(f"کلمه{i}" for i in range(40)))]
        main.messages_for_update.return_value = (self.rows, self.topic_id)
        with patch.object(main, "MAX_TOKENS", 12):
            await main.handle_summarize(self.update, self.context)
        api_inputs = [value for kind, value in self.events if kind == "api"]
        group_posts = [value for kind, value in self.events if kind == "telegram"]
        self.assertGreater(len(api_inputs), 1)
        self.assertEqual(len(group_posts), 1)
        self.assertTrue(all(self.raw_name not in value for value in api_inputs))

    async def test_local_privacy_failure_blocks_cloud_call(self):
        self.privacy.sanitize_sync.side_effect = RuntimeError("local privacy unavailable")
        await main.handle_summarize(self.update, self.context)
        self.generated.assert_not_called()
        self.assertEqual([kind for kind, _ in self.events], ["telegram"])
        self.assertIn("خطا در پردازش", self.events[0][1]["text"])
        self.save_snapshot.assert_not_called()

    async def test_mind_map_uses_private_input_without_audit_post(self):
        with patch.object(main, "load_mind_map_profile", return_value=None), patch.object(
            main, "save_mind_map_profile"
        ), patch.object(main, "_extract_json_object", return_value={"name": self.alias}):
            await main.run_private_analysis(
                main.mind_map_messages, self.rows, self.chat_id, self.topic_id
            )
        self.assertEqual([kind for kind, _ in self.events], ["api"])
        self.assertNotIn(self.raw_name, self.events[0][1])

    async def test_start_shows_public_and_hadi_commands_in_one_message(self):
        with patch.dict(main.os.environ, {"HADI_ACCOUNT_USER_ID": "7"}):
            await main.handle_start(self.update, self.context)
        self.message.reply_text.assert_awaited_once()
        start_text = self.message.reply_text.call_args.args[0]
        self.assertTrue(start_text.startswith(
            "سلام! اسم من هادی و دستیار هوش مصنوعی ارشاد هستم."
        ))
        visible = [word for word in start_text.split() if word.startswith("/")]
        self.assertEqual(visible[:5], [
            "/ask", "/summarize", "/analyze",
            "/suggest_ershad", "/mind_map",
        ])
        self.assertNotIn("/suggest", visible)
        for command in ("/hadi_sync", "/hadi_voice", "/hadi_groups", "/hadi_allow", "/hadi_voices", "/hadi", "/hadi_help"):
            self.assertIn(command, visible)

    async def test_start_hides_hadi_commands_from_other_accounts_or_unknown_identity(self):
        for history_id in ("7", ""):
            for user_id in (7, 99, None):
                if history_id == "7" and user_id == 7:
                    continue
                self.update.effective_user = SimpleNamespace(id=user_id) if user_id else None
                self.message.reply_text.reset_mock()
                with patch.dict(main.os.environ, {"HADI_ACCOUNT_USER_ID": ""}), patch.object(
                    main, "get_chat_setting", return_value=history_id
                ):
                    await main.handle_start(self.update, self.context)
                text = self.message.reply_text.await_args.args[0]
                self.assertNotIn("/hadi", text)
                self.assertIn("/ask", text)

    async def test_start_recognizes_hadi_from_shared_history_identity(self):
        with patch.dict(main.os.environ, {"HADI_ACCOUNT_USER_ID": ""}), patch.object(
            main, "get_chat_setting", return_value="7"
        ):
            await main.handle_start(self.update, self.context)
        self.assertIn("/hadi_sync", self.message.reply_text.await_args.args[0])

    async def test_telegram_menu_has_only_the_same_five_commands(self):
        set_commands = AsyncMock()
        await main.configure_public_commands(SimpleNamespace(
            bot=SimpleNamespace(set_my_commands=set_commands)
        ))
        self.assertEqual(
            [command.command for command in set_commands.await_args.args[0]],
            ["ask", "summarize", "analyze", "suggest_ershad", "mind_map"],
        )

    async def test_removed_suggest_has_no_registered_command_handler(self):
        application = Mock()
        main.register_ai_command_handlers(application)
        commands = set().union(*(
            call.args[0].commands for call in application.add_handler.call_args_list
        ))
        self.assertNotIn("suggest", commands)
        for command in ("ask", "summarize", "analyze", "suggest_ershad", "mind_map"):
            self.assertIn(command, commands)

    async def test_ask_without_question_gives_usage_without_ai_call(self):
        self.context.args = []
        await main.handle_question(self.update, self.context)
        self.message.reply_text.assert_awaited_once()
        self.assertIn("/ask", self.message.reply_text.call_args.args[0])
        self.generated.assert_not_called()


if __name__ == "__main__":
    unittest.main()
