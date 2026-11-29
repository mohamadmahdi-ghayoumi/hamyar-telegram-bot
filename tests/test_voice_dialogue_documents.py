import tempfile
import unittest
from pathlib import Path

from docx import Document

from hamyar_bot.documents.dialogue import (
    normalize_dialogue_markup,
    render_dialogue_docx,
)


class VoiceDialogueDocumentTests(unittest.TestCase):
    MARKUP = """# گفت‌وگوی آزمایشی
زیرعنوان: موضوع نمونه
## ۱. آغاز گفت‌وگو
مجری: پرسش برنامه چیست؟
کارشناس: پاسخ روشن و کوتاه است.
## خلاصه
این گفت‌وگو یک پرسش و پاسخ داشت.
"""

    def test_requires_roles_and_summary(self):
        with self.assertRaises(ValueError):
            normalize_dialogue_markup("# عنوان\n## خلاصه\nمتن")
        with self.assertRaises(ValueError):
            normalize_dialogue_markup("# عنوان\nمجری: متن")

    def test_renders_requested_fonts_and_roles(self):
        content = render_dialogue_docx(self.MARKUP)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "dialogue.docx"
            target.write_bytes(content.getvalue())
            document = Document(target)

        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        self.assertIn("مجری: پرسش برنامه چیست؟", text)
        self.assertIn("کارشناس: پاسخ روشن و کوتاه است.", text)
        self.assertIn("خلاصه", text)
        self.assertEqual(document.styles["Normal"].font.name, "B Nazanin")
        self.assertEqual(document.styles["Title"].font.name, "B Titr")

    def test_renders_usage_line_at_top(self):
        content = render_dialogue_docx(
            self.MARKUP,
            usage_line="مصرف GLM: هزینه $0.001234",
        )
        document = Document(content)
        self.assertEqual(document.paragraphs[0].text, "مصرف GLM: هزینه $0.001234")


if __name__ == "__main__":
    unittest.main()
