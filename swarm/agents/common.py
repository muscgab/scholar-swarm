"""智能体公共基础设施：标签体系、熔断统计、引文校验、初筛（Triage）、文档工具与 Commander 决策点。"""
from __future__ import annotations

import asyncio
import contextvars
import json
import re
import time
import unicodedata
import uuid

from ..locate import Doc, relocate_by_sentences
from ..prestige import PrestigeIndex, expand_abbrev_from_block, norm_name

LABELS = {
    "adoption": "直接采用其方法",
    "extension": "在其基础上扩展改进",
    "positive_eval": "明确正面评价",
    "data_reuse": "仅复用其数据/资源",
    "baseline": "作为对比基准",
    "background": "背景性或并列提及",
    "negative": "负面评价或指出局限",
    "unclear": "信息不足，无法判断",
}
POSITIVE = {"adoption", "extension", "positive_eval"}
STRENGTH = {"extension": 4, "adoption": 3, "positive_eval": 3, "data_reuse": 2, "baseline": 1,
            "background": 0, "negative": 0, "unclear": 0}


def weaker(a: str, b: str) -> str:
    return a if STRENGTH.get(a, 0) <= STRENGTH.get(b, 0) else b
ISSUABLE = POSITIVE | {"data_reuse", "baseline"}

RULES = """判定口径（必须遵守）：
- adoption：引用论文在自己的方法或系统里直接使用了目标论文的方法/模型/代码。
- extension：在目标论文方法上做修改、扩展或迁移，并在正文说明继承关系。
- positive_eval：正文对目标论文有明确褒义评价（如 effective、state-of-the-art、significantly improves），仅客观描述不算。
- data_reuse：只用了目标论文的数据集、评测或资源，没有采用方法。不得写成采用方法。
- baseline：在实验中把目标论文作为对比基线（计入 credit，报告中单独归类为“作为对比基准”，不混作正面评价）。如果引用的主旨是明确指出目标论文的缺陷或局限，而不只是报告其实验指标更低，应判为 negative 并过滤。
- background：在相关工作或引言中与其他工作并列、泛泛提及。
- negative：批评或明确指出其缺陷/局限。
- unclear：材料不足以判断。
表述克制：不得拔高；只能依据给出的原文；短引必须逐字摘自原文（英文原句片段）。"""


def _short(s, n=90):
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


# ---------------------------------------------------------------- 超时与失控保险（记录）

FUSE_KIND_ZH = {"steps": "轮数上限", "wallclock": "运行时间上限", "repeat": "防重复保护", "cap": "次数上限", "timeout": "超时"}


def record_fuse(b, scope: str, who: str, kind: str, detail: str) -> dict:
    """保护机制触发记录：写进 board.notes["fuses"]（报告“局限”展示），并记一条决策（Console 可见）。
    scope：agent / paper / run / web_search；kind：steps / wallclock / repeat / cap / timeout。"""
    rec = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "t": round(time.time() - b.t0, 1), "scope": scope, "who": who,
           "kind": kind, "detail": detail}
    b.notes.setdefault("fuses", []).append(rec)
    b.decision_trace(who if who in b.agents else "commander", f"保护机制（{FUSE_KIND_ZH.get(kind, kind)}）", detail,
                     {"scope": scope, "kind": kind, "fuse": True})
    return rec


def cfg_num(cfg: dict, key: str, default: float | None, *aliases: str) -> float | None:
    """读保护上限配置：按 key 与兼容别名查找；缺省用 default；显式设为 null 或 0 表示不设限制。"""
    for k in (key, *aliases):
        if k in cfg:
            v = cfg[k]
            return None if v in (None, 0) else float(v)
    return None if default in (None, 0) else float(default)


def llm_failed(b, who: str, err: Exception | str, scope: str = "agent"):
    """模型调用重试后仍失败：写入超时/保护记录与决策追踪，便于报告与 Console 透明追溯。"""
    e = str(err)
    is_to = ("超时" in e or "Timeout" in e or "timeout" in e)
    detail = f"模型调用超时，重试后仍失败：{e[:160]}" if is_to else f"模型调用失败（重试耗尽，改用备选方案）：{e[:160]}"
    record_fuse(b, scope, who, "timeout", detail)


