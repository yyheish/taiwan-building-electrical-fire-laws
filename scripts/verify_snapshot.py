"""Verify the checked-in snapshot without changing any file."""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

from lxml import html

ROOT = Path(__file__).resolve().parents[1]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def clean(s: str) -> str:
    return " ".join(s.replace("\u3000", " ").split())


def main() -> None:
    snap = json.loads((ROOT / "sources" / "snapshot.json").read_text(encoding="utf-8"))
    attachments = json.loads((ROOT / "sources" / "attachments.json").read_text(encoding="utf-8"))
    errors: list[str] = []
    total_articles = total_attachments = total_local_links = 0
    total_md_bytes = 0

    for doc in snap["documents"]:
        pcode = doc["pcode"]
        raw_path = ROOT / "sources" / "html" / f"{pcode}.html"
        md_path = ROOT / doc["file"]
        if not raw_path.is_file() or not md_path.is_file():
            errors.append(f"{pcode}: missing source or Markdown")
            continue
        raw = raw_path.read_bytes()
        md_bytes = md_path.read_bytes()
        md = md_bytes.decode("utf-8")
        total_md_bytes += len(md_bytes)
        if sha(raw) != doc["source_sha256"]:
            errors.append(f"{pcode}: source HTML SHA-256 differs from snapshot")
        if sha(md_bytes) != doc["markdown_sha256"]:
            errors.append(f"{pcode}: Markdown SHA-256 differs from snapshot")
        dom = html.fromstring(raw)
        rows = dom.xpath("//div[contains(@class,'law-reg-content')]/div[@class='row']")
        official_nums = ["".join(r.xpath("./div[@class='col-no']/a/@name")) for r in rows]
        md_nums = re.findall(r'<a id="art-([^"]+)"></a>', md)
        if md_nums != official_nums or official_nums != doc["article_numbers"]:
            errors.append(f"{pcode}: article anchors/order mismatch ({len(md_nums)} vs {len(official_nums)})")
        total_articles += len(md_nums)
        # Verify every official plain paragraph and preformatted table survived.
        for row, num in zip(rows, official_nums):
            for line in row.xpath(".//div[starts-with(@class,'line-')]"):
                text = clean("".join(line.itertext()))
                if text and text not in md:
                    errors.append(f"{pcode} art {num}: paragraph text missing")
                    break
            for pre in row.xpath(".//div[@class='text-pre']"):
                text = pre.text_content().replace("\r\n", "\n").replace("\r", "\n").strip("\n")
                if text and text not in md:
                    errors.append(f"{pcode} art {num}: preformatted table missing")
            for danger in row.xpath(".//div[@class='text-danger']"):
                label = clean(danger.text or "")
                if label and label not in md:
                    errors.append(f"{pcode} art {num}: formatting warning missing")
        # Every relative Markdown link must resolve from the Markdown file's directory.
        relative = []
        for target in re.findall(r"\]\(<([^>]+)>\)|\]\(([^)\s]+)\)", md):
            t = target[0] or target[1]
            if t.startswith(("http://", "https://", "#")):
                continue
            relative.append(t)
            resolved = (md_path.parent / t).resolve()
            if not resolved.is_file():
                errors.append(f"{pcode}: broken local link {t}")
        total_local_links += len(relative)
        total_attachments += doc["attachment_count"]
        print(f"{pcode} {doc['amended_date']} articles={len(md_nums)} attachments={doc['attachment_count']} links={len(relative)} OK")

    if total_articles != snap["total_articles"]:
        errors.append("snapshot total_articles mismatch")
    if total_attachments != len(attachments) or total_attachments != snap["total_attachments"]:
        errors.append("attachment count mismatch")
    for item in attachments:
        p = ROOT / "laws" / item["stored_as"]
        if not p.is_file():
            errors.append(f"missing asset {item['stored_as']}")
            continue
        data = p.read_bytes()
        if len(data) != item["bytes"] or sha(data) != item["sha256"]:
            errors.append(f"asset bytes/hash mismatch {item['stored_as']}")
    # Ensure no workspace-specific absolute path leaked into public text.
    for p in [ROOT / "README.md", *sorted((ROOT / "laws").glob("*.md")), *sorted((ROOT / "sources").glob("*.json")), *sorted((ROOT / "scripts").glob("*.py"))]:
        text = p.read_text(encoding="utf-8")
        if re.search(r"[A-Z]:\\\\|[A-Z]:\\(?:DeepSeekHarness|Users)", text):
            errors.append(f"absolute local path leaked in {p.relative_to(ROOT)}")
    print(f"TOTAL articles={total_articles} attachments={total_attachments} local_links={total_local_links} markdown_bytes={total_md_bytes}")
    if errors:
        print("FAILED:")
        for e in errors[:100]:
            print(" -", e)
        raise SystemExit(1)
    print("OK snapshot verified")


if __name__ == "__main__":
    main()
