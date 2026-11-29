"""Build the board charter (docs/charter/이사회-규정.txt) as a PDF for the official site.

The PDF is published but not linked from any page of the official site: it sits under a random folder name, so only someone who has
the address (the console footer links to it) opens it. The repository is public, so the file is visible there too, and a file that was
published stays in the commit history. Run again after the text changes:  .venv/bin/python tools/build_charter_pdf.py
"""
import html
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "charter" / "이사회-규정.txt"
FOLDER = "r/9afb18aacb0f"  # the random part of the address; change it (and footerLinks.ts) to move the file
OUTPUT = ROOT / "apps" / "site" / "public" / FOLDER / "board-charter.pdf"
LOGO = ROOT / "apps" / "site" / "public" / "inazina-logo.svg"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
HANG = re.compile(r"^[①-⑳㉑-㉟]")
HO = re.compile(r"^\d{1,2}\.\s")
MOK = re.compile(r"^[가-힣]\.\s")

CSS = """
@page { size: A4; margin: 22mm 20mm 24mm; @bottom-center { content: counter(page) " / " counter(pages); font: 9pt 'Apple SD Gothic Neo', sans-serif; color: #777; } }
@page cover { margin: 0; @bottom-center { content: none; } }
.cover { page: cover; height: 297mm; box-sizing: border-box; padding: 0 22mm; overflow: hidden; display: flex; flex-direction: column; justify-content: center; align-items: center; text-align: center; }
.cover .logo { width: 82mm; margin-bottom: 30mm; }
.cover .logo svg { width: 100%; height: auto; display: block; }
.cover h1 { font-size: 30pt; margin: 0 0 6mm; letter-spacing: .06em; font-weight: 700; }
.cover .en { font-size: 12pt; letter-spacing: .22em; text-transform: uppercase; color: #555; margin: 0 0 22mm; }
.cover .rule { width: 18mm; height: 1.2mm; background: #1f3fff; margin: 0 0 14mm; }
.cover .when { font-size: 11.5pt; color: #333; margin: 0; }
.cover .org { position: absolute; bottom: 24mm; left: 0; right: 0; font-size: 10.5pt; letter-spacing: .3em; color: #666; }
body { margin: 0; font: 10.5pt/1.75 'Apple SD Gothic Neo', 'Noto Sans KR', sans-serif; color: #111; }
h1.main { text-align: center; font-size: 20pt; margin: 0 0 6pt; letter-spacing: .02em; }
.date { text-align: right; color: #555; margin: 0 0 18pt; }
h2 { text-align: center; font-size: 13pt; margin: 22pt 0 8pt; }
h3 { font-size: 10.5pt; margin: 14pt 0 3pt; break-after: avoid; }
p { margin: 3pt 0; }
p.hang { padding-left: 1.5em; text-indent: -1.5em; }
p.ho { margin-left: 1.5em; padding-left: 1.4em; text-indent: -1.4em; }
p.mok { margin-left: 3.2em; padding-left: 1.4em; text-indent: -1.4em; }
"""


def render(text):
    out, title, date = [], "", ""
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("# "):
            title = line[2:]
        elif line.startswith("시행일"):
            date = line
        elif line.startswith("## "):
            out.append(f"<h2>{html.escape(line[3:])}</h2>")
        elif line.startswith("### "):
            out.append(f"<h3>{html.escape(line[4:])}</h3>")
        else:
            cls = "hang" if HANG.match(line) else "ho" if HO.match(line) else "mok" if MOK.match(line) else ""
            out.append(f"<p{' class=' + cls if cls else ''}>{html.escape(line)}</p>")
    logo = re.sub(r"^<\?xml[^>]*>\s*", "", LOGO.read_text(encoding="utf-8"))
    cover = (f'<section class="cover"><div class="logo">{logo}</div><h1>{html.escape(title.replace("INAZINA ", "", 1))}</h1>'
             f'<p class="en">Board of Directors Charter</p><div class="rule"></div><p class="when">{html.escape(date)}</p><p class="org">INAZINA</p></section>')
    return title, cover + f'<h1 class="main">{html.escape(title)}</h1><p class="date">{html.escape(date)}</p>' + "\n".join(out)


def main():
    title, body = render(SOURCE.read_text(encoding="utf-8"))
    document = f'<!doctype html><html lang="ko"><head><meta charset="utf-8"><title>{html.escape(title)}</title><style>{CSS}</style></head><body>{body}</body></html>'
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        page = Path(folder) / "charter.html"
        page.write_text(document, encoding="utf-8")
        subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--no-pdf-header-footer", f"--user-data-dir={folder}/profile",
                        f"--print-to-pdf={OUTPUT}", page.as_uri()], check=True, capture_output=True, timeout=90)
    print(OUTPUT.relative_to(ROOT), OUTPUT.stat().st_size, "bytes")


if __name__ == "__main__":
    sys.exit(main())
