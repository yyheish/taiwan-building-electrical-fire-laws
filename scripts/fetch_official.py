"""Refresh the official HTML pages, download attachments, and rebuild Markdown.

This connects to law.moj.gov.tw. Review git diff afterwards: a refresh can
change legal text, dates, attachment links and therefore every recorded hash.
"""
from __future__ import annotations

import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "sources" / "html"
CACHE_DIR = ROOT / ".cache" / "attachments"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TaiwanLawMarkdown/1.0"

from fetch_attachments import PCODES  # noqa: E402


def fetch_html() -> None:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    for pcode in PCODES:
        url = f"https://law.moj.gov.tw/LawClass/LawAll.aspx?pcode={pcode}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as response:
            data = response.read()
            status = getattr(response, "status", 200)
        if status != 200 or len(data) < 10000 or b"law-reg-content" not in data:
            raise RuntimeError(f"unexpected response for {pcode}: HTTP {status}, {len(data)} bytes")
        target = RAW_DIR / f"{pcode}.html"
        old = target.read_bytes() if target.exists() else None
        note = "same" if old == data else ("new" if old is None else "changed")
        target.write_bytes(data)
        print(f"{pcode}: {len(data)} bytes ({note})", flush=True)
        time.sleep(0.5)


def main() -> None:
    fetch_html()
    # Reuse the tested downloader against the repository's source snapshot.
    import fetch_attachments

    saved = sys.argv[:]
    try:
        sys.argv = [
            str(Path(__file__)),
            str(RAW_DIR),
            str(CACHE_DIR),
            str(ROOT / "sources" / "attachments_manifest.json"),
        ]
        fetch_attachments.main()
    finally:
        sys.argv = saved
    import build_markdown

    build_markdown.main()


if __name__ == "__main__":
    main()
