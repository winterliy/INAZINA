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
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
HANG = re.compile(r"^[①-⑳㉑-㉟]")
HO = re.compile(r"^\d{1,2}\.\s")
MOK = re.compile(r"^[가-힣]\.\s")

CSS = """
@page { size: A4; margin: 22mm 20mm 24mm; @bottom-center { content: counter(page) " / " counter(pages); font: 9pt 'Apple SD Gothic Neo', sans-serif; color: #777; } }
body { font: 10.5pt/1.75 'Apple SD Gothic Neo', 'Noto Sans KR', sans-serif; color: #111; }
h1 { text-align: center; font-size: 20pt; margin: 0 0 6pt; letter-spacing: .02em; }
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
    return title, f'<h1>{html.escape(title)}</h1><p class="date">{html.escape(date)}</p>' + "\n".join(out)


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
