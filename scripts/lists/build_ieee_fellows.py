"""解析 data/lists_raw/ieee/p*.html（fetch_ieee_fellows.py 的结果）→ data/lists_extra/10_official_ieee_fellow.json。

字段：姓名（“姓, 名”翻成“名 姓”）、IEEE 大区（放 affiliation）、当选年、当选评语（citation）。
用法：python3 scripts/lists/build_ieee_fellows.py
"""
from __future__ import annotations

import html
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from swarm.prestige import _clean_person, _flip_comma  # noqa: E402

RAW = ROOT / "data" / "lists_raw" / "ieee"
OUT = ROOT / "data" / "lists_extra"


def clean(x: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", x))).replace("\xa0", " ").strip()


def parse_page(s: str) -> list[dict]:
    out = []
    for row in re.split(r"<div class='tr (?:odd|even)'>", s)[1:]:
        nm = re.search(r"<span>([^<]+)</span>", row)
        if not nm:
            continue
        reg = re.search(r'class="td region">(.*?)</div>', row, re.S)
        yr = re.search(r'class="td class">.*?((?:19|20)\d\d)', row, re.S)
        cit = re.search(r'class="td citation">(.*?)</div>', row, re.S)
        name = _clean_person(_flip_comma(clean(nm.group(1))))
        if len(name.split()) < 2:
            continue
        out.append({"name": name, "affiliation": "IEEE " + clean(reg.group(1)) if reg else "",
                    "year": int(yr.group(1)) if yr else None, "citation": clean(cit.group(1)) if cit else ""})
    return out


def main() -> None:
    files = sorted(RAW.glob("p*.html"))
    ents, seen = [], set()
    for f in files:
        for e in parse_page(f.read_text(encoding="utf-8", errors="ignore")):
            k = (e["name"], e["year"])
            if k not in seen:
                seen.add(k)
                ents.append(e)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "10_official_ieee_fellow.json").write_text(json.dumps({
        "title": "IEEE Fellow", "source": "https://services27.ieee.org/fellowsdirectory/menuALPHABETICAL.html",
        "fetched": time.strftime("%Y-%m-%d"),
        "origin": f"IEEE Fellows Directory 官方字母序全量（{len(files)} 页，2026-12-19 抓取）",
        "entries": ents}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("pages", len(files), "entries", len(ents))


if __name__ == "__main__":
    main()
