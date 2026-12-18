"""解析 data/lists_raw/misc/（fetch_misc.py 的结果）→ data/lists_extra/。

- 官网（10_）：ISCA 科学成就奖章、日本学士院（现任）、TWAS 院士（只收 Fellow，不收 Young Affiliate）、
  IEEE SPS Shannon-Nyquist 技术成就奖、IEEE SPS Norbert Wiener 学会奖
- 英文维基（60_）：APS Fellow、ASA Fellow、美国国家医学院院士、IEEE Flanagan 奖、IEEE Kilby 奖章
用法：python3 scripts/lists/build_misc.py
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

RAW = ROOT / "data" / "lists_raw" / "misc"
OUT = ROOT / "data" / "lists_extra"
TODAY = time.strftime("%Y-%m-%d")


def lines_of(path: Path) -> list[str]:
    s = path.read_text(encoding="utf-8", errors="ignore")
    s = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", "", s)
    return [re.sub(r"\s+", " ", html.unescape(x)).strip() for x in re.sub(r"<[^>]+>", "\n", s).split("\n") if x.strip()]


def ent(name, aff="", year=None, citation="", **kw):
    name = _clean_person(name)
    if not name or len(name.split()) < 2:
        return None
    e = {"name": name, "affiliation": aff or "", "year": year, "citation": citation or ""}
    e.update({k: v for k, v in kw.items() if v})
    return e


def save(fn, title, source, origin, entries):
    seen, out = set(), []
    for e in entries:
        if e and (e["name"], e.get("year")) not in seen:
            seen.add((e["name"], e.get("year")))
            out.append(e)
    (OUT / fn).write_text(json.dumps({"title": title, "source": source, "fetched": TODAY, "origin": origin,
                                      "entries": out}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{fn:34s} {title:34s} {len(out)}")


# ---------- 官网 ----------
def isca_medal():
    L = lines_of(RAW / "isca_medal.html")
    out = []
    for i in range(1, len(L) - 2):
        if L[i] == "(" and re.match(r"(Interspeech|Eurospeech|ICSLP|EUROSPEECH|INTERSPEECH)", L[i + 1]):
            m = re.search(r"(19|20)\d\d", L[i + 2])
            out.append(ent(L[i - 1], year=int(m.group(0)) if m else None, citation="ISCA Medal for Scientific Achievement"))
    return out


def japan_academy():
    L = lines_of(RAW / "japan_academy.html")
    out = []
    try:
        i = L.index("Sub Section") + 1
    except ValueError:
        return out
    while i + 2 < len(L):
        nm, spec, sub = L[i], L[i + 1], L[i + 2]
        m = re.fullmatch(r"([A-ZÀ-ÞŌŪĀĪĒ][A-ZÀ-ÞŌŪĀĪĒ'\-]+) (.+)", nm)
        if not m or not re.fullmatch(r"\d", sub):
            break
        fam = m.group(1).capitalize() if "-" not in m.group(1) else "-".join(x.capitalize() for x in m.group(1).split("-"))
        out.append(ent(f"{m.group(2)} {fam}", citation=f"日本学士院会员（{spec}）"))
        i += 3
    return out


def twas():
    out = []
    for f in sorted(RAW.glob("twas_*.html")):
        s = f.read_text(encoding="utf-8", errors="ignore")
        starts = [m.start() for m in re.finditer(r'<h2>\s*<a href="/directory/', s)] + [len(s)]
        for a, b in zip(starts, starts[1:]):
            seg = s[a:b]
            nm = re.search(r'field--name-title[^>]*>([^<]+)<', seg)
            cat = re.search(r'field--name-field-category.*?field__item">\s*([^<]+?)\s*<', seg, re.S)
            if not nm or (cat and "Young" in cat.group(1)):
                continue
            if not cat:
                continue
            yr = re.search(r'field--name-field-year-of-election-selection.*?((?:19|20)\d\d)', seg, re.S)
            aff = re.search(r'field--name-field-affiliation-institution.*?field__item">\s*([^<]+?)\s*<', seg, re.S)
            out.append(ent(_flip_comma(html.unescape(nm.group(1)).strip()), aff=html.unescape(aff.group(1)) if aff else "",
                           year=int(yr.group(1)) if yr else None, citation="TWAS Fellow"))
    return out


def sps_pdf(fn, award):
    import fitz  # PyMuPDF
    text = "".join(p.get_text() for p in fitz.open(RAW / fn))
    out, year = [], None
    for ln in (x.strip() for x in text.split("\n")):
        if re.fullmatch(r"(19|20)\d\d", ln):
            year = int(ln)
            continue
        m = re.match(r"^([A-Z][^,]{2,60}?),? (?:for|For) ", ln)
        if year and m:
            out.append(ent(m.group(1).strip().rstrip(","), year=year, citation=award))
    return out


# ---------- 英文维基 ----------
def wiki_text(fn):
    return json.loads((RAW / fn).read_text(encoding="utf-8"))["parse"]["wikitext"]


def wiki_bullets(wt, citation, year_prefixed=False):
    out, year = [], None
    for ln in wt.split("\n"):
        h = re.match(r"^=+\s*((?:18|19|20)\d\d)\b", ln)
        if h:
            year = int(h.group(1))
            continue
        if not ln.startswith("*"):
            continue
        body = re.sub(r"<ref[\s\S]*?(</ref>|/>)", "", ln.lstrip("* ").strip())
        y = year
        if year_prefixed:
            m = re.match(r"^((?:19|20)\d\d)\s*[:\-–]\s*(.+)$", body)
            if not m:
                continue
            y, body = int(m.group(1)), m.group(2)
        dec = "(d.)" in body
        body = body.replace("(d.)", "")
        parts = re.split(r",\s*(?![IVX]+\b|Jr\b)| and ", body) if year_prefixed else [body]
        for part in parts:
            part = part.strip()
            lk = re.search(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", part)
            if lk:
                target = re.sub(r"\s*\([^)]*\)\s*$", "", lk.group(1)).strip()
                shown = (lk.group(2) or "").strip()
                name, alias = target, shown if shown and shown != target else ""
            else:
                name, alias = re.sub(r"\{\{[^}]*\}\}|\[|\]", "", part).strip(), ""
            name = re.sub(r"\s*\([^)]*\)", "", name).strip(" ,;")
            if not name or len(name) > 60 or re.search(r"\d|\b(Source|see|List|Award|Association|Society|Prize|Medal|Fellows?|Academy|University|Institute)\b", name):
                continue
            e = ent(name, year=y, citation=citation, deceased=dec)
            if e and alias and len(alias.split()) >= 2:
                e["aliases"] = [_clean_person(alias)]
            out.append(e)
    return out


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    save("10_official_isca_medal.json", "ISCA 科学成就奖章", "https://isca-speech.org/ISCA-Medal-for-Scientific-Achievement",
         "ISCA 官网（2026-12-19 下载）", isca_medal())
    save("10_official_japan_academy.json", "日本学士院院士", "https://www.japan-acad.go.jp/en/members/AlphabeticalOrder.html",
         "日本学士院官网现任会员名单（2026-12-19 下载）", japan_academy())
    save("10_official_twas.json", "TWAS 院士", "https://twas.org/directory",
         "TWAS 官网院士目录 page=0..28（2026-12-19 下载，只收 Fellow）", twas())
    save("10_official_sps_shannon_nyquist.json", "IEEE SPS 技术成就奖", "https://signalprocessingsociety.org/sites/default/files/uploads/get_involved/awards/Technical_Achievement.pdf",
         "IEEE 信号处理学会官网历届名单 PDF（2026-12-19 下载）", sps_pdf("sps_technical_achievement.pdf", "IEEE SPS Claude Shannon-Harry Nyquist Technical Achievement Award"))
    save("10_official_sps_wiener.json", "IEEE SPS 学会奖", "https://signalprocessingsociety.org/sites/default/files/uploads/get_involved/awards/Society_Award.pdf",
         "IEEE 信号处理学会官网历届名单 PDF（2026-12-19 下载）", sps_pdf("sps_society_award.pdf", "IEEE SPS Norbert Wiener Society Award"))
    aps = []
    for fn in ("wiki_aps_1921.json", "wiki_aps_1972.json", "wiki_aps_1998.json", "wiki_aps_2011.json"):
        aps += wiki_bullets(wiki_text(fn), "APS Fellow")
    save("60_wiki_aps.json", "APS Fellow", "https://en.wikipedia.org/wiki/Lists_of_fellows_of_the_American_Physical_Society",
         "英文维基列表页（CC BY-SA 4.0，2026-12-19 取 wikitext）", aps)
    save("60_wiki_asa.json", "ASA Fellow", "https://en.wikipedia.org/wiki/List_of_fellows_of_the_American_Statistical_Association",
         "英文维基列表页（CC BY-SA 4.0，2026-12-19 取 wikitext）", wiki_bullets(wiki_text("wiki_asa.json"), "ASA Fellow"))
    save("60_wiki_nam.json", "美国国家医学院院士", "https://en.wikipedia.org/wiki/List_of_members_of_the_National_Academy_of_Medicine",
         "英文维基列表页（CC BY-SA 4.0，2026-12-19 取 wikitext）", wiki_bullets(wiki_text("wiki_nam.json"), "NAM Member"))
    save("60_wiki_flanagan.json", "IEEE Flanagan 语音与音频处理奖", "https://en.wikipedia.org/wiki/IEEE_James_L._Flanagan_Speech_and_Audio_Processing_Award",
         "英文维基（CC BY-SA 4.0，2026-12-19 取 wikitext）", wiki_bullets(wiki_text("wiki_flanagan.json"), "IEEE James L. Flanagan Speech and Audio Processing Award", True))
    save("60_wiki_kilby.json", "IEEE Kilby 信号处理奖章", "https://en.wikipedia.org/wiki/IEEE_Jack_S._Kilby_Signal_Processing_Medal",
         "英文维基（CC BY-SA 4.0，2026-12-19 取 wikitext）", wiki_bullets(wiki_text("wiki_kilby.json"), "IEEE Jack S. Kilby Signal Processing Medal", True))


if __name__ == "__main__":
    main()
