"""证据回查忠实度校验 · 档二（深度回查原文）。

与档一（faithfulness.py，离线自洽性）不同，档二**独立于系统的下载/缓存链路**：
用 httpx 重新下载施引论文的 arXiv HTML 全文，逐字校验每条签发证据的「原文短引」
是否在**真实论文正文**中存在。这样排除「分析员把短引填进段落」的自洽假象，
真正量化「主要结论可回查原文」这一验收底线。

设计要点：
- 下载用 httpx 直连 export.arxiv.org，不读 swarm 的 cache/（若存在也跳过），保证独立。
- 解析复用 swarm/locate.py 的 parse_arxiv_html（解析是确定性的，与系统同源）。
- 逐字口径复用 faithfulness.py 的 quote_in_text（与系统红队 quote_in_text 同源）。
- 严格 ≥3.2s 间隔、单连接（export.arxiv.org 使用条款），失败单独记为「技术限制」，
  与「短引不在正文（真实性失败）」区分，不把「没下载到」写成「不存在」。

用法：
    python evals/deep_verify.py                    # 校验默认示例运行
    python evals/deep_verify.py runs/<run_id>      # 校验指定运行
需要：pip install -r requirements.txt（httpx），且本机可访问 export.arxiv.org。

输出：
    - 控制台：逐条回查明细 + 汇总
    - evals/reports/deep_verify_<run_id>.json / .md
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm.locate import parse_arxiv_html  # noqa: E402
from faithfulness import quote_in_text  # noqa: E402

DEFAULT_RUN = ROOT / "runs" / "chenlu3-1216-115102"
REPORT_DIR = Path(__file__).resolve().parent / "reports"
GAP = 3.2  # export.arxiv.org 使用条款：任意两次请求间隔 >= 3s


def _fetch_html(arxiv_id: str, tries: int = 2, timeout: float = 40.0):
    """下载一篇 arXiv HTML；返回 (html, url, error)。httpx 延迟导入，离线 help 不报错。"""
    import httpx
    url = f"https://export.arxiv.org/html/{arxiv_id}"
    last = None
    for att in range(tries):
        try:
            r = httpx.get(url, timeout=timeout, follow_redirects=True,
                          headers={"User-Agent": "scholar-swarm-eval/0.1 (course project)"})
            if r.status_code == 200 and "ltx_page_content" in r.text:
                return r.text, url, None
            last = f"HTTP {r.status_code}"
        except Exception as e:  # noqa
            last = f"{type(e).__name__}: {str(e)[:120]}"
        if att + 1 < tries:
            time.sleep(GAP)
    return None, url, last


def deep_verify(run_dir: Path) -> dict:
    ev_path = run_dir / "evidence.json"
    if not ev_path.exists():
        sys.exit(f"找不到 {ev_path}")
    evs = json.loads(ev_path.read_text(encoding="utf-8"))
    rows = []
    for i, e in enumerate(evs):
        ax = (e.get("arxiv") or "").strip()
        if i > 0:
            time.sleep(GAP)  # 每篇之间保持间隔（首篇前也已在上一轮末尾间隔）
        if not ax:
            rows.append({"eid": e["eid"], "title": e["title"], "arxiv": None,
                         "status": "no_arxiv", "note": "无 arXiv 编号，无法独立回查全文"})
            continue
        html, url, err = _fetch_html(ax)
        if html is None:
            rows.append({"eid": e["eid"], "title": e["title"], "arxiv": ax,
                         "status": "download_failed", "note": err or "下载失败"})
            continue
        doc = parse_arxiv_html(html, url)
        found = bool(e.get("quote")) and quote_in_text(e.get("quote") or "", doc.full_text)
        rows.append({"eid": e["eid"], "title": e["title"], "arxiv": ax, "url": url,
                     "status": "found" if found else "missing",
                     "quote": e.get("quote"), "section_claimed": e.get("section"),
                     "note": "" if found else "下载成功，但短引在真实全文正文中逐字找不到（真实性失败）"})

    found = sum(1 for r in rows if r["status"] == "found")
    missing = sum(1 for r in rows if r["status"] == "missing")
    dl_fail = sum(1 for r in rows if r["status"] == "download_failed")
    no_ax = sum(1 for r in rows if r["status"] == "no_arxiv")
    checked = found + missing  # 成功下载并可回查的那部分
    summary = {
        "run_id": run_dir.name,
        "总证据数": len(rows),
        "成功下载并完成回查": checked,
        "短引在真实全文逐字命中": found,
        "短引在真实全文中找不到（真实性失败）": missing,
        "下载失败（技术限制，如实说明）": dl_fail,
        "无 arXiv 编号": no_ax,
        "深度可回查率（命中 / 成功下载）": round(found / checked, 4) if checked else None,
        "逐条": rows,
    }
    return summary


def render(summary: dict) -> None:
    print("=" * 80)
    print(f"证据回查忠实度校验 · 档二（深度回查原文） · run_id = {summary['run_id']}")
    print("=" * 80)
    for k, v in summary.items():
        if k == "逐条":
            continue
        print(f"  {k:<30} {v}")
    print("-" * 80)
    for r in summary["逐条"]:
        mark = {"found": "✔ 命中", "missing": "✘ 真实性失败", "download_failed": "· 下载失败", "no_arxiv": "· 无编号"}[r["status"]]
        print(f"  {r['eid']:<4} {mark:<12} {r['title'][:46]}")
    print("=" * 80)


def write_reports(summary: dict) -> tuple[Path, Path]:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    rid = summary["run_id"]
    jp = REPORT_DIR / f"deep_verify_{rid}.json"
    jp.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    r = summary["深度可回查率（命中 / 成功下载）"]
    lines = [f"# 深度回查忠实度（{rid}）", "",
             "| 指标 | 数值 |", "|---|---|",
             f"| 总证据数 | {summary['总证据数']} |",
             f"| 成功下载并完成回查 | {summary['成功下载并完成回查']} |",
             f"| 短引在真实全文逐字命中 | {summary['短引在真实全文逐字命中']} |",
             f"| 短引在真实全文中找不到 | {summary['短引在真实全文中找不到（真实性失败）']} |",
             f"| 下载失败（技术限制） | {summary['下载失败（技术限制，如实说明）']} |",
             f"| 深度可回查率 | {f'{r:.1%}' if r is not None else '—'} |", "",
             "| 证据 | 结果 | 标题 |", "|---|---|---|"]
    for x in summary["逐条"]:
        mark = {"found": "✔", "missing": "✘", "download_failed": "·", "no_arxiv": "·"}[x["status"]]
        lines.append(f"| {x['eid']} | {mark} {x['status']} | {x['title']} |")
    lines.append("")
    lines.append("> 独立于系统缓存重新下载 arXiv HTML 全文核验；下载失败与「找不到」分开记录，"
                 "不把技术限制误写成「不存在」。")
    mp = REPORT_DIR / f"deep_verify_{rid}.md"
    mp.write_text("\n".join(lines), encoding="utf-8")
    return jp, mp


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa
        pass
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    run_dir = Path(args[0]) if args else DEFAULT_RUN
    if not run_dir.is_absolute():
        run_dir = ROOT / run_dir
    summary = deep_verify(run_dir)
    render(summary)
    jp, mp = write_reports(summary)
    print(f"\n已写入：{jp}\n已写入：{mp}")


if __name__ == "__main__":
    main()
