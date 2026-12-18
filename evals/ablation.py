"""消融实验（自动评测 · 子模块 3，离线、基于真实运行记录）。

不重新烧钱跑 LLM，而是从一次运行落盘的 blackboard.json / evidence.json / coverage.json
里，按「分析员原始结论 vs 最终签发结论」回溯三个模块的边际贡献：

1) 红队审计层：正向候选草稿里，红队降级 / 驳回 / 通过各多少；短引逐字核验多少条。
2) 身份核验层：核验了多少人、确认了多少头衔；是否正确「防误标」。
3) 选择策略（大牛保底 / 随机抽查 / 按优先级）：各自贡献了多少条最终证据。

用法：
    python evals/ablation.py [runs/<run_id>]
输出：evals/reports/ablation_<run_id>.json / .md

口径说明（表述克制）：本工具只做「可回查的差异统计」，不夸大机制作用。例如本轮
红队 0 拦截，结论应如实写「本轮分析员输出已较克制，红队未触发降级」，而不是「红队拦下大量拔高」。
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = Path(__file__).resolve().parent / "reports"
DEFAULT_RUN = ROOT / "runs" / "chenlu3-1216-115102"

ISSUABLE = {"adoption", "extension", "positive_eval", "data_reuse", "baseline"}
STRENGTH = {"extension": 4, "adoption": 3, "positive_eval": 3, "data_reuse": 2, "baseline": 1,
            "background": 0, "negative": 0, "unclear": 0}
LABEL_ZH = {"adoption": "直接采用", "extension": "扩展改进", "positive_eval": "正面评价", "data_reuse": "复用数据/资源",
            "baseline": "对比基线", "background": "背景提及", "negative": "指出局限", "unclear": "无法判断"}


def ablation(run_dir: Path) -> dict:
    bb = json.loads((run_dir / "blackboard.json").read_text(encoding="utf-8"))
    evs = json.loads((run_dir / "evidence.json").read_text(encoding="utf-8"))
    cov = json.loads((run_dir / "coverage.json").read_text(encoding="utf-8"))
    drafts = bb.get("drafts") or {}

    # ---- 1) 红队审计层 ----
    positive = {aid: d for aid, d in drafts.items() if d["finding"].get("label") in ISSUABLE}
    issued_by_analyst = {e["analyst"]: e for e in evs}
    passed = downgraded = rejected = 0
    downgrade_cases = []
    for aid, d in positive.items():
        orig = d["finding"]["label"]
        if aid not in issued_by_analyst:
            rejected += 1
            downgrade_cases.append({"analyst": aid, "orig": orig, "final": "filtered", "title": d.get("title")})
        else:
            final = issued_by_analyst[aid]["label"]
            if STRENGTH.get(final, 0) < STRENGTH.get(orig, 0):
                downgraded += 1
                downgrade_cases.append({"analyst": aid, "orig": orig, "final": final, "title": d.get("title")})
            else:
                passed += 1
    quote_verified = sum(1 for e in evs for r in (e.get("audit") or []) if r.get("evidence_verified"))
    red_team = {
        "正向候选草稿": len(positive),
        "红队通过（pass）": passed,
        "红队降级": downgraded,
        "红队驳回（未签发）": rejected,
        "短引逐字核验通过": quote_verified,
        "降级案例": downgrade_cases,
        "结论口径": "红队本轮在 %d 条正向候选中 %s" % (
            len(positive),
            "未触发降级/驳回（分析员输出已较克制）" if (downgraded + rejected) == 0 else f"降级 {downgraded}、驳回 {rejected}"),
    }

    # ---- 2) 身份核验层 ----
    persons = bb.get("counts", {}).get("persons", 0)
    confirmed_titles = []
    for e in evs:
        for p in (e.get("prestige") or []):
            for t in p.get("titles") or []:
                confirmed_titles.append({"person": p["name"], "title": t["title"], "year": t.get("year")})
    # 高被引但无头衔的（防误标样本）：authors_detail 中 h/被引达标但 titles 为空
    no_title_high = []
    HI_H, HI_C = 50, 10000
    for e in evs:
        for a in (e.get("authors_detail") or []):
            if not (a.get("titles") or []) and ((a.get("h") or 0) >= HI_H or (a.get("cites") or 0) >= HI_C):
                no_title_high.append({"name": a["name"], "h": a.get("h"), "cites": a.get("cites"),
                                      "role": a.get("role"), "eid": e["eid"]})
    verifier = {
        "核验人数": persons,
        "确认头衔数": len(confirmed_titles),
        "确认头衔": confirmed_titles,
        "达高被引门槛但正确未标头衔": no_title_high,
        "结论口径": "核验 %d 人、确认头衔 %d 个%s" % (
            persons, len(confirmed_titles),
            "；并正确未把达被引门槛的共作者误标为官方头衔" if no_title_high else ""),
    }

    # ---- 3) 选择策略 ----
    pick = Counter()
    for e in evs:
        pr = e.get("pick_reason") or ""
        if "大牛保底" in pr or "知名学者优先" in pr:
            pick["大牛保底"] += 1
        elif "随机抽查" in pr:
            pick["随机抽查"] += 1
        else:
            pick["按优先级"] += 1
    sel = {
        "最终签发证据的来源分布": dict(pick),
        "结论口径": "大牛保底/随机抽查 贡献 %d/%d 条签发证据" % (
            pick["大牛保底"] + pick["随机抽查"], len(evs)),
    }

    summary = {"run_id": run_dir.name, "红队审计层": red_team, "身份核验层": verifier, "选择策略": sel}
    return summary


def render(s: dict) -> None:
    print("=" * 78)
    print(f"消融实验 · run_id = {s['run_id']}")
    print("=" * 78)
    for section in ("红队审计层", "身份核验层", "选择策略"):
        print(f"\n【{section}】")
        d = s[section]
        for k, v in d.items():
            if k in ("降级案例", "确认头衔", "达高被引门槛但正确未标头衔") or k.endswith("分布"):
                if isinstance(v, list) and v:
                    print(f"  {k}：")
                    for x in v[:8]:
                        print(f"      {json.dumps(x, ensure_ascii=False)[:120]}")
                elif isinstance(v, dict):
                    print(f"  {k}：{json.dumps(v, ensure_ascii=False)}")
                continue
            if k.startswith("结论口径"):
                print(f"  ✦ {v}")
            else:
                print(f"  {k:<22} {v}")
    print("=" * 78)


def write_report(s: dict) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    p = REPORT_DIR / f"ablation_{s['run_id']}.md"
    rt, vr, se = s["红队审计层"], s["身份核验层"], s["选择策略"]
    lines = [f"# 消融实验（{s['run_id']}）", "",
             "| 层 | 指标 | 数值 |", "|---|---|---|",
             f"| 红队审计 | 正向候选 / 通过 / 降级 / 驳回 | {rt['正向候选草稿']} / {rt['红队通过（pass）']} / {rt['红队降级']} / {rt['红队驳回（未签发）']} |",
             f"| 红队审计 | 短引逐字核验通过 | {rt['短引逐字核验通过']} |",
             f"| 身份核验 | 核验人数 / 确认头衔 | {vr['核验人数']} / {vr['确认头衔数']} |",
             f"| 选择策略 | 签发来源（保底/抽查/优先级） | {se['最终签发证据的来源分布']} |",
             "", f"> {rt['结论口径']}。", f"> {vr['结论口径']}。", f"> {se['结论口径']}。",
             "", "> 本消融为**离线回溯**（基于运行落盘的 blackboard.json 原始分析员草稿），"
             "不重新烧钱跑 LLM；口径保持克制，不夸大机制作用。"]
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa
        pass
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    run_dir = Path(args[0]) if args else DEFAULT_RUN
    if not run_dir.is_absolute():
        run_dir = ROOT / run_dir
    s = ablation(run_dir)
    render(s)
    jp = REPORT_DIR / f"ablation_{run_dir.name}.json"
    jp.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    mp = write_report(s)
    print(f"\n已写入：{jp}\n已写入：{mp}")


if __name__ == "__main__":
    main()