def tool_sig(name: str, args: dict) -> str:
    """工具调用签名（不含 why），用于检测“同一工具同一参数”的重复调用。"""
    a = {k: (v.strip().lower() if isinstance(v, str) else v) for k, v in (args or {}).items() if k != "why"}
    return name + " " + json.dumps(a, ensure_ascii=False, sort_keys=True)


def _norm(s: str) -> str:
    s = (s or "").replace("’", "'").replace("“", '"').replace("”", '"').replace("–", "-").replace("—", "-")
    s = re.sub(r"\[\s*\d+(?:\s*[,–\-]\s*\d+)*\s*\]", " ", s)
    return " ".join(re.sub(r"[^\w]+", " ", s.lower()).split())


def quote_in_text(quote: str, text: str) -> bool:
    q = _norm(quote)
    if len(q) < 12:
        return False
    t = _norm(text)
    if q in t:
        return True
    parts = [p for p in re.split(r"\s*(?:…|\.\.\.)\s*", quote) if len(_norm(p)) >= 12]
    return bool(parts) and all(_norm(p) in t for p in parts)


# ---------------------------------------------------------------- 分诊

TRIAGE_SYS = f"""你是引用分诊员。根据施引论文的标题和引用证据，粗判它如何引用目标论文，并给出深读优先级。
引用证据有三种来源：Semantic Scholar 引用原句；在全文中定位到的引用所在句与段落（附章节名，「」内为引用所在句）；两者都没有时只有标题。
{RULES}
只输出 JSON：{{"guess": 上述英文标签之一, "priority": 0-100 的整数（越可能是采用/扩展/正面评价/复用数据/对比基线越高；只有标题时按标题相关度给中低分）, "reason": "不超过 30 字的中文理由"}}"""

TRIAGE_BUDGET = 1500       # 每篇分诊证据的 token 上限（估计值）
LOC_MAX_TOK = 150          # 全文定位：每处所在句 + 段落窗口的上限
KEY_RE = re.compile(r"\b(adopt\w*|use[sd]?|using|utiliz\w*|employ\w*|leverag\w*|based on|build(?:s|ing)? (?:up)?on|built (?:up)?on|"
                    r"extend\w*|extension|follow\w*|fine-?tun\w*|initiali[sz]\w*|baselines?|backbone|inspired by|appl(?:y|ied|ies))\b", re.I)


def est_tokens(s: str) -> int:
    s = s or ""
    cjk = sum(1 for c in s if "\u4e00" <= c <= "\u9fff")
    return int(cjk + (len(s) - cjk) / 4 + 0.5)


def clean_contexts(ctx: list[str]) -> tuple[list[str], int]:
    """去掉少于 40 字符的碎片、重复句、被其他原句包含的句子；返回（保留的原句，去掉的条数）。"""
    items = [re.sub(r"\s+", " ", c or "").strip() for c in ctx]
    items = [c for c in items if len(c) >= 40]
    norms = [_norm(c) for c in items]
    keep = []
    for i, c in enumerate(items):
        n = norms[i]
        if n in norms[:i]:
            continue
        if any(j != i and n != norms[j] and n in norms[j] for j in range(len(items))):
            continue
        keep.append(c)
    return keep, len(ctx) - len(keep)


def budget_select(texts: list[str], budget: int = TRIAGE_BUDGET) -> tuple[list[int], bool]:
    """总量超预算时：先保留含采用/使用/扩展/基线等词的，再按原顺序补足；输出仍按原顺序。"""
    if sum(est_tokens(t) for t in texts) <= budget:
        return list(range(len(texts))), False
    kw = [i for i, t in enumerate(texts) if KEY_RE.search(t)]
    order = kw + [i for i in range(len(texts)) if i not in kw]
    chosen, used = set(), 0
    for i in order:
        t = est_tokens(texts[i])
        if used + t > budget and chosen:
            continue
        chosen.add(i)
        used += t
    return sorted(chosen), True


