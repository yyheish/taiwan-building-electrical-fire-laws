"""Convert the six official LawAll snapshots into complete Markdown files.

Inputs:
  <root>/sources/html/<pcode>.html
  <root>/sources/attachments_manifest.json
  downloaded files below <downloads>/<pcode>/<fileid>__<original name>

The generated documents and local asset copies live under <root>/laws.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import shutil
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from lxml import html

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TaiwanLawMarkdown/1.0"
OFFICIAL_ROOT = "https://law.moj.gov.tw"

DOCUMENTS = [
    dict(pcode="D0070114", filename="01_建築技術規則_總則編.md", title="建築技術規則總則編", group="建築"),
    dict(pcode="D0070115", filename="02_建築技術規則_建築設計施工編.md", title="建築技術規則建築設計施工編", group="建築"),
    dict(pcode="D0070116", filename="03_建築技術規則_建築構造編.md", title="建築技術規則建築構造編", group="建築"),
    dict(pcode="D0070117", filename="04_建築技術規則_建築設備編.md", title="建築技術規則建築設備編", group="建築"),
    dict(pcode="J0030018", filename="05_用戶用電設備裝置規則.md", title="用戶用電設備裝置規則", group="電氣"),
    dict(pcode="D0120029", filename="06_各類場所消防安全設備設置標準.md", title="各類場所消防安全設備設置標準", group="消防"),
]


def clean(text: str) -> str:
    return " ".join(text.replace("\u3000", " ").split())


def file_id(href: str) -> str | None:
    m = re.search(r"FileId=(\d+)", href, re.I)
    return m.group(1) if m else None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def anchor_for_article(num: str) -> str:
    # Keep hyphens so 3-1 and 3-2 get distinct, URL-safe explicit anchors.
    return "art-" + num


def asset_dest(pcode: str, item: dict) -> str:
    return f"assets/{pcode}/{item['stored_name']}"


def md_link(label: str, target: str) -> str:
    return f"[{label}](<{target}>)"


def parse_table(doc):
    meta = {}
    table = doc.xpath("//table")[0]
    for tr in table.xpath(".//tr"):
        ths = tr.xpath("./th")
        if len(ths) != 1:
            continue
        tds = tr.xpath("./td")
        if not tds:
            continue
        key = clean("".join(ths[0].itertext())).rstrip("：:").strip()
        if key == "法規名稱":
            # D0120029 also carries an English-page badge ("EN") in the value cell.
            name_node = tds[0].xpath("./a[@id='hlLawName']")
            meta[key] = clean("".join(name_node[0].itertext())) if name_node else clean("".join(tds[0].itertext()))
        else:
            meta[key] = clean("".join(tds[0].itertext()))
    return meta, table


def roc_to_iso(roc: str) -> str:
    m = re.search(r"民國\s*(\d+)\s*年\s*(\d+)\s*月\s*(\d+)\s*日", roc)
    if not m:
        raise ValueError("unrecognized ROC date: " + roc)
    return f"{int(m.group(1)) + 1911:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def official_url(pcode: str) -> str:
    return f"{OFFICIAL_ROOT}/LawClass/LawAll.aspx?pcode={pcode}"


def replace_official_links_inline(el, rel_prefix: str, manifest_by_id: dict) -> str:
    """Serialize an inline element; only LawGetFile anchors appeared in this snapshot."""
    def serialize(node) -> str:
        pieces = [node.text or ""]
        for ch in node:
            if ch.tag == "a":
                label = clean("".join(ch.itertext()))
                href = ch.get("href", "")
                fid = file_id(href)
                if fid and fid in manifest_by_id:
                    target = rel_prefix + asset_dest(manifest_by_id[fid]["_pcode"], manifest_by_id[fid])
                    pieces.append(md_link(label, target))
                elif href:
                    absolute = href if href.startswith("http") else OFFICIAL_ROOT + "/LawClass/" + href.lstrip("/")
                    pieces.append(md_link(label, absolute))
                else:
                    pieces.append(label)
            elif ch.tag == "br":
                pieces.append("  \n")
            else:
                pieces.append(serialize(ch))
            pieces.append(ch.tail or "")
        return "".join(pieces)

    return serialize(el).strip()


def build(root: Path, downloads: Path, retrieved: str | None, write_readme: bool = True) -> dict:
    raw_dir = root / "sources" / "html"
    manifest_path = root / "sources" / "attachments_manifest.json"
    laws_dir = root / "laws"
    laws_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_by_id = {x["file_id"]: x for x in manifest}
    for item in manifest:
        dest_pcode = item["contexts"][0].split(" ", 1)[0]
        item["_pcode"] = dest_pcode
    if retrieved is None:
        retrieved = datetime.now(ZoneInfo("Asia/Taipei")).isoformat(timespec="seconds")
    fetched_at = retrieved
    records = []
    total_assets = 0
    total_article_rows = 0

    for cfg in DOCUMENTS:
        pcode = cfg["pcode"]
        src_path = raw_dir / f"{pcode}.html"
        raw = src_path.read_bytes()
        doc = html.fromstring(raw)
        meta, table = parse_table(doc)
        title = meta["法規名稱"]
        if title != cfg["title"]:
            raise ValueError(f"title mismatch for {pcode}: {title!r}")
        roc_date = meta["修正日期"]
        iso_date = roc_to_iso(roc_date)
        content = doc.xpath("//div[contains(@class,'law-reg-content')]")[0]

        # Attachments in official page order.
        page_attachment_ids = []
        for a in doc.xpath("//a[contains(@href,'LawGetFile')]"):
            fid = file_id(a.get("href", ""))
            if fid and fid in manifest_by_id and fid not in page_attachment_ids:
                page_attachment_ids.append(fid)

        # Copy the downloaded official assets and record their paths.
        doc_assets = []
        for fid in page_attachment_ids:
            item = manifest_by_id[fid]
            apcode = item["_pcode"]
            src = downloads / apcode / item["stored_name"]
            if not src.is_file():
                raise FileNotFoundError(src)
            if sha256_bytes(src.read_bytes()) != item["sha256"]:
                raise ValueError("attachment SHA-256 mismatch: " + fid)
            dst = laws_dir / asset_dest(apcode, item)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.exists() or sha256_bytes(dst.read_bytes()) != item["sha256"]:
                shutil.copy2(src, dst)
            doc_assets.append(item)
        total_assets += len(doc_assets)

        # Which supplementary files does the official metadata tie to an article number?
        supplementary = defaultdict(list)
        for td in table.xpath(".//td[.//a[contains(@href,'LawGetFile')]]"):
            for a in td.xpath(".//a[contains(@href,'LawGetFile')]"):
                fid = file_id(a.get("href", ""))
                label = clean("".join(a.itertext()))
                m = re.match(r"第\s*(\d+(?:-\d+)?)\s*條", label)
                if fid and m and fid not in supplementary[m.group(1)]:
                    supplementary[m.group(1)].append(fid)

        # First pass over direct children to index headings and determine depth.
        headings_raw = []
        articles_raw = []
        for child in content:
            cls = child.get("class", "")
            if "h3" in cls.split():
                m = re.search(r"char-(\d+)", cls)
                depth = int(m.group(1)) if m else 2
                headings_raw.append({"tag": child.tag, "class": cls, "depth": depth, "text": clean("".join(child.itertext()))})
            elif child.tag == "div" and "row" in cls.split():
                anchors = child.xpath("./div[@class='col-no']/a/@name")
                if len(anchors) != 1:
                    raise ValueError(f"row without one article anchor in {pcode}")
                articles_raw.append((anchors[0], child))
        min_depth = min((h["depth"] for h in headings_raw), default=2)

        h_entities = []
        for i, h in enumerate(headings_raw, 1):
            sid = f"sec-{i}"
            h["id"] = sid
            h["level"] = max(2, h["depth"] - min_depth + 2)
            h_entities.append({"kind": "heading", "id": sid, "level": h["level"], "text": h["text"]})
        entities = []
        hi = ai = 0
        for child in content:
            cls = child.get("class", "")
            if "h3" in cls.split():
                entities.append(h_entities[hi])
                hi += 1
            elif child.tag == "div" and "row" in cls.split():
                entities.append({"kind": "article", "num": articles_raw[ai][0], "row": articles_raw[ai][1]})
                ai += 1

        lines_out = []
        fm = {
            "title": title,
            "pcode": pcode,
            "law_group": cfg["group"],
            "amended_roc": roc_date,
            "amended_date": iso_date,
            "source_url": official_url(pcode),
            "retrieved_at": fetched_at,
            "article_count": len(articles_raw),
            "attachment_count": len(doc_assets),
        }
        if meta.get("生效狀態"):
            fm["official_effective_note"] = meta["生效狀態"]
        lines_out.append("---")
        for key, value in fm.items():
            if isinstance(value, str):
                lines_out.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
            else:
                lines_out.append(f"{key}: {value}")
        lines_out += ["---", "", f"# {title}", ""]
        lines_out.append(f"- **法規名稱：** {title}")
        lines_out.append(f"- **資料庫代碼：** `{pcode}`")
        lines_out.append(f"- **修正日期：** {roc_date}（{iso_date}）")
        lines_out.append(f"- **法規類別：** {meta.get('法規類別', '')}")
        lines_out.append(f"- **官方來源：** [{pcode}｜全國法規資料庫]({official_url(pcode)})")
        lines_out.append(f"- **本檔擷取時間：** {fetched_at}（Asia/Taipei）")
        lines_out.append(f"- **收錄條文：** {len(articles_raw)} 條；**官方附件：** {len(doc_assets)} 個")
        lines_out.append("")
        if meta.get("生效狀態"):
            lines_out += [
                "> [!WARNING]",
                "> **官方生效狀態註記：** " + meta["生效狀態"],
                "> ",
                "> 「修正日期」與「施行／生效日」不是同一件事；適用前請另核對官方公告。",
                "",
            ]
        lines_out += [
            "> [!NOTE]",
            "> 本檔由全國法規資料庫的官方公開頁面轉換，供全文檢索、比對與工程研究使用；不是官方發布版本，也不取代主管機關公告、函釋或專業判斷。",
            "",
            "## 目錄",
            "",
        ]
        for i, h in enumerate(h_entities):
            indent = "  " * max(0, h["level"] - 2)
            lines_out.append(f"{indent}- [{h['text']}](#{h['id']})")
        if not h_entities:
            lines_out.append("本編不分章節，直接依條號排列。")
        lines_out += ["", "## 官方附件索引", ""]
        if not doc_assets:
            lines_out += ["本編於全國法規資料庫的這一版頁面未列附件。", ""]
        else:
            lines_out += [
                f"本頁共 {len(doc_assets)} 個官方附件（原始檔名與位元組內容已保存）。條文內原有的連結已改成相對路徑；清單依官方頁面出現順序排列。",
                "",
                "<details>",
                f"<summary>展開 {len(doc_assets)} 個附件</summary>",
                "",
            ]
            for item in doc_assets:
                original = item["stored_name"].split("__", 1)[1]
                rel = asset_dest(item["_pcode"], item)
                lines_out.append(f"- {md_link(original, rel)}")
            lines_out += ["", "</details>", ""]

        # Main legal text, preserving official order and anchors.
        artnums = []
        for ent in entities:
            if ent["kind"] == "heading":
                lines_out += ["", f'<a id="{ent["id"]}"></a>', "#" * ent["level"] + " " + ent["text"], ""]
                continue
            num = ent["num"]
            artnums.append(num)
            row = ent["row"]
            label = clean("".join(row.xpath("./div[@class='col-no']/a")[0].itertext()))
            lines_out += ["", f'<a id="{anchor_for_article(num)}"></a>', f"### {label}", ""]
            col_data = row.xpath("./div[@class='col-data']")[0]
            for piece in col_data:
                cls = piece.get("class", "")
                if cls == "law-article":
                    for inner in piece:
                        incls = inner.get("class", "")
                        if incls.startswith("line-"):
                            # HTML sometimes has a literal NBSP plus a regular space
                            # around Latin/digit tokens (T 型, F-3 組). Collapse
                            # layout whitespace to one ASCII space for clean md.
                            txt = clean(replace_official_links_inline(inner, "", manifest_by_id))
                            if txt:
                                lines_out += [txt, ""]
                        elif incls == "text-pre":
                            txt = inner.text_content().replace("\r\n", "\n").replace("\r", "\n").strip("\n")
                            lines_out += ["```text", txt, "```", ""]
                        else:
                            txt = clean(replace_official_links_inline(inner, "", manifest_by_id))
                            if txt:
                                lines_out += [txt, ""]
                elif cls == "text-danger":
                    prefix = "> **排版提示（官方頁面）：** "
                    txt = clean(replace_official_links_inline(piece, "", manifest_by_id))
                    lines_out += [prefix + txt, ""]
                else:
                    txt = clean(replace_official_links_inline(piece, "", manifest_by_id))
                    if txt:
                        lines_out += [txt, ""]
            # To avoid duplicate lines, only add the metadata-linked files that were not inline anchors in this row.
            inline_row_ids = []
            for a in col_data.xpath(".//a[@href]"):
                fid = file_id(a.get("href", ""))
                if fid and fid not in inline_row_ids:
                    inline_row_ids.append(fid)
            extra = [fid for fid in supplementary.get(num, []) if fid not in inline_row_ids]
            if extra:
                lines_out += ["**本條官方附件**", ""]
                for fid in extra:
                    item = manifest_by_id[fid]
                    original = item["stored_name"].split("__", 1)[1]
                    lines_out.append(f"- {md_link(original, asset_dest(item['_pcode'], item))}")
                lines_out.append("")

        out_path = laws_dir / cfg["filename"]
        data = "\n".join(lines_out).rstrip() + "\n"
        out_path.write_text(data, encoding="utf-8", newline="\n")
        total_article_rows += len(artnums)
        record = {
            "pcode": pcode,
            "title": title,
            "file": "laws/" + cfg["filename"],
            "amended_roc": roc_date,
            "amended_date": iso_date,
            "law_category": meta.get("法規類別", ""),
            "official_effective_note": meta.get("生效狀態"),
            "article_count": len(artnums),
            "article_numbers": artnums,
            "attachment_count": len(doc_assets),
            "attachment_ids": page_attachment_ids,
            "source_url": official_url(pcode),
            "source_sha256": sha256_bytes(raw),
            "markdown_sha256": sha256_bytes(data.encode("utf-8")),
            "headings": [{"id": h["id"], "level": h["level"], "text": h["text"]} for h in h_entities],
        }
        records.append(record)
        print(pcode, title, "articles", len(artnums), "headings", len(h_entities), "attachments", len(doc_assets),
              "md chars", len(data), "lines", data.count("\n"), flush=True)

    # Save a public snapshot manifest with no local absolute paths.
    snap = {
        "retrieved_at": fetched_at,
        "timezone": "Asia/Taipei",
        "source": "全國法規資料庫（法務部）",
        "official_data_url": "https://law.moj.gov.tw/",
        "note": "法規網頁文字與附件為原始官方公開資料快照；Markdown 編排為本儲存庫產物。",
        "total_articles": total_article_rows,
        "total_attachments": total_assets,
        "documents": records,
    }
    (root / "sources" / "snapshot.json").write_text(json.dumps(snap, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pub_assets = []
    for item in sorted(manifest, key=lambda x: (x["_pcode"], x["file_id"])):
        pub_assets.append({
            "pcode": item["_pcode"],
            "file_id": item["file_id"],
            "stored_as": asset_dest(item["_pcode"], item),
            "original_name": item["stored_name"].split("__", 1)[1],
            "bytes": item["bytes"],
            "sha256": item["sha256"],
            "content_type": item["content_type"],
            "source_url": item["url"],
            "labels": item["labels"],
            "contexts": item["contexts"],
        })
    (root / "sources" / "attachments.json").write_text(json.dumps(pub_assets, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if write_readme:
        write_readme_file(root, snap, records)
    return snap


def write_readme_file(root: Path, snap: dict, records: list[dict]) -> None:
    rows = []
    for r in records:
        rows.append(
            f"| [{r['title']}]({r['file']}) | `{r['pcode']}` | 民國 {r['amended_roc'].split('民國 ')[1].replace(' 年 ', '-').replace(' 月 ', '-').replace(' 日', '')} | {r['article_count']} | {r['attachment_count']} |"
        )
    total_mb = sum(x["bytes"] for x in json.loads((root / "sources" / "attachments_manifest.json").read_text(encoding="utf-8"))) / 1048576
    text = f"""# 台灣建築・電氣・消防法規（Markdown 彙編）

