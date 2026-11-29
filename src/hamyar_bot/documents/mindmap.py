"""Render the extracted Persian profile as one readable network-style PNG."""

from __future__ import annotations

import html
import hashlib
import json
import os
import shutil
import struct
import subprocess
import tempfile
import re
from pathlib import Path


CANVAS_WIDTH = 3600
CANVAS_HEIGHT = 3500
INPUT_FILE = Path("summary_mind_map.json")


GROUPS = {
    "identity": (
        "مشخصات فردی",
        [
            ("آدرس منزل و موبایل", "address"),
            ("مدرک، رشته و دانشگاه", "education"),
            ("شغل و محل کار", "job"),
            ("سن و اصالت", "age"),
            ("مهارت‌ها", "skills"),
            ("شبکه‌های اجتماعی", "social_networks"),
        ],
    ),
    "personality": (
        "ویژگی‌های شخصیتی",
        [
            ("ویژگی‌های مثبت", "positive_traits"),
            ("ویژگی‌های منفی", "negative_traits"),
            ("نشانه‌های روان‌شناختی", "mental_disorders"),
        ],
    ),
    "interests": (
        "علاقه‌مندی‌ها",
        [("علاقه‌مندی‌ها", "favorites")],
    ),
    "family": (
        "خانواده",
        [
            ("همسر و ارتباط با بهائیت", "spouse_specification"),
            ("فرزندان و ارتباط با بهائیت", "children_specification"),
            ("خانواده فرد و ارتباط با بهائیت", "his_family"),
            ("خانواده همسر و ارتباط با بهائیت", "spouse_family"),
        ],
    ),
    "connections": (
        "ارتباطات",
        [
            ("مبلغ", "advertiser"),
            ("دوستان فرد", "friends_mobtadi"),
            ("دوستان بهایی", "friends_bahai"),
        ],
    ),
    "beliefs": (
        "دیدگاه‌ها و اعتقادات",
        [
            ("دیدگاه‌های مثبت درباره بهائیت", "positive_bahai"),
            ("دیدگاه‌های منفی درباره بهائیت", "negative_bahai"),
            ("نوع و میزان ارتباط", "relation_bahai"),
            ("دیدگاه‌های اسلامی", "view_islam"),
        ],
    ),
}

LEFT_GROUPS = ("identity", "personality", "interests")
RIGHT_GROUPS = ("family", "connections", "beliefs")
PAGES = [("نقشه ذهنی پرونده", list(LEFT_GROUPS + RIGHT_GROUPS))]