def para_window(paragraph: str, sentence: str, max_tok: int = LOC_MAX_TOK) -> str:
    """以引用所在句为中心截取段落窗口（约 max_tok tokens），所在句用「」标出。"""
    maxc = max_tok * 4
    p = re.sub(r"\s+", " ", paragraph or "").strip()
    s = re.sub(r"\s+", " ", sentence or "").strip()
    i = p.find(s[:80]) if s else -1
    if i < 0:
        return (s or p)[:maxc]
    j = i + len(s)
    if len(p) > maxc:
        a = max(0, min(i - (maxc - (j - i)) // 2, len(p) - maxc))
        b = min(len(p), a + maxc)
    else:
        a, b = 0, len(p)
    w = p[a:i] + "「" + p[i:min(j, b)] + "」" + p[min(j, b):b]
    return ("…" if a > 0 else "") + w + ("…" if b < len(p) else "")


def located_snippets(info: dict, pdf: bool = False) -> list[str]:
    """把 locate() 的结果转成分诊证据：每处“章节 + 所在句与段落窗口”，引用标记优先于表格与单纯提及。
    PDF 的章节名是规则推断的（实测 9 篇中 1 篇标错），标“PDF 推断，可能不准”。"""
    rank = {"cite": 0, "table": 1}
    occ = sorted(info.get("occurrences") or [], key=lambda o: rank.get(o.get("kind"), 2))
    out = []
    for o in occ:
        if o.get("kind") == "table":
            body = (o.get("paragraph", "") + "；" + o.get("sentence", ""))[: LOC_MAX_TOK * 4]
        else:
            body = para_window(o.get("paragraph", ""), o.get("sentence", ""))
        sec = o.get('section') or '未识别章节'
        via = f"；{o['via']}" if o.get("via") and o["via"] != "参考文献编号" else ""
        out.append(f"[{sec}{'（PDF 推断，可能不准）' if pdf else ''}{via}] {body}")
    return out


def _mnorm(s: str) -> str:
    return _norm(unicodedata.normalize("NFKC", s or ""))  # NFKC：把 PDF 里的连字 ﬁ/ﬂ 还原成 fi/fl


def triage_evidence(item: dict) -> dict:
    """组装分诊证据并统计来源与长度（不调用模型）。"""
    raw = item.get("contexts") or []
    kept, dropped = clean_contexts(raw)
    loc = item.get("_located") or []
    matched = unmatched = 0
    if kept and loc:  # 两者合并：全文里找得到的原句用带章节的定位版本；找不到的原句照样保留并标注
        lnorm = _mnorm(" ".join(loc))
        extra = [c for c in kept if _mnorm(c)[:60] not in lnorm]
        matched, unmatched = len(kept) - len(extra), len(extra)
        pool = loc + [f"[S2 原句，全文未定位到] {c}" for c in extra]
        idx, cut = budget_select(pool)
        lines, src, loc_n = [pool[i] for i in idx], "S2 原句 + 全文定位", sum(1 for i in idx if i < len(loc))
    elif kept:
        idx, cut = budget_select(kept)
        lines, src, loc_n = [kept[i] for i in idx], "S2 原句", 0
    elif loc:
        idx, cut = budget_select(item["_located"])
        lines, src, loc_n = [item["_located"][i] for i in idx], "全文定位", len(idx)
    else:
        lines, src, loc_n, cut = [], "仅标题（无原句）", 0, False
    text = "\n".join(f"- {x}" for x in lines)
    return {"source": src, "s2_raw": len(raw), "s2_kept": len(kept), "s2_dropped": dropped,
            "s2_used": (len(lines) - loc_n) if kept and loc else (len(lines) if kept else 0),
            "s2_matched_in_fulltext": matched, "s2_unmatched": unmatched,
            "located": loc_n, "located_total": len(item.get("_located") or []), "budget_cut": cut,
            "locate_note": item.get("_locate_note"), "tokens": est_tokens(text), "text": text}


async def triage(llm, board, target: dict, item: dict, agent: str = "triage") -> dict:
    p = item["citingPaper"]
    ev = triage_evidence(item)
    head = {"S2 原句": f"S2 引用原句（共 {ev['s2_raw']} 条，去重去碎片后 {ev['s2_kept']} 条，给出 {ev['s2_used']} 条）",
            "全文定位": f"全文定位到的引用处（共 {ev['located_total']} 处，给出 {ev['located']} 处）",
            "S2 原句 + 全文定位": (f"全文定位到的引用处（共 {ev['located_total']} 处，给出 {ev['located']} 处）；"
                                 f"S2 原句 {ev['s2_kept']} 条中 {ev['s2_matched_in_fulltext']} 条已含在定位段落里，"
                                 f"另 {ev['s2_unmatched']} 条全文未定位到、照样附上"),
            "仅标题（无原句）": "无原句：S2 没有引用原句，也拿不到可定位的全文"}[ev["source"]]
    user = (f"目标论文：{target['title']}（{target['short']}）\n施引论文：{p.get('title')}（{p.get('year')}，{p.get('venue') or '未知渠道'}）\n"
            f"{head}：\n{ev['text'] or '（无）'}")
    try:
        r = await llm.json_call(TRIAGE_SYS, user, agent=agent, role="triage", thinking=False, max_tokens=1200)
    except RuntimeError as e:
        llm_failed(board, agent, e)
        r = {"guess": "unclear", "priority": 10, "reason": "分诊调用失败", "error": str(e)[:160]}
    r["guess"] = r.get("guess") if r.get("guess") in LABELS else "unclear"
    try:
        r["priority"] = max(0, min(100, int(r.get("priority", 0))))
    except (TypeError, ValueError):
        r["priority"] = 0
    if ev["source"] == "仅标题（无原句）":
        r["note"] = "无原句"
        r["reason"] = "无原句；" + str(r.get("reason") or "")
    r["evidence"] = {k: v for k, v in ev.items() if k != "text"}
    r["_text"] = ev["text"]
    return r


def _tool(name, desc, props, req):
    props = props | {"why": {"type": "string", "description": "一句中文：为什么要做这一步"}}
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": req + ["why"]}}}


DOC_TOOLS = [
    _tool("expand_context", "读取某个段落及其前后 k 段", {"para": {"type": "integer"}, "k": {"type": "integer"}}, ["para"]),
    _tool("read_section", "读取标题包含关键词的章节（如 Experiments、Method）", {"keyword": {"type": "string"}}, ["keyword"]),
    _tool("search_text", "在全文（含表格）中搜索关键词，返回上下文片段", {"pattern": {"type": "string"}}, ["pattern"]),
]  # expand_context / read_section / search_text：分析员与审计员共用
TOOL_OUT_MAX = 30000   # 单次工具返回的字符上限（DeepSeek 上下文足够，只防极端长章节）
FUSE_NOTE = "失控保险：正常情况下不会触发；模型反复调用工具不提交时才强制收尾"


def doc_tool(b, aid: str, d: Doc | None, name: str, args: dict, why: str) -> str | None:
    """执行读原文工具；不是读原文工具时返回 None。"""
    if name == "expand_context":
        if not d:
            return "没有全文，无法扩展。"
        try:
            i = int(args.get("para", 0))
            k = max(1, min(20, int(args.get("k", 2) or 2)))
        except (TypeError, ValueError):
            return "参数错误：para 和 k 必须是整数。"
        b.status(aid, "working", f"补读第 {i} 段前后")
        b.decision_trace(aid, "补读上下文", why, {"para": i})
        return d.neighbors(i, k, limit=TOOL_OUT_MAX)
    if name == "read_section":
        if not d:
            return "没有全文。"
        kw = args.get("keyword", "")
        b.status(aid, "working", f"读章节：{kw}")
        b.decision_trace(aid, "读章节", why, {"keyword": kw})
        return d.section_text(kw, limit=TOOL_OUT_MAX)
    if name == "search_text":
        if not d:
            return "没有全文。"
        pat = args.get("pattern", "")
        b.status(aid, "working", f"全文搜索：{pat}")
        hits = d.search(pat, n=20, width=300)
        return "\n---\n".join(hits) if hits else "未找到。"
    return None


def analyst_node(ctx, item: dict, tri: dict) -> tuple[str, dict]:
    """分析员节点的标签与信息（排队时预先生成节点与开工时生成共用）。"""
    p = item["citingPaper"]
    return _short(p.get("title"), 60), {"paper": p.get("title"), "year": p.get("year"), "venue": p.get("venue"),
                                         "arxiv": (p.get("externalIds") or {}).get("ArXiv"), "triage": tri,
                                         "pick_reason": item.get("_pick_reason"), "target": ctx.target["short"]}


# ---------------------------------------------------------------- Commander 决策点

CMD_SYS = """你是总控 Commander，只做全局决策，不判断单篇证据（单篇分歧由 Arbiter 终裁）。依据给出的汇总表决策，理由必须引用表中的数字。只输出 JSON。"""


async def commander_quota(llm, summary: dict, bounds: list[int], board=None) -> dict:
    user = (f"分诊汇总：{json.dumps(summary, ensure_ascii=False)}\n请决定本篇代表作按优先级深读的名额（{bounds[0]}–{bounds[1]} 之间的整数；初判正向必读与大牛保底的论文另算，不占名额），"
            "不设花费上限，不要以省钱为由压低名额；并说明理由。输出 {\"quota\": 整数, \"rationale\": \"不超过 80 字中文\"}")
    try:
        j = await llm.json_call(CMD_SYS, user, agent="commander", role="commander", thinking=True, max_tokens=2500)
    except RuntimeError as e:
        if board is not None:
            llm_failed(board, "commander", e, scope="paper")
        hi = summary.get("评分>=60") if "评分>=60" in summary else summary.get("优先级>=60")
        readable = summary.get("取到全文、可分析", summary.get("可取得全文"))
        base = hi if isinstance(hi, int) and hi > 0 else (readable if isinstance(readable, int) and readable > 0 else bounds[0])
        q = max(bounds[0], min(bounds[1], base))
        return {"quota": q, "fallback": True,
                "rationale": f"定名额模型调用失败，按规则兜底取 {q}（分诊优先级>=60 共 {hi} 篇，范围 {bounds[0]}–{bounds[1]}）"}
    try:
        q = int(j.get("quota"))
    except (TypeError, ValueError):
        q = bounds[1]
    return {"quota": max(bounds[0], min(bounds[1], q)), "rationale": j.get("rationale", "")}


async def commander_stop(llm, coverage: dict, board=None) -> dict:
    user = (f"当前覆盖与花费（不设花费上限，不要以省钱为由停止或减少深读）：{json.dumps(coverage, ensure_ascii=False)}\n"
            "请决定是否结束本次调研。调研目标：尽可能多地找到给代表作高度认可的引用者，尤其是有头衔的知名学者；"
            "有效引用只有五类：采用、扩展、正面评价、复用数据、作为对比基准（前三类价值更高）；"
            "背景性或并列提及、负面评价、信息不足的论文即使作者是知名学者也不会收录，追加它们找不到 credit。\n"
            "按预期收益决定，不要只因为还有剩余就全部追加，也不要只看分数档：逐篇对照剩余论文的初筛类型分布、优先级分档、"
            "作者撞头衔名单与高被引的篇数，“各轮收效”里已做轮次的实际产出（收录率、核心正向数、新出现的头衔学者数），"
            "以及“首轮随机抽查收效”（随机抽的低分论文深读后实际收录了多少，是判断低分段值不值得读的直接证据）。"
            "预期收益明显下降的可以停止，或只追加其中一部分。\n"
            "追加时给出篇数与选取方式：priority（按初筛评分从高到低）、vip_first（作者疑似知名学者且初筛属有效引用的优先）、"
            "positive_first（初筛判为采用/扩展/正面评价的优先）；vip_first 只会先取“作者疑似知名学者且初筛属五类有效引用”的篇数，其余疑似知名学者的论文大多读了也不会收录。同时列出需要写进报告的未知事项。\n"
            "输出 {\"stop\": true/false, \"analysis\": \"不超过 160 字中文，逐篇说明剩余论文的预期收益与已做轮次的收效，引用表中数字\", "
            "\"reason\": \"不超过 80 字中文结论\", \"extra\": {\"代表作简称\": {\"n\": 篇数, \"focus\": \"priority|vip_first|positive_first\"}}, "
            "\"unknowns\": [\"…\"]}")
    try:
        # 信息变多后推理更长：实测 2500 会被截断（finish=length）后重试，调到 4000
        return await llm.json_call(CMD_SYS, user, agent="commander", role="commander", thinking=True, max_tokens=4000)
    except RuntimeError as e:
        if board is not None:
            llm_failed(board, "commander", e, scope="run")
        return {"stop": True, "extra": {}, "fallback": True,
                "reason": "停止决策模型调用失败，按规则兜底停止本次调研并保留已有结果",
                "unknowns": ["结束决策时模型调用失败，未评估是否需要追加深读"]}
