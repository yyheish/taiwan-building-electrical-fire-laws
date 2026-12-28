"""Download every official attachment referenced by the six LawAll pages.

Stdlib only, so this can be shipped as part of the reproducible update script.
The downloaded files stay under the caller-selected directory.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urljoin

from lxml import html

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TaiwanLawMarkdown/1.0"
PCODES = ["D0070114", "D0070115", "D0070116", "D0070117", "J0030018", "D0120029"]


def clean(s: str) -> str:
    return " ".join(s.split())


def safe_name(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name[:180]


def fetch_one(item: dict, dest: Path) -> dict:
    fid = item["file_id"]
    url = item["url"]
    out_path = None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=90) as r:
            content_type = r.headers.get("Content-Type", "")
            clen = r.headers.get("Content-Length", "")
            disp = r.headers.get("Content-Disposition", "")
            m = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", disp, re.I)
            if m:
                name = unquote(m.group(1))
            else:
                m = re.search(r'filename="?([^";]+)', disp)
                name = m.group(1) if m else f"{fid}"
            data = r.read()
        if not data:
            raise ValueError("empty response")
        if clen and len(data) != int(clen):
            raise ValueError(f"size mismatch {len(data)} != {clen}")
        name = safe_name(name)
        stem, dot, ext = name.rpartition(".")
        if not dot:
            stem, ext = name, ""
        candidate = f"{fid}__{name}"
        target = dest / candidate
        if target.exists():
            old = target.read_bytes()
            if hashlib.sha256(old).hexdigest() != hashlib.sha256(data).hexdigest():
                raise ValueError(f"existing file differs: {target}")
        else:
            target.write_bytes(data)
        return {
            **item,
            "status": "ok",
            "stored_name": candidate,
            "content_type": content_type,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    except Exception as e:  # keep the remaining downloads running
        return {**item, "status": "error", "error": str(e)}


def main() -> None:
    work = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / "raw"
    download_root = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).resolve().parent / "downloads"
    manifest_path = Path(sys.argv[3]) if len(sys.argv) > 3 else Path(__file__).resolve().parent / "attachments_manifest.json"
    items = {}
    for pcode in PCODES:
        raw = (work / f"{pcode}.html").read_bytes()
        doc = html.fromstring(raw)
        base = f"https://law.moj.gov.tw/LawClass/LawAll.aspx?pcode={pcode}"
        for i, a in enumerate(doc.xpath("//a[contains(@href,'LawGetFile')]")):
            href = a.get("href", "")
            m = re.search(r"FileId=(\d+)", href, re.I)
            if not m:
                continue
            fid = m.group(1)
            row = a.xpath("ancestor::div[contains(concat(' ',normalize-space(@class),' '),' row ')][1]")
            rid = ""
            if row:
                ns = row[0].xpath("./div[@class='col-no']/a/@name")
                if ns:
                    rid = ns[0]
            item = items.setdefault(
                fid,
                {"file_id": fid, "url": urljoin(base, href), "labels": [], "contexts": []},
            )
            label = clean("".join(a.itertext()))
            if label and label not in item["labels"]:
                item["labels"].append(label)
            ctx = f"{pcode}" + (f" 第 {rid} 條" if rid else " 條文前附件清單")
            if ctx not in item["contexts"]:
                item["contexts"].append(ctx)
            item.setdefault("record_ids", [])
            if rid and rid not in item["record_ids"]:
                item["record_ids"].append(rid)

    print("unique attachments", len(items), flush=True)
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = {}
        for fid, item in items.items():
            # Which manual gets it? An item can be shared; put under its first pcode only.
            pcode = item["contexts"][0].split(" ", 1)[0]
            dest = download_root / pcode
            dest.mkdir(parents=True, exist_ok=True)
            futures[pool.submit(fetch_one, item, dest)] = fid
        for n, f in enumerate(concurrent.futures.as_completed(futures), 1):
            r = f.result()
            results.append(r)
            if n % 10 == 0 or n == len(items):
                print("downloaded", n, "/", len(items), "errors", sum(x["status"] != "ok" for x in results), flush=True)
    results.sort(key=lambda x: x["file_id"])
    manifest_path.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    errors = [x for x in results if x["status"] != "ok"]
    print("total_bytes", sum(x.get("bytes", 0) for x in results), "errors", len(errors))
    for x in errors[:20]:
        print("ERROR", x["file_id"], x["error"], x["url"])
    if errors:
        raise SystemExit(1)
    from collections import defaultdict

    by = defaultdict(list)
    for x in results:
        by[x["contexts"][0].split(" ", 1)[0]].append(x)
    for p, xs in by.items():
        print(p, len(xs), f"{sum(x['bytes'] for x in xs)/1048576:.2f} MiB")
        exts = defaultdict(int)
        for x in xs:
            exts[Path(x["stored_name"]).suffix.lower()] += 1
        print("  ", dict(sorted(exts.items())))


if __name__ == "__main__":
    main()