def _browser_path() -> str:
    configured = os.getenv("MINDMAP_BROWSER_PATH", "").strip()
    candidates = [
        configured,
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
        shutil.which("google-chrome") or "",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise RuntimeError(
        "مرورگر Chrome/Edge برای ساخت نقشه ذهنی پیدا نشد. "
        "مسیر آن را در MINDMAP_BROWSER_PATH تنظیم کنید."
    )


def _clean_value(value, *, truncate=True) -> str:
    if value is None:
        return "اطلاعات مشخص نیست"
    if isinstance(value, dict):
        value = "، ".join(str(item) for item in value.values())
    elif isinstance(value, list):
        value = "، ".join(str(item) for item in value)
    value = " ".join(str(value).split()).strip() or "اطلاعات مشخص نیست"
    if truncate and len(value) > 260:
        value = value[:257].rstrip() + "…"
    return value


def _detail_font_size(text: str) -> int:
    if len(text) > 190:
        return 26
    if len(text) > 120:
        return 28
    if len(text) > 70:
        return 30
    return 34


def _build_html(data: dict, page_title: str, group_keys: list[str], *, truncate_details=True) -> str:
    left_sections = []
    right_sections = []
    for group_key in group_keys:
        group_title, children = GROUPS[group_key]
        side = "left" if group_key in LEFT_GROUPS else "right"
        items = []
        for label, key in children:
            detail = _clean_value(data.get(key), truncate=truncate_details)
            detail_html = (
                f'<div class="detail" style="font-size:{_detail_font_size(detail)}px">'
                f'{html.escape(detail)}</div>'
            )
            label_html = f'<div class="label">{html.escape(label)}</div>'
            content = detail_html + label_html if side == "left" else label_html + detail_html
            items.append(
                '<div class="item">'
                f'{content}'
                '</div>'
            )
        heading = f'<h2>{html.escape(group_title)}</h2>'
        item_list = f'<div class="items">{"".join(items)}</div>'
        branch = (
            f'<section class="branch {side}">'
            + (item_list + heading if side == "left" else heading + item_list)
            + '</section>'
        )
        (left_sections if side == "left" else right_sections).append(branch)

    person_name = _clean_value(data.get("name"))
    return f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; width: {CANVAS_WIDTH}px; height: {CANVAS_HEIGHT}px;
    overflow: hidden; background: #fff;
    font-family: "B Nazanin", Tahoma, Arial, "DejaVu Sans", sans-serif;
    color: #172033;
  }}
  .page {{ width: 100%; height: 100%; padding: 65px 55px; position: relative; }}
  .network {{
    position: relative; display: grid;
    grid-template-columns: minmax(0, 1fr) 320px minmax(0, 1fr);
    gap: 60px; direction: ltr; align-items: center; min-height: 100%;
  }}
  .connections {{
    position: absolute; inset: 0; width: 100%; height: 100%;
    pointer-events: none; z-index: 0; overflow: visible;
  }}
  .root, h2, .label, .detail {{ position: relative; z-index: 1; }}
  .root, h2, .label {{ font-family: "B Titr", "B Nazanin", Tahoma, sans-serif; }}
  .root {{
    min-height: 200px; display: flex; align-items: center; justify-content: center;
    padding: 26px; background: #b7e3f3; border: 4px solid #31596a;
    border-radius: 22px; text-align: center; direction: rtl;
    font-size: 39px; line-height: 1.5; font-weight: 700;
    overflow-wrap: anywhere;
  }}
  .column {{ display: flex; flex-direction: column; gap: 65px; min-width: 0; }}
  .branch {{
    display: grid; grid-template-columns: minmax(0, 1fr) 270px;
    gap: 30px; align-items: center; min-width: 0;
  }}
  .branch.right {{ grid-template-columns: 270px minmax(0, 1fr); }}
  h2 {{
    width: 100%; margin: 0; padding: 25px 18px;
    font-size: 35px; line-height: 1.45; text-align: center; direction: rtl;
    background: #9ce692; border: 3px solid #315c39; border-radius: 21px;
    overflow-wrap: anywhere;
  }}
  .items {{ display: flex; flex-direction: column; gap: 13px; min-width: 0; }}
  .item {{
    min-height: 235px; display: grid;
    grid-template-columns: minmax(0, 1fr) 300px;
    gap: 17px; direction: ltr;
  }}
  .right .item {{ grid-template-columns: 300px minmax(0, 1fr); }}
  .label, .detail {{
    display: flex; align-items: center; justify-content: flex-start;
    text-align: right; direction: rtl; unicode-bidi: isolate;
    border: 3px solid #45515c; overflow-wrap: anywhere;
  }}
  .label {{
    padding: 16px 18px; background: #f4aebb;
    align-self: center; min-height: 100px;
    justify-content: center; text-align: center;
    border-radius: 21px; font-size: 33px; line-height: 1.5; font-weight: 700;
  }}
  .detail {{
    padding: 20px 25px; background: #fffde3; border-radius: 21px;
    line-height: 1.5; font-weight: 500;
  }}
  footer {{
    position: absolute; left: 55px; bottom: 22px; font-size: 23px; color: #677485;
  }}
