"""引用意图分类评测（自动评测 · 子模块 2）。

把系统的引用意图分类结果（8 类：adoption/extension/positive_eval/data_reuse/baseline/
background/negative/unclear）与人工标注的 gold 集对比，量化分类的精确率/召回率/F1。

两个子命令：
    prepare   把深读论文（签发证据 + 被过滤论文）连同系统判定的标签、短引、理由导出成
              待标注模板 evals/reports/intent_gold_template.json，人工在 gold_label 字段填真实标签。
    score     读人工填好的 gold 文件，与系统标签比对，输出混淆矩阵与各类 P/R/F1。

用法：
    python evals/intent_bench.py prepare [runs/<run_id>] [--n 40]
    python evals/intent_bench.py score evals/reports/intent_gold_<run_id>.json

说明：gold 集建议优先把 7 条签发证据全部标上，再从被过滤论文里按比例抽 20~30 条
（background/baseline/unclear 居多），保证各类别都有样本。
"""
from __future__ import annotations

import json
import random
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = Path(__file__).resolve().parent / "reports"
DEFAULT_RUN = ROOT / "runs" / "chenlu3-1216-115102"

LABELS = ["adoption", "extension", "positive_eval", "data_reuse", "baseline", "background", "negative", "unclear"]
LABEL_ZH = {"adoption": "直接采用", "extension": "扩展改进", "positive_eval": "正面评价", "data_reuse": "复用数据/资源",
            "baseline": "对比基线", "background": "背景提及", "negative": "指出局限", "unclear": "无法判断"}


def _make_key(eid=None, title=None, year=None, venue=None) -> str:
    """为每条论文生成稳定唯一键：优先 eid，其次 title+year+venue 组合。
    用于 prepare 输出和 score 比对，避免仅按 title 建索引导致的同题名错配。"""
    if eid:
        return f"eid:{eid}"
    parts = [t for t in ((title or "").strip(), str(year) if year is not None else "", (venue or "").strip()) if t]
    return "|".join(parts) if parts else ""


def _collect(run_dir: Path) -> list[dict]:
    evs = json.loads((run_dir / "evidence.json").read_text(encoding="utf-8"))
    cov = json.loads((run_dir / "coverage.json").read_text(encoding="utf-8"))
    rows = []
    for e in evs:
        eid = e["eid"]
        title, year, venue = e["title"], e.get("year"), e.get("venue")
        rows.append({"src": "issued", "key": _make_key(eid, title, year, venue),
                     "eid": eid, "title": title, "year": year, "venue": venue,
                     "arxiv": e.get("arxiv"), "url": e.get("url"),
                     "system_label": e["label"], "system_label_zh": e.get("label_zh"),
                     "quote": e.get("quote"), "section": e.get("section"), "rationale": e.get("rationale")})
    for d in (cov.get("filtered") or []):
        title, year, venue = d.get("title"), d.get("year"), d.get("venue")
        rows.append({"src": "filtered", "key": _make_key(None, title, year, venue),
                     "eid": None, "title": title, "year": year, "venue": venue,
                     "arxiv": None, "url": None,
                     "system_label": d.get("label"), "system_label_zh": LABEL_ZH.get(d.get("label")),
                     "quote": d.get("quote"), "section": d.get("section"), "rationale": d.get("rationale")})
    return rows


def prepare(run_dir: Path, n: int) -> Path:
    rows = _collect(run_dir)
    issued = [r for r in rows if r["src"] == "issued"]
    filtered = [r for r in rows if r["src"] == "filtered"]
    random.Random(7).shuffle(filtered)
    # 保证签发证据全进 gold 集，再从 filtered 按需抽
    sample = issued + filtered[: max(0, n - len(issued))]
    random.Random(7).shuffle(sample)
    for r in sample:
        r["gold_label"] = ""  # 人工填：adoption/extension/positive_eval/data_reuse/baseline/background/negative/unclear
    out = {"run_id": run_dir.name, "labels": LABELS, "label_zh": LABEL_ZH,
           "说明": "请人工在每条的 gold_label 填真实引用意图（labels 之一）；只填你有把握的，其余留空。",
           "items": sample}
    p = REPORT_DIR / f"intent_gold_{run_dir.name}.json"
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"已生成待标注模板：{p}（共 {len(sample)} 条：签发 {len(issued)} + 过滤 {len(sample) - len(issued)}）")
    print("请人工填 gold_label 后再运行：python evals/intent_bench.py score " + str(p))
    return p


