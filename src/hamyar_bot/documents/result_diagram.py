"""Render the existing command answer locally as a Persian branching diagram."""

from __future__ import annotations

import hashlib
import html
import os
import re
import struct
import subprocess
import tempfile
from pathlib import Path

from hamyar_bot.documents.mindmap import _browser_path


WIDTH = 2400
LAYOUT_VERSION = "8-fixed-rtl"
TITLES = {
    "analyze": "نمودار تحلیل پرونده",
    "suggest_ershad": "نمودار پیشنهاد ارشادی",
    "summarize": "نمودار خلاصه پرونده",
}
COLORS = ("#2563eb", "#0d9488", "#7c3aed", "#d97706", "#db2777", "#0891b2")


def _plain(text):
    return re.sub(r"\*\*|__|`", "", text).strip()


def answer_sections(text):
    """Retain the answer's own headings and words; never infer new findings."""
    sections = []
    title, items = "نکات پاسخ", []

    def flush():
        if items or title != "نکات پاسخ":
            sections.append((title, list(items)))
            items.clear()

    for raw in text.splitlines():
        line = raw.strip()
        if not line or re.fullmatch(r"[-_*ـ\s]{3,}", line):
            continue
        numbered = re.match(r"^[0-9۰-۹٠-٩]+[.)،\-\u2013]\s+(.+)$", line)
        markdown = re.match(r"^#{1,6}\s+(.+)$", line)
        bold = re.fullmatch(r"\*\*(.+?)\*\*[:：]?", line)
        heading = markdown or bold
        if heading or (numbered and len(_plain(line)) <= 130):
            flush()
            title = _plain(heading.group(1) if heading else numbered.group(1)).rstrip(":：")
            continue
        content = _plain(re.sub(r"^(?:[•●▪◦]|[-*])\s+", "", line))
        # Split dense paragraphs at word boundaries, preserving every word.
        words, chunk = content.split(), []
        for word in words:
            if chunk and len(" ".join(chunk + [word])) > 330:
                items.append(" ".join(chunk))
                chunk = []
            chunk.append(word)
        if chunk:
            items.append(" ".join(chunk))
    flush()
    if not sections:
        raise ValueError("No answer text to diagram")
    cards = []
    for title, items in sections:
        for start in range(0, max(1, len(items)), 4):
            cards.append((title + (" · ادامه" if start else ""), items[start:start + 4]))
    return cards


