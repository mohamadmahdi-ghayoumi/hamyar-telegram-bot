"""Local, lossless pagination of saved command answers into PNGs and vector PDF."""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import struct
import subprocess
import tempfile
from pathlib import Path

from hamyar_bot.documents.mindmap import _browser_path

VERSION = "summary-pages-3-fixed-rtl"
WIDTH, HEIGHT = 1600, 2200
DOCUMENT_TITLES = {
    "summarize": "خلاصه پرونده",
    "analyze": "تحلیل پرونده",
    "suggest_ershad": "پیشنهاد ارشادی",
}


def summary_html(text, command_name="summarize"):
    """Keep every source character; styling and page breaks are local only."""
    if not text.strip():
        raise ValueError("Empty summary")
    lines = []
    for line in text.splitlines(keepends=True):
        heading = re.match(r"^\s*(?:#{1,6}\s|\*\*|[0-9۰-۹٠-٩]+[.)]\s)", line)
        css = "heading" if heading and len(line) < 180 else "paragraph"
        if not line.strip():
            css = "blank"
        lines.append(f'<p class="{css}">{html.escape(line)}</p>')
    title = json.dumps(DOCUMENT_TITLES[command_name])
    return (r'''<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<style>
*{box-sizing:border-box}html,body{margin:0;padding:0;background:#eef3fa;color:#1e293b}
body{font-family:"B Nazanin",Tahoma,sans-serif}
.sheet{width:1600px;height:2200px;padding:90px;display:grid;grid-template-rows:150px 1fr;
gap:30px;background:#f3f6fb;break-after:page;overflow:hidden}
.sheet:last-child{break-after:auto}
header{background:#172d4a;color:white;border-radius:28px;display:flex;align-items:center;
justify-content:center;font:700 52px/1.6 "B Titr","B Nazanin",sans-serif}
.content{min-height:0;background:white;border:2px solid #dfe7f1;border-radius:24px;padding:32px 42px}
.paragraph,.heading{margin:0 0 16px;font-size:42px;line-height:1.85;white-space:pre-wrap;
overflow-wrap:anywhere;direction:rtl;text-align:right;unicode-bidi:isolate}
.heading{font-family:"B Titr","B Nazanin",sans-serif;font-size:45px;color:#1d4e89;line-height:1.8}
.syntax{display:none}.blank{height:14px;margin:0;font-size:0;line-height:0}
#source{display:none}
@page{size:1600px 2200px;margin:0}
@media print{html,body{background:white}.sheet{print-color-adjust:exact;-webkit-print-color-adjust:exact}}
</style></head><body><div id="source">''' + "".join(lines) + r'''</div>
<script>
const source=document.getElementById('source');
const original=source.textContent;
let content;
function setText(node,text){
 node.replaceChildren();
 // Hide only Markdown delimiters and the structural line ending, not words.
 const parts=text.split(/(\*\*|__|`|^#{1,6}[ \t]*|\r?\n$)/g);
 parts.forEach((part,i)=>{
  if(i%2){const marker=document.createElement('span');marker.className='syntax';
   marker.textContent=part;node.append(marker);}
  else node.append(document.createTextNode(part));
 });
}
function newPage(){
 const page=document.createElement('article');page.className='sheet';
 const header=document.createElement('header');header.textContent=''' + title + r''';
 content=document.createElement('div');content.className='content';
 page.append(header,content);document.body.append(page);
}
function fits(){return content.scrollHeight<=content.clientHeight+1;}
newPage();
for(const node of Array.from(source.children)){
 let remaining=node.textContent;
 while(remaining.length){
  const part=node.cloneNode(false);setText(part,remaining);content.append(part);
  if(fits())break;
  part.remove();
  // Keep a paragraph together when it fits on the next page.
  if(content.children.length){
   newPage();content.append(part);
   if(fits())break;
   part.remove();
  }
  const tokens=remaining.match(/\S+\s*|\s+/gu)||[];
  content.append(part);
  let lo=0,hi=tokens.length;
  while(lo<hi){
   const mid=Math.ceil((lo+hi)/2);setText(part,tokens.slice(0,mid).join(''));
   if(fits())lo=mid;else hi=mid-1;
  }
  if(!lo){
   // Also handle a single unusually long word without losing a character.
   const chars=Array.from(tokens[0]);let left=0,right=chars.length;
   while(left<right){const mid=Math.ceil((left+right)/2);setText(part,chars.slice(0,mid).join(''));
    if(fits())left=mid;else right=mid-1;}
   if(!left)throw Error('Unrenderable summary');
   setText(part,chars.slice(0,left).join(''));
  }else setText(part,tokens.slice(0,lo).join(''));
  remaining=remaining.slice(part.textContent.length);
  if(remaining.length)newPage();
 }
}
const pages=Array.from(document.querySelectorAll('.sheet'));
const actual=Array.from(document.querySelectorAll('.content p')).map(p=>p.textContent).join('');
document.body.dataset.preserved=String(actual===original);
document.body.dataset.pages=pages.length;
if(pages.some(p=>p.querySelector('.content').scrollHeight>p.querySelector('.content').clientHeight+1))
 document.body.dataset.preserved='false';
source.remove();
const selected=new URLSearchParams(location.search).get('page');
if(selected!==null)pages.forEach((p,i)=>{if(i!==Number(selected))p.style.display='none';});
</script></body></html>''')