</style>
</head>
<body>
  <div class="page">
    <div class="network">
      <svg class="connections" aria-hidden="true"></svg>
      <div class="column left-column">{''.join(left_sections)}</div>
      <div class="root">{html.escape(person_name)}</div>
      <div class="column right-column">{''.join(right_sections)}</div>
    </div>
    <footer>{html.escape(page_title)}</footer>
  </div>
  <script>
    (() => {{
      const tree = document.querySelector('.network');
      const svg = document.querySelector('.connections');
      const origin = tree.getBoundingClientRect();
      const point = (el, side) => {{
        const r = el.getBoundingClientRect();
        return {{ x: (side === 'left' ? r.left : r.right) - origin.left,
                 y: r.top + r.height / 2 - origin.top }};
      }};
      const path = (d) => {{
        const line = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        line.setAttribute('d', d);
        line.setAttribute('fill', 'none');
        line.setAttribute('stroke', '#38444e');
        line.setAttribute('stroke-width', '4');
        line.setAttribute('stroke-linecap', 'round');
        svg.appendChild(line);
      }};
      const root = document.querySelector('.root');
      for (const branch of document.querySelectorAll('.branch')) {{
        const heading = branch.querySelector('h2');
        const left = branch.classList.contains('left');
        const rootPoint = point(root, left ? 'left' : 'right');
        const headingPoint = point(heading, left ? 'right' : 'left');
        path(`M ${{rootPoint.x}} ${{rootPoint.y}} L ${{headingPoint.x}} ${{headingPoint.y}}`);
        const headingOuter = point(heading, left ? 'left' : 'right');
        for (const item of branch.querySelectorAll('.item')) {{
          const label = item.querySelector('.label');
          const detail = item.querySelector('.detail');
          const labelInner = point(label, left ? 'right' : 'left');
          const labelOuter = point(label, left ? 'left' : 'right');
          const detailInner = point(detail, left ? 'right' : 'left');
          path(`M ${{headingOuter.x}} ${{headingOuter.y}} L ${{labelInner.x}} ${{labelInner.y}}`);
          path(`M ${{labelOuter.x}} ${{labelOuter.y}} L ${{detailInner.x}} ${{detailInner.y}}`);
        }}
      }}
    }})();
  </script>