def answer_outline(text):
    """Keep major headings, nested headings and body text in source order."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    md_headings = [re.match(r"^(#{1,6})\s+(.+)$", line) for line in lines]
    levels = [len(match.group(1)) for match in md_headings if match]
    document_title = ""
    title_line = None
    if levels and levels.count(1) == 1 and any(level > 1 for level in levels):
        title_line = next(i for i, match in enumerate(md_headings) if match and len(match.group(1)) == 1)
        document_title = _plain(md_headings[title_line].group(2))
        levels.remove(1)
    main_level = min(levels) if levels else None
    sections = []
    current = {"title": "نکات پاسخ", "blocks": []}

    def flush():
        if current["blocks"] or current["title"] != "نکات پاسخ":
            sections.append(current.copy())

    for index, line in enumerate(lines):
        if index == title_line or re.fullmatch(r"[-_*ـ\s]{3,}", line):
            continue
        markdown = md_headings[index]
        bold = re.fullmatch(r"\*\*(.+?)\*\*[:：]?", line)
        numbered = re.match(r"^[0-9۰-۹٠-٩]+[.)،\-–]\s+(.+)$", line)
        kind, title = None, None
        if markdown:
            title = _plain(markdown.group(2)).rstrip(":：")
            kind = "main" if len(markdown.group(1)) == main_level else "heading"
        elif bold:
            title = _plain(bold.group(1)).rstrip(":：")
            kind = "heading" if main_level is not None else "main"
        elif numbered and len(_plain(line)) <= 130:
            title = _plain(numbered.group(1)).rstrip(":：")
            kind = "heading" if main_level is not None else "main"
        if kind:
            title = re.sub(r"^[0-9۰-۹٠-٩]+[.)،\-–]\s+", "", title)
            if kind == "main":
                flush()
                current = {"title": title, "blocks": []}
            else:
                current["blocks"].append(("heading", title))
        else:
            content = _plain(re.sub(r"^(?:[•●▪◦]|[-*])\s+", "", line))
            current["blocks"].append(("text", content))
    flush()
    if not sections:
        raise ValueError("No answer text to diagram")
    return document_title, sections


def _fa_number(value):
    return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def diagram_html(text, command_name):
    document_title, sections = answer_outline(text)
    cards = []
    for index, section in enumerate(sections, 1):
        color = COLORS[(index - 1) % len(COLORS)]
        blocks, subindex = [], 0
        for kind, content in section["blocks"]:
            if kind == "heading":
                subindex += 1
                number = _fa_number(index) + "." + _fa_number(subindex)
                blocks.append(
                    f'<h3><span class="sub-number">{number}</span>'
                    f'{html.escape(content)}</h3>'
                )
            else:
                blocks.append(f'<div class="point"><span class="bullet">•</span><p>{html.escape(content)}</p></div>')
        number = _fa_number(index)
        cards.append(
            f'<section class="branch" style="--accent:{color}">'
            f'<div class="section-head"><span class="step-number">{number}</span>'
            '<div>'
            f'<h2>{html.escape(section["title"])}</h2></div></div>'
            f'<div class="section-body">{"".join(blocks)}</div></section>'
        )
        if index < len(sections):
            cards.append('<div class="next-section" aria-label="بخش بعدی">↓</div>')
    title = html.escape(TITLES[command_name])
    subtitle = f"<p>{html.escape(document_title)}</p>" if document_title else ""
    return f'''<!doctype html>
<html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<style>
* {{ box-sizing:border-box; }}
html,body {{ margin:0; width:{WIDTH}px; background:#f3f6fb; color:#1e293b;
font-family:"B Nazanin",Tahoma,"DejaVu Sans",Arial,sans-serif; }}
.page {{ padding:70px 150px 50px; }}
.network {{ position:relative; direction:rtl; padding-top:0; }}
.root {{ position:relative; z-index:1; margin:0 auto 32px; width:100%;
background:#172d4a; color:white; border-radius:32px; padding:38px 44px;
text-align:center; direction:rtl; box-shadow:0 12px 28px #172d4a18; }}
h1 {{ font-size:49px; line-height:1.6; margin:0; }}
h1, h2, h3, .root p, .step-number {{ font-family:"B Titr","B Nazanin",Tahoma,sans-serif; font-weight:700; }}
.root p {{ margin:12px 0 0; font-size:30px; line-height:1.8; color:#cbd5e1; }}
.branches {{ display:flex; flex-direction:column; }}
.branch {{ position:relative; z-index:1; direction:rtl; background:white;
border:2px solid #dfe7f1; border-radius:26px;
overflow:hidden; box-shadow:0 8px 24px #172d4a08; min-width:0; }}
.section-head {{ background:var(--accent); color:white; display:flex; align-items:center; gap:28px; padding:28px 36px; }}
.step-number {{ display:flex; align-items:center; justify-content:center; flex-shrink:0;
width:100px; height:100px; border:3px solid #ffffff90; border-radius:22px;
background:#ffffff20; font-size:54px; font-weight:bold; }}
h2 {{ font-size:40px; line-height:1.65; margin:0; overflow-wrap:anywhere; }}
.section-body {{ padding:16px 40px 30px; }}
h3 {{ display:flex; align-items:baseline; gap:18px; font-size:34px; line-height:1.8;
color:#172d4a; border-bottom:2px solid #dfe7f1; padding:20px 0 12px; margin:16px 0 8px; }}
.sub-number {{ font-size:26px; color:var(--accent); direction:ltr; white-space:nowrap; }}
.point {{ display:flex; gap:20px; font-size:31px; line-height:1.9; padding:12px 16px; margin-top:8px;
background:#f8fafc; border-radius:12px; overflow-wrap:anywhere; }}
.bullet {{ color:var(--accent); flex-shrink:0; font-weight:bold; }}
.point p {{ margin:0; min-width:0; white-space:pre-wrap; direction:rtl; text-align:right; unicode-bidi:isolate; }}
.next-section {{ text-align:center; color:#64748b; font-size:56px; height:82px; line-height:82px; }}
</style></head><body><main class="page">
<div class="network">
<div class="root"><h1>{title}</h1>{subtitle}</div>
<div class="branches">{''.join(cards)}</div></div>
</main><script>
document.body.dataset.height=Math.ceil(document.querySelector('.page').getBoundingClientRect().height);
</script></body></html>'''


def render_result_diagram(text, command_name, *, cache_scope):
    """Cache PNGs by exact answer and scope, without any external AI calls."""
    digest = hashlib.sha256(
        (LAYOUT_VERSION + "\0" + str(cache_scope) + "\0" + command_name + "\0" + text).encode("utf-8")
    ).hexdigest()
    default_cache = Path(tempfile.gettempdir()) / "hadi-result-diagrams"
    cache_dir = Path(os.getenv("RESULT_DIAGRAM_CACHE_DIR", str(default_cache)))
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cached = cache_dir / (digest + ".png")
    if cached.is_file():
        return cached.read_bytes()
    browser = _browser_path()
    with tempfile.TemporaryDirectory(prefix="hadi-diagram-") as directory:
        work = Path(directory)
        source, output = work / "diagram.html", work / "diagram.png"
        source.write_text(diagram_html(text, command_name), encoding="utf-8")
        common = [
            browser, "--headless=new", "--disable-gpu", "--hide-scrollbars",
            "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
            "--disable-dev-shm-usage", "--force-device-scale-factor=1",
            "--virtual-time-budget=900",
        ]
        if os.getenv("MINDMAP_BROWSER_NO_SANDBOX", "").lower() in {"1", "true", "yes"}:
            common.insert(2, "--no-sandbox")

        invocation = 0

        def run(arguments):
            nonlocal invocation
            invocation += 1
            completed = subprocess.run(
                common + [f"--user-data-dir={work / ('profile-' + str(invocation))}"]
                + arguments + [source.as_uri()], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=45,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
            if completed.returncode:
                raise RuntimeError("Diagram browser failed: " + completed.stderr[-400:])
            return completed.stdout

        measured = run([f"--window-size={WIDTH},1000", "--dump-dom"])
        match = re.search(r'data-height="(\d+)"', measured)
        if not match:
            raise RuntimeError("Could not measure diagram height")
        height = max(800, int(match.group(1)) + 8)
        if height > 24000:
            raise ValueError("Answer is too long for a single readable diagram")
        run([f"--window-size={WIDTH},{height}", f"--screenshot={output}"])
        data = output.read_bytes()
        if data[:8] != b"\x89PNG\r\n\x1a\n" or struct.unpack(">II", data[16:24]) != (WIDTH, height):
            raise RuntimeError("Incomplete diagram PNG")
        # Atomic replace keeps repeated/concurrent requests from reading partial images.
        with tempfile.NamedTemporaryFile(dir=cache_dir, suffix=".tmp", delete=False) as staged:
            staged.write(data)
            staged_path = Path(staged.name)
        try:
            os.replace(staged_path, cached)
        finally:
            staged_path.unlink(missing_ok=True)
        return data
