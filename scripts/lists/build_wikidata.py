"""把 data/lists_raw/wikidata/*.json（fetch_wikidata.py 的结果）转换成 data/lists_extra/50_wd_<key>.json。

每人一条：英文名为主名；中文名及其拼音、两词以上的英文别名（最多 6 个）作别名；保留 Wikidata QID、ORCID、DBLP、卒年。
没有英文名的人用中文名；两者都没有的不收。用法：python3 scripts/lists/build_wikidata.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from swarm.prestige import _is_cjk_name, zh_pinyin_aliases  # noqa: E402

RAW = ROOT / "data" / "lists_raw" / "wikidata"
OUT = ROOT / "data" / "lists_extra"


def val(row: dict, k: str) -> str:
    return ((row.get(k) or {}).get("value") or "").strip()


def convert(doc: dict) -> list[dict]:
    out = []
    for r in doc["rows"]:
        qid = val(r, "p").rsplit("/", 1)[-1]
        en, zh = val(r, "nameEn"), val(r, "nameZh")
        if en and (re.fullmatch(r"Q\d+", en) or len(en.split()) < 2):
            en = en if len(en.split()) >= 2 else ""
        name = en or (zh if zh and _is_cjk_name(zh) else "")
        if not name:
            continue
        aliases: list[str] = []
        if zh and _is_cjk_name(zh) and zh != name:
            aliases.append(zh)
            aliases += zh_pinyin_aliases(zh)
        for a in (val(r, "aliases").split("|") if val(r, "aliases") else []):
            a = a.strip()
            if a and a != name and len(a.split()) >= 2 and not re.search(r"\d", a) and len(aliases) < 8:
                aliases.append(a)
        e = {"name": name, "affiliation": "", "year": None,
             "citation": f"Wikidata {qid}", "wikidata": qid}
        if aliases:
            e["aliases"] = list(dict.fromkeys(aliases))
        if val(r, "ORCID"):
            e["orcid"] = val(r, "ORCID")
        if val(r, "DBLP"):
            e["dblp"] = val(r, "DBLP")
        dy = val(r, "deathYear")
        if dy:
            e["deceased"] = True
            e["death_year"] = int(float(dy))
        out.append(e)
    return out


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    tot = 0
    for f in sorted(RAW.glob("*.json")):
        doc = json.loads(f.read_text(encoding="utf-8"))
        ents = convert(doc)
        tot += len(ents)
        (OUT / f"50_wd_{doc['key']}.json").write_text(json.dumps({
            "title": doc["title"], "source": "https://www.wikidata.org/wiki/" + doc["qids"][0],
            "fetched": doc["fetched"][:10],
            "origin": "Wikidata（CC0）：获奖 P166 或成员 P463 = " + "、".join(doc["qids"]) + "；只收在世或 1990 年后去世者",
            "entries": ents}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{doc['key']:22s} {doc['title']:30s} {len(ents)}")
    print("合计", tot)


if __name__ == "__main__":
    main()