本儲存庫把全國法規資料庫的六部現行法規頁面轉成 **UTF-8 Markdown**，並保存原始 HTML、官方附件與 SHA-256，方便全文檢索、版本比對與後續程式使用。

> [!IMPORTANT]
> **這是官方公開資料的社群格式整理，不是主管機關發布的正式法規版本，也不構成法律意見或技師簽證依據。** 正式送審、設計或裁罰爭議，仍須核對[全國法規資料庫](https://law.moj.gov.tw/)當日公告；若本快照與官方更新不同，以官方為準。

## 快照

- **擷取時間：** `{snap['retrieved_at']}`（Asia/Taipei）
- **來源：** 全國法規資料庫（法務部）的 `LawAll.aspx` 現行條文全文頁
- **範圍：** 建築技術規則四編＋用戶用電設備裝置規則＋各類場所消防安全設備設置標準
- **條文總數：** {snap['total_articles']} 條（以官方頁面每個條文錨點計，含 `3-1` 等增訂條號與「（刪除）」條次）
- **官方附件：** {snap['total_attachments']} 個，約 {total_mb:.2f} MiB（依官方頁面提供的原始檔案保存，未改檔）

## 法規清單

| Markdown 文件 | 資料庫代碼 | 官方修正日期（民國） | 條文 | 附件 |
|---|---|---:|---:|---:|
{chr(10).join(rows)}

### 名稱對照

- 使用者所稱「用戶用電**裝置設備**規則」，官方名稱是「用戶用電**設備裝置**規則」。
- 使用者所稱「消防**設備設置規則**」，本彙編對應現行共同標準「**各類場所消防安全設備設置標準**」；未把其他消防人員／設備法規混入此標準。
- 「建築技術規則」在資料庫為四個獨立 `pcode`，本彙編依官方編名分四檔，不自行合併改寫條號。

### 生效狀態要留意

公告的**修正日期**不代表每一條都在同一天生效。擷取時官方頁面顯示：

> {next((r['official_effective_note'] for r in records if r['official_effective_note']), '')}

這是「建築設計施工編」的原始註記，已同步放在該檔的提示框與 front matter。其餘五個 `pcode` 於本次快照頁面未顯示未生效註記；仍請以主管機關公告為準。

## 目錄結構

```text
.
├─ README.md
├─ laws/
│  ├─ 01_建築技術規則_總則編.md
│  ├─ 02_建築技術規則_建築設計施工編.md
│  ├─ 03_建築技術規則_建築構造編.md
│  ├─ 04_建築技術規則_建築設備編.md
│  ├─ 05_用戶用電設備裝置規則.md
│  ├─ 06_各類場所消防安全設備設置標準.md
│  └─ assets/                    # 208 個官方附件，依 pcode 分目錄
├─ sources/
│  ├─ html/                      # 六頁官方 HTML 原始快照
│  ├─ snapshot.json              # 擷取時間、每檔修正日期、條號、SHA-256、官方生效註記
│  ├─ attachments_manifest.json  # 下載時官方 headers、Content-Type、大小、SHA-256
│  └─ attachments.json           # 已整理為相對路徑的附件索引
└─ scripts/
   ├─ build_markdown.py          # 官方 HTML＋附件 → Markdown
   ├─ fetch_official.py          # 重新擷取官方 HTML
   ├─ fetch_attachments.py       # 重新下載附件
   ├─ verify_snapshot.py         # 完整性檢查
   └─ requirements.txt
```

## Markdown 呈現方式

- 每部法規一個檔案；頂部 YAML front matter 記錄名稱、資料庫代碼、修正日期、官方生效狀態、擷取時間、條文與附件數。
- `##`／`###` 等章節階層取自官方頁面的編、章、節；每條為 `### 第 N 條`，前面有 `<a id="art-N"></a>` 可供程式定位。
- 官方 `div.line-*` 條文段落按原文順序保留，不改寫、不省略「（刪除）」條次。
- 官方文字版表格放在 ` ```text ` 區塊，保留等寬框線；若官方另提供 PDF/JPG 表格或圖例，也已下載並於該條或附件索引連結。
- 官方原文的附件連結改為本地相對路徑；附件索引保留原始檔名（加上 `FileId__` 前綴防撞名）與官方原始網址於 `sources/` 索引。
- 第 1 條等有補充圖例的條文，若補充檔同時列在官方前置「附檔」清單，會另掛在該條下的「本條官方附件」。

## 完整性檢查

`sources/snapshot.json` 記錄六頁原始 HTML 的 SHA-256、每檔輸出的 SHA-256、官方錨點條號清單及附件數量。要確認 checkout 後資產未損壞，可執行：

```powershell
python -m pip install -r scripts/requirements.txt
python scripts/verify_snapshot.py
```

檢查包含：輸出檔存在、條號數與官方一致、MD 錨點數、每個本地連結可解析、全部附件 SHA-256／位元組長度與下載紀錄一致。

## 重新取得／更新快照

需要可連線的全國法規資料庫；官方頁面與附件內容可能隨時更新。

```powershell
python -m pip install -r scripts/requirements.txt
python scripts/fetch_official.py
# 產出物會更新日期、內容與 SHA-256；確認 diff 後再 commit
```

`fetch_official.py` 會下載 HTML 到 `sources/html`、附件到被忽略的 `.cache/attachments/`，然後呼叫 `build_markdown.py` 更新 `laws/` 與 `sources/*.json`。`verify_snapshot.py` 只讀取並核對目前 checkout 的快照，不會連網或更新檔案。更新後應先執行驗證、檢視 `git diff`，確認內容與生效狀態後才提交。腳本只使用 `lxml`，下載以 Python 標準庫 `urllib` 完成。
"""
    (root / "README.md").write_text(text, encoding="utf-8", newline="\n")


def main() -> None:
    here = Path(__file__).resolve()
    default_root = here.parents[1] if here.parent.name == "scripts" else here.parent / "draft_repo"
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=default_root)
    ap.add_argument("--downloads", type=Path)
    ap.add_argument("--retrieved")
    ap.add_argument("--no-readme", action="store_true")
    args = ap.parse_args()
    downloads = args.downloads or (args.root / ".cache" / "attachments")
    build(args.root, downloads, args.retrieved, not args.no_readme)


if __name__ == "__main__":
    main()
