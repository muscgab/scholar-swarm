"""抓取 IEEE Fellows Directory 官方全量名单（字母序视图，每页 10 人）。

先 GET menuALPHABETICAL.html 建会话，再按页 POST getpageresultsdesk.html（与网页自身翻页请求相同），
每页间隔 2 秒；每页原始 HTML 存 data/lists_raw/ieee/pNNNN.html，已存在则跳过（可断点续跑）。
用法：python3 scripts/lists/fetch_ieee_fellows.py
"""
from __future__ import annotations

import html
import http.cookiejar
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "lists_raw" / "ieee"
BASE = "https://services27.ieee.org/fellowsdirectory/"
UA = "Mozilla/5.0 (scholar-swarm course project; low-rate)"


def opener():
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent", UA)]
    return op


def start_session(op) -> tuple[str, int]:
    s = op.open(BASE + "menuALPHABETICAL.html", timeout=40).read().decode("utf-8", "ignore")
    sel = html.unescape(re.search(r'name="selectedJSON" value="([^"]*)"', s).group(1))
    total = int(re.search(r"returned <b>([\d,]+)</b>", s).group(1).replace(",", ""))
    if not (OUT / "p0001.html").exists():
        (OUT / "p0001.html").write_text(s, encoding="utf-8")
    return sel, total


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    op = opener()
    sel, total = start_session(op)
    pages = (total + 9) // 10
    print(f"total {total} pages {pages}", flush=True)
    fails = 0
    for p in range(2, pages + 1):
        f = OUT / f"p{p:04d}.html"
        if f.exists():
            continue
        for attempt in range(4):
            try:
                body = urllib.parse.urlencode({"selectedJSON": sel, "pageNum": p}).encode()
                req = urllib.request.Request(BASE + "getpageresultsdesk.html", data=body, headers={
                    "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/x-www-form-urlencoded"})
                s = op.open(req, timeout=40).read().decode("utf-8", "ignore")
                m = re.search(r'results-from-num" value="(\d+)"', s)
                if not m or int(m.group(1)) != (p - 1) * 10 + 1:
                    raise ValueError("unexpected page content")
                f.write_text(s, encoding="utf-8")
                break
            except Exception as e:
                print(f"  p{p} {type(e).__name__}: {str(e)[:80]} (try {attempt + 1})", flush=True)
                time.sleep(15 * (attempt + 1))
                op = opener()
                sel, _ = start_session(op)
        else:
            fails += 1
        if p % 50 == 0:
            print(f"[{p}/{pages}]", flush=True)
        time.sleep(2)
    print(f"DONE pages={pages} fails={fails}", flush=True)
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
