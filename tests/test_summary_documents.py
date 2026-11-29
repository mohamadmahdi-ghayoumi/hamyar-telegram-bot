import struct
import json
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hamyar_bot.documents.summary import summary_html, render_summary_documents, DOCUMENT_TITLES


class SourceParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.source = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == 'div' and ('id', 'source') in attrs:
            self.source = True

    def handle_endtag(self, tag):
        if tag == 'div':
            self.source = False

    def handle_data(self, data):
        if self.source:
            self.parts.append(data)


class SummaryDocumentTests(unittest.TestCase):
    def test_source_characters_and_fonts_are_preserved_and_html_is_escaped(self):
        text = '# عنوان\n\n**موضوع اصلی**\n  متن  با فاصله\tو نیم‌فاصله\n<>&"\n'
        page = summary_html(text)
        parser = SourceParser()
        parser.feed(page)
        self.assertEqual(''.join(parser.parts), text)
        self.assertIn('B Nazanin', page)
        self.assertIn('B Titr', page)
        self.assertIn('direction:rtl;text-align:right;unicode-bidi:isolate', page)
        self.assertNotIn('unicode-bidi:plaintext', page)
        self.assertIn('&lt;&gt;&amp;&quot;', page)
        for removed in ('ترتیب خواندن', 'بخش ۱ از', 'نمای مرتب‌شده', 'هادی'):
            self.assertNotIn(removed, page)

    def test_empty_summary_rejected(self):
        with self.assertRaises(ValueError):
            summary_html(' \n')

    def test_each_command_has_its_own_title_and_preserves_source(self):
        text = 'API عنوان\n__DOCUMENT_TITLE__\nمتن اصلی **بدون تغییر**'
        for command, title in DOCUMENT_TITLES.items():
            with self.subTest(command=command):
                page = summary_html(text, command)
                self.assertIn('header.textContent=' + json.dumps(title) + ';', page)
                parser = SourceParser()
                parser.feed(page)
                self.assertEqual(''.join(parser.parts), text)

    def test_paginated_files_cached_by_exact_text_and_scope(self):
        png = b'\x89PNG\r\n\x1a\n' + b'\0' * 8 + struct.pack('>II', 1600, 2200)

        def browser(args, **kwargs):
            for arg in args:
                if arg.startswith('--screenshot='):
                    Path(arg.split('=', 1)[1]).write_bytes(png)
                if arg.startswith('--print-to-pdf='):
                    Path(arg.split('=', 1)[1]).write_bytes(b'%PDF-test')
            return SimpleNamespace(returncode=0, stdout='<body data-pages="2" data-preserved="true">', stderr='')

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            'os.environ', {'RESULT_DIAGRAM_CACHE_DIR': directory}
        ), patch('hamyar_bot.documents.summary._browser_path', return_value='chromium'), patch(
            'hamyar_bot.documents.summary.subprocess.run', side_effect=browser
        ) as run:
            first = render_summary_documents('EXACT SUMMARY', cache_scope=(1, 2))
            self.assertEqual(first, ([png, png], b'%PDF-test'))
            self.assertEqual(run.call_count, 4)
            run.reset_mock()
            self.assertEqual(render_summary_documents('EXACT SUMMARY', cache_scope=(1, 2)), first)
            run.assert_not_called()
            render_summary_documents('EXACT SUMMARY', cache_scope=(1, 3))
            self.assertEqual(run.call_count, 4)
            render_summary_documents('DIFFERENT SUMMARY', cache_scope=(1, 2))
            self.assertEqual(run.call_count, 8)
            for command in ('analyze', 'suggest_ershad'):
                run.reset_mock()
                result = render_summary_documents('EXACT SUMMARY', cache_scope=(1, 2), command_name=command)
                self.assertEqual(run.call_count, 4)
                run.reset_mock()
                self.assertEqual(render_summary_documents('EXACT SUMMARY', cache_scope=(1, 2), command_name=command), result)
                run.assert_not_called()
            # Existing paginated caches can supply just the PDF without a browser.
            self.assertEqual(render_summary_documents('EXACT SUMMARY', cache_scope=(1, 2), include_images=False), ([], b'%PDF-test'))
            run.assert_not_called()
            # A fresh PDF-only request never takes screenshots or stores page PNGs.
            result = render_summary_documents('NEW PDF', cache_scope=(1, 4), include_images=False)
            self.assertEqual(result, ([], b'%PDF-test'))
            self.assertEqual(run.call_count, 2)
            self.assertFalse(any(arg.startswith('--screenshot=') for call in run.call_args_list for arg in call.args[0]))
            run.reset_mock()
            self.assertEqual(render_summary_documents('NEW PDF', cache_scope=(1, 4), include_images=False), result)
            run.assert_not_called()

    def test_text_loss_fails_instead_of_sending_truncated_pages(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            'os.environ', {'RESULT_DIAGRAM_CACHE_DIR': directory}
        ), patch('hamyar_bot.documents.summary._browser_path', return_value='chromium'), patch(
            'hamyar_bot.documents.summary.subprocess.run', return_value=SimpleNamespace(
                returncode=0, stdout='<body data-pages="2" data-preserved="false">', stderr=''
            )
        ):
            with self.assertRaisesRegex(RuntimeError, 'preserve all text'):
                render_summary_documents('EXACT SUMMARY', cache_scope=(1, 2))
            self.assertEqual(list(Path(directory).rglob('*.json')), [])
