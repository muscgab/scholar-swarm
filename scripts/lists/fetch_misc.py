"""下载其余名单的原始页面到 data/lists_raw/misc/（已存在则跳过），每次请求间隔 2 秒。

- 英文维基名单页（action=parse 取 wikitext）：APS Fellow 四个分册、ASA Fellow、NAM 院士、IEEE Flanagan 奖、IEEE Kilby 奖章
- 官网：ISCA 科学成就奖章、日本学士院（字母序名单）、TWAS 院士目录（page=0..28）、IEEE SPS 技术成就奖与学会奖历届名单 PDF
用法：python3 scripts/lists/fetch_misc.py
"""
from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "lists_raw" / "misc"
UA_WIKI = "scholar-swarm-course-project/0.1 (academic course demo; low-rate)"
UA_WEB = "Mozilla/5.0 (scholar-swarm course project; low-rate)"

WIKI = {
    "wiki_aps_1921.json": "List of fellows of the American Physical Society (1921–1971)",
    "wiki_aps_1972.json": "List of fellows of the American Physical Society (1972–1997)",
    "wiki_aps_1998.json": "List of fellows of the American Physical Society (1998–2010)",
    "wiki_aps_2011.json": "List of fellows of the American Physical Society (2011–present)",
    "wiki_asa.json": "List of fellows of the American Statistical Association",
    "wiki_nam.json": "List of members of the National Academy of Medicine",
    "wiki_flanagan.json": "IEEE James L. Flanagan Speech and Audio Processing Award",
    "wiki_kilby.json": "IEEE Jack S. Kilby Signal Processing Medal",
}
WEB = {
    "isca_medal.html": "https://isca-speech.org/ISCA-Medal-for-Scientific-Achievement",
    "japan_academy.html": "https://www.japan-acad.go.jp/en/members/AlphabeticalOrder.html",
    "sps_technical_achievement.pdf": "https://signalprocessingsociety.org/sites/default/files/uploads/get_involved/awards/Technical_Achievement.pdf",
    "sps_society_award.pdf": "https://signalprocessingsociety.org/sites/default/files/uploads/get_involved/awards/Society_Award.pdf",
}
WEB.update({f"twas_{i:02d}.html": f"https://twas.org/directory?page={i}" for i in range(29)})


def get(url: str, ua: str) -> bytes:
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:
            print(f"  {url[:80]} {type(e).__name__}: {str(e)[:60]} (try {attempt + 1})", flush=True)
            time.sleep(10 * (attempt + 1))
    raise RuntimeError("failed: " + url)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    fails = 0
    for fn, page in WIKI.items():
        f = OUT / fn
        if f.exists():
            continue
        u = "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(
            {"action": "parse", "page": page, "prop": "wikitext", "format": "json", "formatversion": 2, "redirects": 1})
        try:
            d = json.loads(get(u, UA_WIKI))
            f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            print(f"[ok] {fn} {len((d.get('parse') or {}).get('wikitext') or '')} chars", flush=True)
        except Exception as e:
            fails += 1
            print(f"[FAIL] {fn} {e}", flush=True)
        time.sleep(2)
    for fn, u in WEB.items():
        f = OUT / fn
        if f.exists():
            continue
        try:
            b = get(u, UA_WEB)
            f.write_bytes(b)
            print(f"[ok] {fn} {len(b)} bytes", flush=True)
        except Exception as e:
            fails += 1
            print(f"[FAIL] {fn} {e}", flush=True)
        time.sleep(2)
    print(f"DONE fails={fails}", flush=True)
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