</body>
</html>"""


def _render_page(
    browser: str,
    data: dict,
    page_number: int,
    title: str,
    groups: list[str],
) -> Path:
    html_file = Path(f"mind_map_{page_number}.html")
    output_file = Path(f"mind_map_{page_number}.png")
    html_file.write_text(_build_html(data, title, groups), encoding="utf-8")

    # A separate temporary browser profile per page prevents Edge/Chrome from
    # reusing a previous headless window and carrying its scroll position.
    profile_dir = Path(f"mindmap_browser_profile_{page_number}").resolve()
    command = [
        browser,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        f"--user-data-dir={profile_dir}",
        f"--window-size={CANVAS_WIDTH},{CANVAS_HEIGHT}",
        "--force-device-scale-factor=1",
        "--virtual-time-budget=900",
        f"--screenshot={output_file.resolve()}",
        html_file.resolve().as_uri(),
    ]
    if os.getenv("MINDMAP_BROWSER_NO_SANDBOX", "").strip().lower() in {"1", "true", "yes"}:
        # Docker's default namespace policy blocks Chromium's own sandbox.
        # Enable this only inside the dedicated non-root bot container.
        command.insert(2, "--no-sandbox")
    creation_flags = 0x08000000 if os.name == "nt" else 0
    completed = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        timeout=45,
        creationflags=creation_flags,
    )
    if completed.returncode != 0 or not output_file.exists():
        error = (completed.stderr or completed.stdout or "unknown browser error")[-800:]
        raise RuntimeError(f"ساخت صفحه {page_number} نقشه ذهنی شکست خورد: {error}")

    with output_file.open("rb") as image_file:
        header = image_file.read(24)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        raise RuntimeError(f"صفحه {page_number} یک فایل PNG معتبر نیست.")
    width, height = struct.unpack(">II", header[16:24])
    if (width, height) != (CANVAS_WIDTH, CANVAS_HEIGHT):
        raise RuntimeError(
            f"ابعاد صفحه {page_number} ناقص است: {width}x{height}؛ "
            f"ابعاد مورد انتظار {CANVAS_WIDTH}x{CANVAS_HEIGHT} است."
        )
    html_file.unlink(missing_ok=True)
    return output_file


def create_mind_map() -> None:
    with INPUT_FILE.open("r", encoding="utf-8") as file:
        data = json.load(file)

    browser = _browser_path()
    for page_number, (title, groups) in enumerate(PAGES, start=1):
        _render_page(browser, data, page_number, title, groups)
    INPUT_FILE.unlink(missing_ok=True)


def render_mind_map_pdf(data: dict, *, cache_scope) -> bytes:
    """Print the actual branching diagram as vectors and selectable text, not a PNG."""
    digest = hashlib.sha256(("mindmap-vector-pdf-2-compact-labels\0" + str(cache_scope) + '\0' +
                             json.dumps(data, ensure_ascii=False, sort_keys=True)).encode('utf-8')).hexdigest()
    default = Path(tempfile.gettempdir()) / 'hadi-result-diagrams'
    cache = Path(os.getenv('RESULT_DIAGRAM_CACHE_DIR', str(default))) / 'mindmap-pdf'
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    cached = cache / (digest + '.pdf')
    if cached.is_file():
        return cached.read_bytes()
    with tempfile.TemporaryDirectory(prefix='hadi-mindmap-pdf-') as directory:
        work = Path(directory)
        source, output = work / 'map.html', work / 'map.pdf'
        page = _build_html(data, *PAGES[0], truncate_details=False)
        # Let long branches grow; the PDF page is measured to fit the entire map.
        page = page.replace('</style>', '''
html,body {height:auto;overflow:visible;}
.page {height:auto;min-height:3500px;}
.network {min-height:3370px;}
footer {display:none;}
@media print {* {print-color-adjust:exact;-webkit-print-color-adjust:exact;}}
</style>''')
        page = page.replace('</body>', '''<script>
document.body.dataset.height=Math.ceil(document.querySelector('.page').getBoundingClientRect().height);
</script></body>''')
        source.write_text(page, encoding='utf-8')
        common = [_browser_path(), '--headless=new', '--disable-gpu', '--hide-scrollbars',
                  '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
                  '--disable-dev-shm-usage', '--force-device-scale-factor=1',
                  '--virtual-time-budget=900', f'--window-size={CANVAS_WIDTH},{CANVAS_HEIGHT}']
        if os.getenv('MINDMAP_BROWSER_NO_SANDBOX', '').strip().lower() in {'1', 'true', 'yes'}:
            common.append('--no-sandbox')

        def run(arguments, profile):
            completed = subprocess.run(
                common + [f'--user-data-dir={work / profile}'] + arguments + [source.as_uri()],
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60,
                creationflags=0x08000000 if os.name == 'nt' else 0,
            )
            if completed.returncode:
                raise RuntimeError('Mind-map PDF browser failed: ' + completed.stderr[-400:])
            return completed.stdout

        dom = run(['--dump-dom'], 'measure')
        match = re.search(r'data-height="(\d+)"', dom)
        if not match:
            raise RuntimeError('Could not measure mind-map PDF')
        height = max(CANVAS_HEIGHT, int(match.group(1))) + 8
        page = page.replace('</style>', f'@page {{size:{CANVAS_WIDTH}px {height}px;margin:0;}}</style>')
        source.write_text(page, encoding='utf-8')
        run([f'--print-to-pdf={output}', '--no-pdf-header-footer'], 'print')
        pdf = output.read_bytes()
        if not pdf.startswith(b'%PDF-') or b'/ToUnicode' not in pdf:
            raise RuntimeError('Mind-map PDF is missing selectable text')
        with tempfile.NamedTemporaryFile(dir=cache, suffix='.tmp', delete=False) as staged:
            staged.write(pdf)
            path = Path(staged.name)
        try:
            os.replace(path, cached)
        finally:
            path.unlink(missing_ok=True)
        return pdf


if __name__ == "__main__":
    create_mind_map()
