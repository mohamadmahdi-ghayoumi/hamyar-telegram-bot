"""Build RTL Persian Word documents from edited voice conversations."""

from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt


ROLE_RE = re.compile(r"^(مجری|کارشناس|نامشخص)\s*[‌\s]*[:：]\s*(.*)$")


def normalize_dialogue_markup(text: str) -> str:
    """Remove model wrappers and require a minimally useful transcript."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:markdown|md|text)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        raise ValueError("Empty dialogue document")
    if not re.search(r"^(?:مجری|کارشناس|نامشخص)\s*[‌\s]*[:：]", cleaned, re.MULTILINE):
        raise ValueError("Dialogue document has no speaker labels")
    if "## خلاصه" not in cleaned:
        raise ValueError("Dialogue document has no summary section")
    return cleaned


def _set_run_font(run, name: str, size: float, *, bold: bool | None = None) -> None:
    run.font.name = name
    run.font.size = Pt(size)
    if bold is not None:
        run.bold = bold
    r_pr = run._element.get_or_add_rPr()
    r_fonts = r_pr.rFonts
    if r_fonts is None:
        r_fonts = OxmlElement("w:rFonts")
        r_pr.insert(0, r_fonts)
    for attribute in ("ascii", "hAnsi", "eastAsia", "cs"):
        r_fonts.set(qn(f"w:{attribute}"), name)
    if r_pr.find(qn("w:rtl")) is None:
        r_pr.append(OxmlElement("w:rtl"))


def _set_paragraph_rtl(paragraph, *, center: bool = False) -> None:
    p_pr = paragraph._element.get_or_add_pPr()
    if p_pr.find(qn("w:bidi")) is None:
        p_pr.append(OxmlElement("w:bidi"))
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER if center else WD_ALIGN_PARAGRAPH.RIGHT


def _set_style_font(style, name: str, size: float, *, bold: bool = False) -> None:
    style.font.name = name
    style.font.size = Pt(size)
    style.font.bold = bold
    r_pr = style.element.get_or_add_rPr()
    r_fonts = r_pr.rFonts
    if r_fonts is None:
        r_fonts = OxmlElement("w:rFonts")
        r_pr.insert(0, r_fonts)
    for attribute in ("ascii", "hAnsi", "eastAsia", "cs"):
        r_fonts.set(qn(f"w:{attribute}"), name)


def _configure_document(document: Document) -> None:
    section = document.sections[0]
    section.page_width = Cm(21)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(2)
    section.bottom_margin = Cm(2)
    section.left_margin = Cm(2)
    section.right_margin = Cm(2)

    _set_style_font(document.styles["Normal"], "B Nazanin", 14)
    normal = document.styles["Normal"].paragraph_format
    normal.line_spacing = 1.25
    normal.space_after = Pt(6)

    _set_style_font(document.styles["Title"], "B Titr", 20, bold=True)
    _set_style_font(document.styles["Subtitle"], "B Nazanin", 13)
    _set_style_font(document.styles["Heading 1"], "B Titr", 16, bold=True)


def _add_body_paragraph(document: Document, text: str) -> None:
    paragraph = document.add_paragraph()
    _set_paragraph_rtl(paragraph)
    match = ROLE_RE.match(text)
    if match:
        role, content = match.groups()
        label = paragraph.add_run(f"{role}: ")
        _set_run_font(label, "B Titr", 12.5, bold=True)
        body = paragraph.add_run(content.strip())
        _set_run_font(body, "B Nazanin", 14)
    else:
        body = paragraph.add_run(text)
        _set_run_font(body, "B Nazanin", 14)


def render_dialogue_docx(markup: str, *, usage_line: str | None = None) -> BytesIO:
    """Render the model's constrained Markdown-like response as a DOCX."""
    text = normalize_dialogue_markup(markup)
    document = Document()
    _configure_document(document)

    if usage_line:
        usage_paragraph = document.add_paragraph()
        _set_paragraph_rtl(usage_paragraph, center=True)
        usage_run = usage_paragraph.add_run(usage_line)
        _set_run_font(usage_run, "B Nazanin", 11, bold=True)

    title_seen = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("# ") and not title_seen:
            paragraph = document.add_paragraph(style="Title")
            _set_paragraph_rtl(paragraph, center=True)
            run = paragraph.add_run(line[2:].strip())
            _set_run_font(run, "B Titr", 20, bold=True)
            title_seen = True
        elif line.startswith("### "):
            paragraph = document.add_paragraph()
            _set_paragraph_rtl(paragraph)
            run = paragraph.add_run(line[4:].strip())
            _set_run_font(run, "B Titr", 14, bold=True)
        elif line.startswith("## "):
            paragraph = document.add_paragraph(style="Heading 1")
            _set_paragraph_rtl(paragraph)
            run = paragraph.add_run(line[3:].strip())
            _set_run_font(run, "B Titr", 16, bold=True)
        elif line.startswith("زیرعنوان: "):
            paragraph = document.add_paragraph(style="Subtitle")
            _set_paragraph_rtl(paragraph, center=True)
            run = paragraph.add_run(line.removeprefix("زیرعنوان: ").strip())
            _set_run_font(run, "B Nazanin", 13)
        else:
            _add_body_paragraph(document, line)

    buffer = BytesIO()
    document.save(buffer)
    buffer.seek(0)
    buffer.name = "گفتگوی_ویرایش_شده.docx"
    return buffer


def restyle_reference_docx(source: str | Path, destination: str | Path) -> Path:
    """Apply the requested B Titr/B Nazanin typography to an existing DOCX."""
    document = Document(str(source))
    heading_styles = {"Title", "Heading 1", "Transcript Title", "Transcript Heading", "Transcript Caption"}
    for style in document.styles:
        if style.name in heading_styles:
            _set_style_font(style, "B Titr", 16 if "Title" not in style.name else 20, bold=True)
        elif style.type == 1:
            _set_style_font(style, "B Nazanin", 14)

    for paragraph in document.paragraphs:
        _set_paragraph_rtl(paragraph, center=paragraph.style.name in {"Title", "Subtitle", "Transcript Title", "Transcript Subtitle"})
        is_heading = paragraph.style.name in heading_styles
        for run in paragraph.runs:
            _set_run_font(run, "B Titr" if is_heading else "B Nazanin", 16 if is_heading else 14, bold=True if is_heading else run.bold)
        match = ROLE_RE.match(paragraph.text.strip())
        if match:
            # Rebuild only dialogue paragraphs so the role label is visibly distinct.
            role, content = match.groups()
            paragraph.clear()
            label = paragraph.add_run(f"{role}: ")
            _set_run_font(label, "B Titr", 12.5, bold=True)
            body = paragraph.add_run(content.strip())
            _set_run_font(body, "B Nazanin", 14)

    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    document.save(target)
    return target
