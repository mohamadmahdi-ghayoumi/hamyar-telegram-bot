"""Keep the readable branching mind-map layout stable."""

import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import hamyar_bot.documents.mindmap as mindmap


class MindMapRenderingTests(unittest.TestCase):
    def test_single_image_contains_every_group(self):
        self.assertEqual(len(mindmap.PAGES), 1)
        self.assertEqual(mindmap.PAGES[0][1], list(mindmap.GROUPS))

    def test_html_has_root_branches_and_full_size_text_boxes(self):
        data = {key: "متن نمونه " * 24 for _, children in mindmap.GROUPS.values()
                for _, key in children}
        data["name"] = "فرد نمونه"
        html = mindmap._build_html(data, *mindmap.PAGES[0])
        self.assertIn('class="root"', html)
        self.assertIn('class="connections"', html)
        self.assertIn('class="branch left"', html)
        self.assertIn('class="branch right"', html)
        self.assertIn("min-height: 235px", html)
        self.assertNotIn("height: 190px", html)
        self.assertIn("فرد نمونه", html)

    def test_label_boxes_are_compact_and_centered_without_shrinking_text(self):
        page = mindmap._build_html({'name': 'مهران'}, *mindmap.PAGES[0])
        label_css = page.split('  .label {', 1)[1].split('}', 1)[0]
        self.assertIn('align-self: center', label_css)
        self.assertIn('justify-content: center; text-align: center', label_css)
        self.assertIn('font-size: 33px', label_css)
        self.assertIn('grid-template-columns: 300px minmax(0, 1fr)', page)
        self.assertNotIn('410px', page)

    def test_long_details_do_not_shrink_below_readable_font(self):
        self.assertGreaterEqual(mindmap._detail_font_size("نمونه " * 50), 26)

    def test_pdf_layout_retains_complete_long_details(self):
        value = "متن طولانی " * 150 + "پایان اطلاعات"
        page = mindmap._build_html({'name': 'مهران', 'address': value}, *mindmap.PAGES[0], truncate_details=False)
        self.assertIn(value, page)
        self.assertIn('<div class="root">مهران</div>', page)

    def test_pdf_is_printed_as_text_and_vectors_and_cached(self):
        pdf = b'%PDF-test /ToUnicode'

        def browser(args, **kwargs):
            for arg in args:
                if arg.startswith('--print-to-pdf='):
                    Path(arg.split('=', 1)[1]).write_bytes(pdf)
            self.assertFalse(any(arg.startswith('--screenshot=') for arg in args))
            return SimpleNamespace(returncode=0, stdout='<body data-height="4200">', stderr='')

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            'os.environ', {'RESULT_DIAGRAM_CACHE_DIR': directory}
        ), patch.object(mindmap, '_browser_path', return_value='chromium'), patch.object(
            mindmap.subprocess, 'run', side_effect=browser
        ) as run:
            data = {'name': 'مهران', 'address': 'API متن فارسی'}
            self.assertEqual(mindmap.render_mind_map_pdf(data, cache_scope=(1, 2)), pdf)
            self.assertEqual(run.call_count, 2)
            run.reset_mock()
            self.assertEqual(mindmap.render_mind_map_pdf(data, cache_scope=(1, 2)), pdf)
            run.assert_not_called()
            mindmap.render_mind_map_pdf(data, cache_scope=(1, 3))
            self.assertEqual(run.call_count, 2)

    def test_center_uses_only_the_saved_topic_title_even_for_cached_profiles(self):
        import hamyar_bot.application as bot
        privacy = SimpleNamespace(restore_for_local_display=Mock(side_effect=lambda text, _: text))
        with patch.object(bot, "get_chat_setting", return_value="مهران") as setting, patch.object(
            bot, "privacy_guard", privacy
        ):
            data = bot.mind_map_display_data({"name": "نام و توضیح اضافه مدل"}, -42, 7)
        setting.assert_called_once_with(-42, "privacy_topic_name:7", "")
        self.assertEqual(data["name"], "مهران")
        page = mindmap._build_html(data, *mindmap.PAGES[0])
        self.assertIn('<div class="root">مهران</div>', page)
        self.assertNotIn("نام و توضیح اضافه مدل", page)


if __name__ == "__main__":
    unittest.main()
