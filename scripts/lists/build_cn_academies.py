"""解析中国科学院、中国工程院官网院士名单页（data/lists_raw/cn/，2026-12-19 下载）→ data/lists_extra/。

中科院：现任（按学部）、外籍、已故、已故外籍；工程院：全体（col48）、资深（col49，已含在全体中）、外籍（col50）、
已故（col56）、已故外籍（col57）。外籍院士若官网给了外文名，以外文名为主名、中文译名作别名；只有中文译名的
外籍院士（如“萨马桑达兰”）按拼音比对没有意义，不收。
用法：python3 scripts/lists/build_cn_academies.py
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from swarm.prestige import zh_pinyin_aliases  # noqa: E402

RAW = ROOT / "data" / "lists_raw" / "cn"
OUT = ROOT / "data" / "lists_extra"
CAS_DEPT = {"sxwl": "数学物理学部", "hxb": "化学部", "smkx": "生命科学和医学学部", "dxb": "地学部",
            "xxjs": "信息技术科学部", "jskx": "技术科学部"}
HAN = r"[\u4e00-\u9fff]"


def _links(path: Path, href_rx: str) -> list[tuple[str, str]]:
    s = path.read_text(encoding="utf-8", errors="ignore")
    return [(h, re.sub(r"\s+", " ", t).strip())
            for h, t in re.findall(r'<a[^>]*href="([^"]*)"[^>]*>\s*([^<]{1,80}?)\s*</a>', s) if re.search(href_rx, h)]


def _person(label: str, aff: str, citation: str, foreign: bool, deceased: bool) -> dict | None:
    label = re.sub(r"[（(]女[)）]", "", label).strip()
    m = re.match(r"^(.+?)[（(]([^）)]+)[)）]$", label)
    zh, en = (m.group(1).strip(), m.group(2).strip()) if m else (label, "")
    if en and re.search(r"[A-Za-z]", en):
        e = {"name": en, "aliases": [zh], "affiliation": aff, "year": None, "citation": citation}
    elif re.fullmatch(HAN + "{2,4}", zh) and not (foreign and "·" in zh):
        # 外籍院士只有中文译名时，仅保留像华人姓名的 2–4 个汉字（如“张友明”），译名（含“·”或过长）不收
        if foreign and len(zh) > 3:
            return None
        e = {"name": zh, "aliases": zh_pinyin_aliases(zh), "affiliation": aff, "year": None, "citation": citation}
    else:
        return None
    if deceased:
        e["deceased"] = True
    return e


def build_cas() -> list[dict]:
    out = []
    for h, t in _links(RAW / "cas_qtys.html", r"/ysxx2022/ysmd/\w+/\d+/t\d+_\d+\.html"):
        dept = CAS_DEPT.get(re.search(r"/ysmd/(\w+)/", h).group(1), "")
        p = _person(t, "中国科学院" + dept, "中国科学院院士（" + dept + "）", False, False)
        p and out.append(p)
    for fn, cit, foreign, dec in (("cas_wjys2.html", "中国科学院外籍院士", True, False),
                                  ("cas_ygys2.html", "中国科学院院士（已故）", False, True),
                                  ("cas_ygwj2.html", "中国科学院外籍院士（已故）", True, True)):
        sub = re.search(r"cas_(\w+?)2?\.html", fn).group(1)
        for _h, t in _links(RAW / fn, rf"/ysxx2022/{sub}/\d+/t\d+_\d+\.html"):
            p = _person(t, "中国科学院", cit, foreign, dec)
            p and out.append(p)
    return out


def build_cae() -> list[dict]:
    out = []
    for col, cit, foreign, dec in ((48, "中国工程院院士", False, False), (49, "中国工程院资深院士", False, False),
                                   (50, "中国工程院外籍院士", True, False), (56, "中国工程院院士（已故）", False, True),
                                   (57, "中国工程院外籍院士（已故）", True, True)):
        for _h, t in _links(RAW / f"cae_{col}.html", r"/cae/html/main/colys/\d+\.html"):
            p = _person(t, "中国工程院", cit, foreign, dec)
            p and out.append(p)
    return out


def dedupe(entries: list[dict]) -> list[dict]:
    seen, out = set(), []
    for e in entries:
        k = e["name"]
        if k in seen:
            continue
        seen.add(k)
        out.append(e)
    return out


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    today = time.strftime("%Y-%m-%d")
    for fn, title, src, ents in (
        ("10_official_cas.json", "中国科学院院士", "http://casad.cas.cn/ysxx2022/ysmd/qtys/", build_cas()),
        ("10_official_cae.json", "中国工程院院士", "https://www.cae.cn/cae/html/main/col48/column_48_1.html", build_cae()),
    ):
        ents = dedupe(ents)
        (OUT / fn).write_text(json.dumps({"title": title, "source": src, "fetched": today,
                                          "origin": "官网名单页（2026-12-19 下载，原始页面在 data/lists_raw/cn/）",
                                          "entries": ents}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(fn, title, len(ents), "其中已故", sum(1 for e in ents if e.get("deceased")),
              "外文主名", sum(1 for e in ents if re.search(r"[A-Za-z]", e["name"])))


if __name__ == "__main__":
    main()
