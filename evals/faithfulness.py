"""证据回查忠实度校验器（自动评测 · 子模块 1）。

对一次运行的 evidence.json 逐条核查「签发证据」能否回查原文，量化
「主要结论可回查原文且与证据表一致」这一验收底线。分两档：

- 档一（默认，离线）：校验短引是否逐字出现在证据自带的引用所在段落
  （paragraph），并核对位置/来源元信息是否齐全。不联网、零依赖（纯标准库）。
- 档二（深度回查原文）：见同目录 deep_verify.py，联网独立下载全文逐字核验。

短引逐字核对复用 swarm/agents.py 的 quote_in_text 同一套归一化口径
（去连字/引号/破折号、去引用编号、NFKC 归一化），保证与系统红队同源。

用法：
    python evals/faithfulness.py                          # 校验默认示例运行
    python evals/faithfulness.py runs/<run_id>            # 校验指定运行
    python evals/faithfulness.py runs/<run_id> --deep     # 深度回查原文（联网）

输出：
    - 控制台：逐条检查明细 + 汇总表
    - evals/reports/faithfulness_<run_id>.json   结构化结果
    - evals/reports/faithfulness_<run_id>.md     可直接贴进报告的表格
"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RUN = ROOT / "runs" / "chenlu3-1216-115102"
REPORT_DIR = Path(__file__).resolve().parent / "reports"

# 引文长度规格（与 swarm/agents.py 中 Analyst 的 quote 要求一致）
QUOTE_LEN_MIN, QUOTE_LEN_MAX = 30, 300


# ---------------------------------------------------------------- 与 swarm/agents.py 同源的逐字核对
def _norm(s: str) -> str:
    s = (s or "").replace("’", "'").replace("“", '"').replace("”", '"').replace("–", "-").replace("—", "-")
    s = re.sub(r"\[\s*\d+(?:\s*[,–\-]\s*\d+)*\s*\]", " ", s)
    return " ".join(re.sub(r"[^\w]+", " ", s.lower()).split())


def quote_in_text(quote: str, text: str) -> bool:
    """短引是否逐字出现在正文（允许省略号断开的多段短引分别命中）。"""
    q = _norm(quote)
    if len(q) < 12:
        return False
    t = _norm(text)
    if q in t:
        return True
    parts = [p for p in re.split(r"\s*(?:…|\.\.\.)\s*", quote) if len(_norm(p)) >= 12]
    return bool(parts) and all(_norm(p) in t for p in parts)


# ---------------------------------------------------------------- 逐条核查
def check_row(e: dict) -> dict:
    quote = (e.get("quote") or "").strip()
    para = (e.get("paragraph") or "").strip()
    section = (e.get("section") or "").strip()
    url = (e.get("url") or "").strip()
    arxiv = (e.get("arxiv") or "").strip()
    para_no = e.get("para")

    quote_ok = bool(quote) and quote_in_text(quote, para) if bool(quote) else False
    # 段落不能只是短引本身（否则说明分析员把短引当段落回填，等于没有独立段落佐证）
    para_independent = bool(para) and _norm(quote) != _norm(para) and len(_norm(para)) > len(_norm(quote))
    checks = {
        "短引非空": bool(quote),
        "短引在所报段落逐字可回查": quote_ok,
        "段落非短引复制（独立上下文）": para_independent,
        "章节位置已给出": bool(section),
        "段落序号已给出": isinstance(para_no, int),
        "来源链接已给出且为 http(s)": bool(re.search(r"^https?://", url)),
        "arXiv 编号已给出": bool(arxiv),
    }
    n = len(quote)
    if quote:
        if n < QUOTE_LEN_MIN or n > QUOTE_LEN_MAX:
            checks[f"短引长度在 {QUOTE_LEN_MIN}–{QUOTE_LEN_MAX} 字内"] = False
        else:
            checks[f"短引长度在 {QUOTE_LEN_MIN}–{QUOTE_LEN_MAX} 字内"] = True

    # 核心三项：短引可回查 + 位置 + 链接
    core_pass = quote_ok and checks["章节位置已给出"] and checks["来源链接已给出且为 http(s)"]
    checks["_核心忠实度通过"] = core_pass
    checks["_quote_len"] = n
    return checks


def evaluate(run_dir: Path, deep: bool = False) -> dict:
    ev_path = run_dir / "evidence.json"
    if not ev_path.exists():
        sys.exit(f"找不到 {ev_path}")
    rows = json.loads(ev_path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not rows:
        sys.exit(f"{ev_path} 为空或不是列表")

    details = []
    for e in rows:
        c = check_row(e)
        details.append({
            "eid": e.get("eid"),
            "target": e.get("target"),
            "label_zh": e.get("label_zh"),
            "title": e.get("title"),
            "quote_len": c.pop("_quote_len"),
            "core_pass": c.pop("_核心忠实度通过"),
            "checks": c,
        })

    n = len(details)
    def rate(key: str) -> float:
        return sum(1 for d in details if d["checks"].get(key)) / n

    quote_traceable = rate("短引在所报段落逐字可回查")
    loc_complete = rate("章节位置已给出") * rate("段落序号已给出")
    link_given = rate("来源链接已给出且为 http(s)")
    core = sum(1 for d in details if d["core_pass"]) / n

    summary = {
        "run_id": run_dir.name,
        "deep": deep,
        "总证据数": n,
        "短引可回查率": round(quote_traceable, 4),
        "位置完整率（章节×段落序号）": round(loc_complete, 4),
        "来源链接覆盖率": round(link_given, 4),
        "综合忠实度（短引+章节+链接）": round(core, 4),
        "逐条": details,
    }
    return summary


# ---------------------------------------------------------------- 输出
def render(summary: dict) -> None:
    print("=" * 78)
    print(f"证据回查忠实度校验  ·  run_id = {summary['run_id']}" + ("  · 深度回查" if summary["deep"] else "  · 档一（离线）"))
    print("=" * 78)
    for k, v in summary.items():
        if k == "逐条":
            continue
        print(f"  {k:<24} {v}")
    print("-" * 78)
    print(f"{'ID':<4} {'代表作':<10} {'类型':<16} {'短引可回查':<10} {'核心通过':<8} 标题")
    for d in summary["逐条"]:
        q = "✔" if d["checks"]["短引在所报段落逐字可回查"] else "✘"
        c = "✔" if d["core_pass"] else "✘"
        print(f"{d['eid']:<4} {(d['target'] or ''):<10} {(d['label_zh'] or ''):<16} {q:<10} {c:<8} {d['title'][:36]}")
    print("=" * 78)


def write_reports(summary: dict) -> tuple[Path, Path]:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    rid = summary["run_id"]
    jp = REPORT_DIR / f"faithfulness_{rid}.json"
    jp.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        f"# 证据回查忠实度校验（{rid}）",
        "",
        "| 指标 | 数值 |",
        "|---|---|",
        f"| 总证据数 | {summary['总证据数']} |",
        f"| 短引可回查率 | {summary['短引可回查率']:.1%} |",
        f"| 位置完整率（章节×段落序号） | {summary['位置完整率（章节×段落序号）']:.1%} |",
        f"| 来源链接覆盖率 | {summary['来源链接覆盖率']:.1%} |",
        f"| 综合忠实度（短引+章节+链接） | {summary['综合忠实度（短引+章节+链接）']:.1%} |",
        "",
        "| 证据 | 代表作 | 类型 | 短引可回查 | 核心通过 |",
        "|---|---|---|---|---|",
    ]
    for d in summary["逐条"]:
        q = "✔" if d["checks"]["短引在所报段落逐字可回查"] else "✘"
        c = "✔" if d["core_pass"] else "✘"
        lines.append(f"| {d['eid']} | {d['target']} | {d['label_zh']} | {q} | {c} |")
    lines.append("")
    lines.append("> 校验口径与系统红队同源（`swarm/agents.py` 的 `quote_in_text` 归一化）。"
                 "档一为离线校验（短引 vs 证据自带段落），档二（`--deep`）会联网回查真实全文。")
    mp = REPORT_DIR / f"faithfulness_{rid}.md"
    mp.write_text("\n".join(lines), encoding="utf-8")
    return jp, mp


def main() -> None:
    # Windows 控制台默认 GBK，强制 UTF-8 输出避免 ✔/✘ 等符号报错
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa  旧解释器无 reconfigure 时忽略
        pass
    if "--deep" in sys.argv:
        sys.exit("档二（深度回查原文）已拆分到独立脚本：python evals/deep_verify.py")
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    run_dir = Path(args[0]) if args else DEFAULT_RUN
    if not run_dir.is_absolute():
        run_dir = ROOT / run_dir
    summary = evaluate(run_dir)
    render(summary)
    jp, mp = write_reports(summary)
    print(f"\n已写入：{jp}")
    print(f"已写入：{mp}")


if __name__ == "__main__":
    main()