def render_summary_documents(text, *, cache_scope, command_name="summarize", include_images=True):
    """Return (page PNG bytes, selectable-text PDF bytes), with no AI calls."""
    if command_name not in DOCUMENT_TITLES:
        raise ValueError("Unsupported document command")
    # Retain existing summary files; isolate the other commands' titles and files.
    version = VERSION if command_name == "summarize" else VERSION + '\0' + command_name
    digest = hashlib.sha256((version + '\0' + str(cache_scope) + '\0' + text).encode()).hexdigest()
    default = Path(tempfile.gettempdir()) / 'hadi-result-diagrams'
    cache = Path(os.getenv('RESULT_DIAGRAM_CACHE_DIR', str(default))) / 'summary-pages'
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest = cache / (digest + '.json')
    cached_pdf = cache / (digest + '.pdf')
    if not include_images and cached_pdf.is_file():
        return [], cached_pdf.read_bytes()
    if manifest.is_file():
        count = json.loads(manifest.read_text(encoding='utf-8'))['pages']
        return ([ (cache / f'{digest}-{i}.png').read_bytes() for i in range(count)],
                (cache / f'{digest}.pdf').read_bytes())
    with tempfile.TemporaryDirectory(prefix='hadi-summary-') as directory:
        work = Path(directory)
        source = work / 'summary.html'
        source.write_text(summary_html(text, command_name), encoding='utf-8')
        common = [_browser_path(), '--headless=new', '--disable-gpu', '--hide-scrollbars',
                  '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
                  '--disable-dev-shm-usage', '--force-device-scale-factor=1',
                  '--virtual-time-budget=900', f'--window-size={WIDTH},{HEIGHT}']
        if os.getenv('MINDMAP_BROWSER_NO_SANDBOX', '').lower() in {'1', 'true', 'yes'}:
            common.append('--no-sandbox')
        invocation = 0

        def run(arguments, query=''):
            nonlocal invocation
            invocation += 1
            completed = subprocess.run(
                common + [f'--user-data-dir={work / ("profile-" + str(invocation))}']
                + arguments + [source.as_uri() + query], capture_output=True,
                text=True, encoding='utf-8', errors='replace', timeout=60,
                creationflags=0x08000000 if os.name == 'nt' else 0,
            )
            if completed.returncode:
                raise RuntimeError('Summary browser failed: ' + completed.stderr[-400:])
            return completed.stdout

        dom = run(['--dump-dom'])
        match = re.search(r'data-pages="(\d+)"', dom)
        if not match or 'data-preserved="true"' not in dom:
            raise RuntimeError('Summary pagination did not preserve all text')
        count = int(match.group(1))
        images = []
        for index in range(count if include_images else 0):
            output = work / f'page-{index}.png'
            run([f'--screenshot={output}'], f'?page={index}')
            data = output.read_bytes()
            if data[:8] != b'\x89PNG\r\n\x1a\n' or struct.unpack('>II', data[16:24]) != (WIDTH, HEIGHT):
                raise RuntimeError('Incomplete summary page PNG')
            images.append(data)
        output = work / 'summary.pdf'
        run([f'--print-to-pdf={output}', '--no-pdf-header-footer'])
        pdf = output.read_bytes()
        if not pdf.startswith(b'%PDF-'):
            raise RuntimeError('Invalid summary PDF')

        def store(filename, data):
            with tempfile.NamedTemporaryFile(dir=cache, suffix='.tmp', delete=False) as staged:
                staged.write(data)
                path = Path(staged.name)
            try:
                os.replace(path, cache / filename)
            finally:
                path.unlink(missing_ok=True)

        for index, data in enumerate(images):
            store(f'{digest}-{index}.png', data)
        store(f'{digest}.pdf', pdf)
        if include_images:
            store(manifest.name, json.dumps({'pages': count}).encode())
        return images, pdf
