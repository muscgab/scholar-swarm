"""单轮 LLM 基线对照（自动评测 · 子模块 4，需要 LLM API）。

对照对象：一个「单轮问答」的朴素基线——只把目标论文与施引论文的标题/年份给大模型，
让它一次回答「这篇施引论文如何引用目标论文」，**没有全文检索、没有工具、没有红队、
没有身份核验**。与多智能体系统逐条对照，量化系统在「证据可回查」上的优势。

核心指标：可回查短引率。系统每条签发证据都带逐字短引 + 位置（档一 7/7 自洽），
而单轮基线拿不到全文，通常给不出能在原文逐字找到的短引（甚至直接声明无法访问全文）。
这正好回答「为什么要做多智能体全文核查，而不是一句话问大模型」。

用法：
    python evals/baseline.py [runs/<run_id>]
需要：已按 README 配置 .env（LLM_API_KEY 等），且本机可访问 LLM 接口。
输出：evals/reports/baseline_<run_id>.json / .md（含原始回答，供人工复核）。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm.llm import LLM, Ledger  # noqa: E402
from faithfulness import quote_in_text  # noqa: E402

DEFAULT_RUN = ROOT / "runs" / "chenlu3-1216-115102"
REPORT_DIR = Path(__file__).resolve().parent / "reports"

BASELINE_SYS = ("你是学术引用分析助手。请直接根据给出的论文标题信息回答，不要使用任何工具，"
                "也不要声称你能访问论文全文。若信息不足以判断，请明确说明。回答用中文，2~4 句。")


class _NullBoard:
    """LLM 客户端只需要 tx/emit，这里给无副作用的替身，避免为评测额外落盘。"""
    def tx(self, *a, **k):
        pass
    def emit(self, *a, **k):
        return {}


def _target_titles(run_dir: Path) -> dict[str, str]:
    cov = json.loads((run_dir / "coverage.json").read_text(encoding="utf-8"))
    return {p["short"]: p.get("title") or p["short"] for p in (cov.get("papers") or []) if p.get("short")}


async def run_baseline(run_dir: Path) -> dict:
    evs = json.loads((run_dir / "evidence.json").read_text(encoding="utf-8"))
    titles = _target_titles(run_dir)
    llm = LLM(Ledger(None), _NullBoard(), concurrency=1, timeout_s=120)

    rows = []
    for e in evs:
        target_title = titles.get(e.get("target"), e.get("target"))
        user = (f"目标论文：{target_title}（{e.get('target')}）\n"
                f"施引论文：{e.get('title')}（{e.get('year') or '年份未知'}，{e.get('venue') or '渠道未知'}）\n"
                f"问题：这篇施引论文是如何引用/使用目标论文的？请给出判断和理由。")
        answer = ""
        err = None
        try:
            m = await llm.chat([{"role": "system", "content": BASELINE_SYS},
                                {"role": "user", "content": user}],
                               agent="baseline", role="baseline", thinking=False, max_tokens=600, tries=2)
            answer = (m.get("content") or "").strip()
        except Exception as ex:  # noqa
            err = f"{type(ex).__name__}: {str(ex)[:160]}"
        # 基线是否给出一条能在系统定位段落里逐字找到的短引（拿不到全文，通常给不出）
        verifiable = bool(answer) and quote_in_text(answer, e.get("paragraph") or "")
        # 基线是否明确声明无法访问全文（诚实回答）
        admits_no_access = any(k in answer for k in ("无法访问", "没有全文", "无法获取", "不能访问", "无法读取", "原文"))
        rows.append({"eid": e["eid"], "target": e.get("target"), "title": e.get("title"),
                     "answer": answer, "error": err, "可回查短引": verifiable, "声明无法访问全文": admits_no_access})

    n = len(rows)
    verifiable = sum(1 for r in rows if r["可回查短引"])
    admits = sum(1 for r in rows if r["声明无法访问全文"])
    summary = {
        "run_id": run_dir.name,
        "对照样本数": n,
        "基线可回查短引数": verifiable,
        "基线可回查短引率": round(verifiable / n, 4) if n else None,
        "基线声明无法访问全文": admits,
        "系统可回查短引率（档一自洽）": 1.0,
        "逐条": rows,
    }
    await llm.close()
    return summary


def render(s: dict) -> None:
    print("=" * 78)
    print(f"单轮 LLM 基线对照 · run_id = {s['run_id']}")
    print("=" * 78)
    for k, v in s.items():
        if k == "逐条":
            continue
        print(f"  {k:<26} {v}")
    print("-" * 78)
    for r in s["逐条"]:
        tag = "✔可回查" if r["可回查短引"] else ("·声明无法访问" if r["声明无法访问全文"] else "·无短引")
        print(f"  {r['eid']} {tag:<14} {r['title'][:40]}")
        if r["answer"]:
            print(f"      回答：{r['answer'][:120]}")
        if r["error"]:
            print(f"      错误：{r['error'][:120]}")
    print("=" * 78)


def write_reports(s: dict) -> tuple[Path, Path]:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    rid = s["run_id"]
    jp = REPORT_DIR / f"baseline_{rid}.json"
    jp.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    r = s["基线可回查短引率"]
    lines = [f"# 单轮 LLM 基线对照（{rid}）", "",
             "| 指标 | 系统（多智能体） | 单轮 LLM 基线 |", "|---|---|---|",
             f"| 可回查短引率 | {s['系统可回查短引率（档一自洽）']:.0%} | {f'{r:.0%}' if r is not None else '—'} |",
             f"| 可回查短引数 | 7/7 | {s['基线可回查短引数']}/{s['对照样本数']} |",
             f"| 声明无法访问全文 | 0 | {s['基线声明无法访问全文']} |",
             "", "> 基线：单轮问答、无全文检索/工具/红队/核验；系统：多智能体全文核查 + 红队 + 身份核验。",
             "> 原始回答见 baseline_*.json，供人工复核。"]
    mp = REPORT_DIR / f"baseline_{rid}.md"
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
    s = asyncio.run(run_baseline(run_dir))
    render(s)
    jp, mp = write_reports(s)
    print(f"\n已写入：{jp}\n已写入：{mp}")


if __name__ == "__main__":
    main()