def score(gold_path: Path) -> dict:
    g = json.loads(gold_path.read_text(encoding="utf-8"))
    items = [it for it in g["items"] if it.get("gold_label") in LABELS]
    if not items:
        sys.exit("gold 文件里没有可用的 gold_label（应为 labels 之一）")

    # 1) 兼容检查：所有条目是否都有稳定 key？如果有任何条目缺失 key，回退到 title 索引但要做重复检测
    use_key = all(it.get("key") for it in g["items"])
    if not use_key:
        print(f"⚠ gold 文件 {gold_path.name} 含旧格式条目（无 key 字段），将回退到 title 索引。", file=sys.stderr)

    if use_key:
        sys_label = {it["key"]: it["system_label"] for it in g["items"]}
        y_true = [it["gold_label"] for it in items]
        y_pred = [sys_label[it["key"]] for it in items]
    else:
        # 旧格式：用 title 建索引，但必须先做重复检测——若存在同题名不同论文会导致覆盖错配
        title_counts: Counter = Counter((it.get("title") or "").strip() for it in g["items"])
        dup_titles = [t for t, c in title_counts.items() if c > 1 and t]
        if dup_titles:
            msg = (f"❌ gold 文件里存在 {len(dup_titles)} 组重题名（例如：{dup_titles[0][:80]}），"
                   f"仅按 title 索引会导致系统标签错配。建议重新运行 prepare 生成带 key 字段的新模板。")
            print(msg, file=sys.stderr)
            sys.exit(msg)
        sys_label = {it["title"]: it["system_label"] for it in g["items"]}
        y_true = [it["gold_label"] for it in items]
        y_pred = [sys_label[it["title"]] for it in items]

    # 混淆矩阵
    cm = {a: Counter() for a in LABELS}
    for t, p in zip(y_true, y_pred):
        cm[t][p] += 1

    def prf(cls):
        tp = cm[cls][cls]
        fp = sum(cm[t][cls] for t in LABELS if t != cls)
        fn = sum(cm[cls][p] for p in LABELS if p != cls)
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
        return {"precision": prec, "recall": rec, "f1": f1, "support": tp + fn}

    per_cls = {c: prf(c) for c in LABELS if prf(c)["support"] > 0}
    acc = sum(1 for t, p in zip(y_true, y_pred) if t == p) / len(items)
    macro_f1 = sum(v["f1"] for v in per_cls.values()) / len(per_cls) if per_cls else 0.0
    # micro：把各类 TP 求和
    tp_all = sum(cm[c][c] for c in LABELS)
    micro_f1 = tp_all / len(items)  # 多分类 micro-F1 == accuracy

    summary = {"gold_file": gold_path.name, "标注样本数": len(items),
               "准确率": round(acc, 4), "macro-F1": round(macro_f1, 4), "micro-F1": round(micro_f1, 4),
               "各类": {c: {k: round(v[k], 4) for k in ("precision", "recall", "f1")} | {"support": v["support"]}
                        for c, v in per_cls.items()},
               "混淆矩阵": {c: dict(cm[c]) for c in LABELS}}
    return summary


def _render(summary: dict) -> None:
    print("=" * 78)
    print(f"引用意图分类评测 · {summary['gold_file']}")
    print("=" * 78)
    print(f"  标注样本 {summary['标注样本数']} 条 · 准确率 {summary['准确率']:.1%} · "
          f"macro-F1 {summary['macro-F1']:.1%} · micro-F1 {summary['micro-F1']:.1%}")
    print("-" * 78)
    print(f"{'类别':<14}{'精确率':>8}{'召回率':>8}{'F1':>8}{'样本':>6}")
    for c, v in summary["各类"].items():
        print(f"{LABEL_ZH.get(c, c):<14}{v['precision']:>8.1%}{v['recall']:>8.1%}{v['f1']:>8.1%}{v['support']:>6}")
    print("=" * 78)


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa
        pass
    argv = sys.argv[1:]
    if not argv or argv[0] not in ("prepare", "score"):
        sys.exit("用法：python evals/intent_bench.py prepare [run_dir] [--n 40] | score <gold.json>")
    cmd = argv[0]
    # 手动解析：位置参数与 --n 的值分开
    n, pos = 40, []
    i = 1
    while i < len(argv):
        if argv[i] == "--n" and i + 1 < len(argv):
            n = int(argv[i + 1]); i += 2
        elif not argv[i].startswith("--"):
            pos.append(argv[i]); i += 1
        else:
            i += 1
    if cmd == "prepare":
        run_dir = Path(pos[0]) if pos else DEFAULT_RUN
        if not run_dir.is_absolute():
            run_dir = ROOT / run_dir
        prepare(run_dir, n)
    else:
        s = score(Path(pos[0]))
        _render(s)
        out = Path(pos[0]).with_name("intent_result.json")
        out.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写入：{out}")


if __name__ == "__main__":
    main()
