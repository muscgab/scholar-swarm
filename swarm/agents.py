"""智能体：分诊、引用分析（Analyst）、身份核验（Verifier）、红队审计（Auditor）、Commander 决策点、报告撰写。

所有智能体都通过 Board 发事件：spawn / status / say / msg / board，供 Console 画网图。
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import re
import unicodedata
import time
import uuid

from .locate import Doc, relocate_by_sentences
from .prestige import PrestigeIndex, expand_abbrev_from_block, norm_name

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


# ---------------------------------------------------------------- 身份核验（共享服务，支持多轮网页工具核验与缓存升级）

VERIFY_SYS = """你是身份核验官。判断“施引论文里的某位作者”与“头衔名单中的某条记录”是否为同一人。
只依据给出的材料：名单条目（姓名、机构、年份）、施引论文的作者与单位文本、Semantic Scholar 作者档案的单位。
同名不同人很常见；机构或研究方向对不上时应判 no 或 unknown。
只输出 JSON：{"same_person": "yes|likely|no|unknown", "reason": "不超过 60 字的中文理由"}"""


WEB_VERIFY_TOOL_SYS = """你是身份核验官，负责通过多轮网页检索与页面正文核查，确认某位施引论文作者是否拥有高含金量学术头衔
（如 ACM / IEEE / ACL / AAAI / ISCA / CCF Fellow/会士、中国科学院/中国工程院院士、美国 NAE/NAS 院士、图灵奖、IJCAI 卓越研究奖、SIGIR Academy 等）。
工作方式：
1. 可调用 web_search 搜索（每人最多 3 次，可用不同关键词如姓名+机构+Fellow/院士/homepage/award）；
2. 可调用 web_fetch 抓取搜索结果页、作者个人主页或已抓页面里的子链接（不限次数，但只允许抓取系统返回过的链接）；
3. 拿到能明确佐证“就是同一人”且写明头衔的原文后，立即调用 submit_verification 提交；确认无头衔或无法确认同一人时也要及时提交，不要空转。
严格规则：
- 只能依据本次搜索结果摘要、已抓取网页正文或已给出的官方名单条目，严禁使用记忆编造头衔或链接。
- 同名不同人极常见：必须对照论文单位、合作者或研究方向确认是同一人，对不上就判 no/unknown 且 titles 留空。
- 提交的每个头衔都必须提供对应的 source_url（必须是搜索结果 URL、已抓网页 URL 或名单来源 URL）与逐字摘自该来源原文的 evidence 片段（英文或中文原句）。
- 不要把普通学会会员资格（如 IEEE Member、IEEE Senior Member、ACM Member、ACM Senior Member、CCF 会员/高级会员）当作学术荣誉头衔提交；若同时具备其他实质学术荣誉（如院士、国际学会 Fellow、知名青年学者奖、杰出/冠名教授）则正常提交实质荣誉。
- 每次调用工具都必须在 why 里写一句中文理由。"""


_PLAIN_MEMBERSHIP_RE = re.compile(
    r"^(?:ieee|acm|ccf|aaai|acl|isca|iapr|aaas)\s+(?:student\s+|graduate\s+student\s+|life\s+|senior\s+)?member\b"
    r"|^(?:ieee|acm|ccf|aaai|acl|isca)\s*(?:普通会员|高级会员|学生会员|会员)\s*$"
    r"|非\s*fellow|非\s*会士|not\s+a\s+fellow|non[\-\s]?fellow",
    re.I,
)


def is_plain_membership_title(title: str) -> bool:
    """精确拦截普通学会会员（IEEE/ACM/CCF Member & Senior Member）与自否定项，保留其他实质学术荣誉与冠名教职。"""
    s = re.sub(r"\s+", " ", (title or "").strip())
    if not s:
        return True
    # 明确包含高级别荣誉词且不含自否定说明时直接放行
    if not re.search(r"非\s*fellow|非\s*会士|not\s+a\s+fellow|non[\-\s]?fellow", s, re.I):
        if re.search(r"\b(?:fellow|distinguished|laureate|academician|medal|prize|award|professor|professorship|academy)\b|院士|会士|教授|奖", s, re.I):
            return False
    return bool(_PLAIN_MEMBERSHIP_RE.search(s))


def _squash(t: str) -> str:
    return re.sub(r"\s+", " ", t or "").strip().lower()


def _vtool(name, desc, props, req):
    props = props | {"why": {"type": "string", "description": "一句中文：为什么要做这一步"}}
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": req + ["why"]}}}


VERIFIER_SUBMIT_TOOL = _vtool("submit_verification", "提交身份与头衔核验结论", {
        "same_person": {"type": "string", "enum": ["yes", "likely", "no", "unknown"],
                        "description": "核实到的头衔归属与施引论文作者是否为同一人"},
        "titles": {
            "type": "array",
            "description": "核实到的头衔列表（无头衔或非同一人时为空数组 []）",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "头衔全称，如 IEEE Fellow、ACM Fellow、中国科学院院士"},
                    "year": {"type": ["integer", "null"], "description": "当选年份，不确定则 null"},
                    "source_url": {"type": "string", "description": "来源 URL（必须来自本次搜索结果、已抓网页或官方名单）"},
                    "evidence": {"type": "string", "description": "逐字摘自该来源正文或摘要的原句片段"},
                },
                "required": ["title", "source_url", "evidence"],
            },
        },
        "reason": {"type": "string", "description": "不超过 80 字的中文核验理由"},
    }, ["same_person", "titles", "reason"])


VERIFIER_TOOLS = [
    _vtool("web_search", "网页搜索作者主页、机构或学术头衔（单人最多 3 次）",
           {"query": {"type": "string", "description": "检索词，如 'Name Affiliation Fellow' 或 'Name 院士'"}}, ["query"]),
    _vtool("web_fetch", "抓取指定公开网页正文以核查头衔与单位（仅限搜索结果、作者主页、名单来源或已抓页面中的链接，不限次数）",
           {"url": {"type": "string", "description": "要抓取的 http/https 链接"}}, ["url"]),
    VERIFIER_SUBMIT_TOOL,
]


VERDICT_ZH = {"confirmed": "确认头衔", "likely": "大概率同一人", "web": "网页核实头衔", "no_title": "未见头衔",
              "unknown": "无法确认同一人", "not_confirmed": "不是同一人", "search_failed": "联网核查失败"}

_V_AID: contextvars.ContextVar[str | None] = contextvars.ContextVar("verifier_aid", default=None)


class Verifier:
    """头衔核查：id="verifier" 是代码调度节点（缓存、去重、名单比对、分配）；
    需要调模型或联网的核查，为每个被核查的人生成一个 Verifier 智能体子节点（verifier-N），独立会话。"""
    id = "verifier"

    @property
    def aid(self) -> str:
        """当前核查任务所属的节点：在子节点任务内为 verifier-N，否则为调度节点。"""
        return _V_AID.get() or self.id

    def __init__(self, llm, board, index: PrestigeIndex, s2_authors: dict, thresholds: dict,
                 search=None, web_cap: int | None = None, fetcher=None, cfg: dict | None = None):
        self.llm, self.board, self.index, self.s2, self.th = llm, board, index, s2_authors, thresholds
        self.cfg = cfg or {}
        self.cache: dict[str, dict] = {}
        self.name_cache: dict[str, dict] = {}  # 双键复用缓存：已核实头衔的学者按规范化姓名索引，避免 S2 拆档不同 authorId 重复重搜
        self.inflight: dict[str, asyncio.Future] = {}  # 同一人正在核验时，并发请求共用这一次（不重复搜索、不重复调用模型）
        self.failed: dict[str, dict] = {}  # 网页搜索/核验失败的人：{"res", "attempts", "final"}；不进 cache，下次遇到再试（最多 2 次）
        self._tasks: set[asyncio.Task] = set()
        self.active = 0
        self.n_child = self.n_done = self.n_cached = 0  # 子节点编号、已核查人数、缓存命中次数（调度节点显示）
        # 网页搜索与抓取：web_cap 是整次运行失控保险，per_person_search_cap 默认 3 次；web_fetch 不设硬次数但受死机保险限制
        self.search, self.web_cap, self.web_used = search, web_cap, 0
        self.fetcher = fetcher
        self.per_person_search_cap = int(cfg_num(self.cfg, "verifier_search_cap_per_person", 3) or 3)
        self.cap_hit = False
        self.page_cache: dict[str, dict] = {}  # 同会话 URL 抓取内存缓存，跨作者复用
        self.stats = board.notes.setdefault("web_search_stats", {"ok": 0, "empty": 0, "failed": 0, "skipped_cap": 0})
        self.fetch_stats = board.notes.setdefault("web_fetch_stats", {"ok": 0, "failed": 0, "cached": 0})

    def cancel_all(self):
        """会话结束或被取消时，取消尚未结束的后台核验任务，防止悬空请求。"""
        for t in list(self._tasks):
            if not t.done():
                t.cancel()
        self._tasks.clear()
        self.inflight.clear()

    async def _do_search(self, person_name: str, query: str, purpose: str) -> tuple[list[dict] | None, dict]:
        """执行一次受全局 web_cap 保护的网页搜索，并记录到 board.notes['web_search']。"""
        fetched = time.strftime("%Y-%m-%d %H:%M")
        rec = {"name": person_name, "query": query, "fetched": fetched, "n": 0, "kept": [], "status": "ok"}
        if not self.search:
            rec.update(status="failed", reason="网页搜索未配置")
            return None, rec
        if self.web_cap is not None and self.web_used >= self.web_cap:
            if not self.cap_hit:
                self.cap_hit = True
                record_fuse(self.board, "web_search", self.id, "cap",
                            f"本次运行网页搜索已达 {int(self.web_cap)} 次上限，之后的作者不再搜索，记为“未能核查”")
            self.stats["skipped_cap"] += 1
            rec.update(status="skipped", reason=f"达到网页搜索上限（{int(self.web_cap)} 次）")
            self.board.notes.setdefault("web_search", []).append(rec)
            return None, rec
        self.web_used += 1
        self.board.status(self.aid, "working", f"网页搜索 {person_name}")
        self.board.msg(self.aid, "gateway", "request", f"网页搜索：{query}")
        try:
            results = await self.search(query, purpose)
            if results is None:
                raise RuntimeError("网页搜索未配置")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa  超额 429、网络错误、超时：单独记为失败，不当成“没搜到头衔”
            reason = str(e) or type(e).__name__
            self.stats["failed"] += 1
            rec.update(status="failed", reason=reason)
            self.board.notes.setdefault("web_search", []).append(rec)
            self.board.decision_trace(self.aid, "网页搜索失败", f"{person_name}：{reason}", {"query": query})
            return None, rec
        rec["n"] = len(results)
        self.board.notes.setdefault("web_search", []).append(rec)
        if not results:
            self.stats["empty"] += 1
            rec["status"] = "empty"
        else:
            self.stats["ok"] += 1
        return results, rec

    async def _do_fetch(self, person_name: str, url: str) -> dict:
        """执行一次受控 web_fetch，带会话内存缓存与统计。"""
        if not self.fetcher:
            return {"ok": False, "url": url, "error": "网页抓取未启用"}
        if url in self.page_cache:
            self.fetch_stats["cached"] += 1
            return self.page_cache[url]
        self.board.status(self.aid, "working", f"抓取网页核查 {person_name}")
        self.board.msg(self.aid, "gateway", "request", f"抓取网页：{_short(url, 70)}")
        r = await self.fetcher(url)
        if r.get("ok"):
            self.fetch_stats["ok"] += 1
            self.page_cache[url] = r
            if r.get("url") and r["url"] != url:
                self.page_cache[r["url"]] = r
        else:
            self.fetch_stats["failed"] += 1
        return r

    async def web_check(self, pre: dict, paper: dict, doc, role: str, *, list_unknown: bool = False) -> dict | None:
        """多轮工具网页核验：每人 web_search <= 3 次 + 无限次受控 web_fetch + 步数/墙钟/重复保险 + 逐字证据校验。"""
        if not self.search and not (self.fetcher and pre.get("homepage")):
            return None
        if not (pre["flag"] or list_unknown):
            return None
        wall = cfg_num(self.cfg, "verifier_wallclock_s", 240)
        t0 = time.monotonic()
        deadline = (t0 + wall) if wall else None
        state: dict = {"recs": [], "fetched_urls": {}, "snippet_urls": {}, "allowed_urls": set(),
                       "search_used": 0, "search_failed_all": True, "any_search_attempted": False, "cap_hit": False,
                       "fused": None}
        # 初始 URL 白名单：作者档案 homepage + 官方名单来源 URL
        if pre.get("homepage"):
            state["allowed_urls"].add(pre["homepage"])
        for h in pre.get("list_hits") or []:
            if h.get("source"):
                state["allowed_urls"].add(h["source"])

        try:
            # 外层预留 +35s 缓冲，确保触发软截止收尾轮时模型有时间调用 submit_verification 交出已有证据
            hard_timeout = (wall + 35.0) if wall else None
            out = await asyncio.wait_for(
                self._multi_turn_steps(pre, paper, doc, role, state, list_unknown=list_unknown, deadline=deadline),
                timeout=hard_timeout,
            )
            return out
        except asyncio.TimeoutError:
            used = time.monotonic() - t0
            detail = f"核查 {pre['name']} 累计耗时 {used:.0f} s，超过单人限时 {wall:.0f} s 仍未完成"
            record_fuse(self.board, "agent", self.aid, "wallclock", detail)
            self.board.say(self.aid, f"达到限时保护：{detail}，收尾返回。")
            return {"titles": [], "failed": f"超过限时保护（{used:.0f} s）", "fuse": "wallclock"}

    async def _multi_turn_steps(self, pre: dict, paper: dict, doc, role: str, state: dict, *,
                                list_unknown: bool, deadline: float | None = None) -> dict:
        b = self.board
        max_turns = int(cfg_num(self.cfg, "verifier_fuse_steps", 20) or 20)
        hint_n = cfg_num(self.cfg, "tool_repeat_hint", 3)
        stop_n = cfg_num(self.cfg, "tool_repeat_fuse", 5)
        per_cap = self.per_person_search_cap
        session_id = str(uuid.uuid4())
        fetched_ts = time.strftime("%Y-%m-%d %H:%M")

        hit_txt = "\n".join(
            f"- {h['list']}（{h.get('year')}）：{h['name']}，{h.get('affiliation') or '名单未给机构'}"
            + ("（首字母缩写候选）" if h.get("abbrev_match") else "")
            + f" | {h.get('source')}"
            for h in (pre.get("list_hits") or [])
        )
        mode_hint = (
            "该作者与本地官方头衔名单同名，但先前因单位信息不足判为 unknown；请先查明该施引论文作者的真实机构与研究方向，"
            "判断其与名单记录是否为同一人，同时顺便确认是否有其他权威头衔。"
            if list_unknown else
            "该作者未命中本地官方头衔名单，但 h 指数或总被引达到高声望门槛；请通过网页搜索与抓取个人主页/奖项页，核查其是否拥有权威学术头衔。"
        )
        full_hint = f"（正文作者栏还原全名：{pre['expanded_name']}）" if pre.get("expanded_name") else ""
        user = (f"{mode_hint}\n\n"
                f"施引论文：{paper.get('title')}（{paper.get('year') or '年份未知'}，{paper.get('venue') or '渠道未知'}）\n"
                f"待核验作者：{pre['name']}{full_hint}（作者序位：{role}）\n"
                f"施引论文作者与单位文本：{(doc.authors_block if doc else '') or '（未取得）'}\n"
                f"S2/OpenAlex 档案单位：{pre['affiliations'] or '（空）'}；h={pre['h']}；被引={pre['cites']}"
                + (f"；档案主页：{pre['homepage']}" if pre.get("homepage") else "")
                + (f"\n本地同名名单条目：\n{hit_txt}" if hit_txt else "")
                + f"\n\n工具额度：web_search 最多 {per_cap} 次，web_fetch 不限次数（仅可抓取搜索结果、档案主页、名单来源或已抓页中的链接）。")
        msgs: list[dict] = [{"role": "system", "content": WEB_VERIFY_TOOL_SYS}, {"role": "user", "content": user}]
        seen: dict[str, int] = {}

        for step in range(1, max_turns + 1):
            rem = (deadline - time.monotonic()) if deadline is not None else 9999.0
            has_evidence = bool(state["fetched_urls"] or state["snippet_urls"])
            soft_closing = (step == max_turns) or (rem <= 35.0 and (step >= 2 or has_evidence))
            if soft_closing:
                close_note = (
                    "单人核查即将达到时限或步数上限，现在不再允许继续搜索或抓取网页。"
                    "请立即依据目前已经查到的原文/摘要调用 submit_verification 提交结论，切勿遗漏已确认的高含金量头衔。"
                )
                call_msgs = msgs + [{"role": "user", "content": close_note}]
                step_tools = [VERIFIER_SUBMIT_TOOL]
            else:
                call_msgs = msgs
                step_tools = VERIFIER_TOOLS
            b.status(self.aid, "thinking", f"核验 {pre['name']}（{'收尾提交' if soft_closing else f'第 {step} 步'}）")
            try:
                m = await self.llm.chat(call_msgs, agent=self.aid, role="verifier", session=session_id,
                                        tools=step_tools, max_tokens=5000)
            except RuntimeError as e:
                llm_failed(b, self.aid, e, scope="web_search")
                return {"titles": [], "failed": f"网页核验模型调用失败（{str(e)[:80]}）"}
            am = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("reasoning_content"):
                am["reasoning_content"] = m["reasoning_content"]
                b.thought(self.aid, m["reasoning_content"])
            if m.get("tool_calls"):
                am["tool_calls"] = m["tool_calls"]
            msgs.append(am)
            if not m.get("tool_calls"):
                if soft_closing:
                    break
                msgs.append({"role": "user", "content": "请调用工具继续核验，或立即调用 submit_verification 提交最终结论。"})
                continue

            submitted, repeat = None, None
            for tc in m["tool_calls"]:
                tname = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                    if not isinstance(args, dict):
                        args = {}
                except json.JSONDecodeError:
                    args = {}
                if tname == "submit_verification":
                    msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "已提交。"})
                    submitted = submitted or args
                    continue
                if submitted is not None or repeat:
                    msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行（本轮已提交或已触发保险）。"})
                    continue
                sig = tool_sig(tname, args)
                seen[sig] = seen.get(sig, 0) + 1
                n = seen[sig]
                if stop_n is not None and n >= int(stop_n):
                    repeat = f"核验 {pre['name']} 时第 {n} 次以相同参数调用 {tname}（{_short(sig, 80)}）"
                    msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行：重复调用保险已触发。"})
                    continue
                why = args.get("why") or ""
                if why:
                    b.say(self.aid, f"[{pre['name']}] {why}")

                if tname == "web_search":
                    q = (args.get("query") or "").strip()
                    if not q:
                        out = "参数错误：query 不能为空。"
                    elif state["search_used"] >= per_cap:
                        out = f"已达到单人 web_search 上限（{per_cap} 次），不能再搜索。请基于已有链接调用 web_fetch，或直接调用 submit_verification 提交。"
                    else:
                        state["search_used"] += 1
                        state["any_search_attempted"] = True
                        results, rec = await self._do_search(pre["name"], q, f"核验 {pre['name']} 的机构与学术头衔")
                        state["recs"].append(rec)
                        if results is None:
                            if rec.get("status") == "skipped":
                                state["cap_hit"] = True
                            out = f"搜索未能完成：{rec.get('reason') or '未知原因'}（剩余搜索额度：{per_cap - state['search_used']} 次）。"
                        else:
                            state["search_failed_all"] = False
                            if not results:
                                out = f"搜索无结果（剩余搜索额度：{per_cap - state['search_used']} 次）。可换关键词再搜或直接提交。"
                            else:
                                lines = []
                                for i, r in enumerate(results):
                                    u = (r.get("url") or "").strip()
                                    if u:
                                        state["allowed_urls"].add(u)
                                        state["snippet_urls"][u] = f"{r.get('title') or ''} {r.get('snippet') or ''}"
                                    lines.append(f"[{i}] {r.get('title')}\n    URL: {u}\n    摘要: {r.get('snippet')}")
                                out = f"搜索结果（共 {len(results)} 条，剩余搜索额度：{per_cap - state['search_used']} 次）：\n" + "\n".join(lines)
                elif tname == "web_fetch":
                    u = (args.get("url") or "").strip()
                    if not u:
                        out = "参数错误：url 不能为空。"
                    elif u not in state["allowed_urls"]:
                        out = "拒绝抓取：该 URL 不在本次允许抓取的链接清单中（仅允许搜索结果 URL、作者档案主页、名单来源或已抓页面提取出的链接）。"
                    else:
                        fr = await self._do_fetch(pre["name"], u)
                        if not fr.get("ok"):
                            out = f"抓取失败：{fr.get('error') or '未知错误'}（URL: {u}）。请改查其他链接或直接提交。"
                        else:
                            final_u = fr.get("url") or u
                            body = fr.get("text") or ""
                            state["fetched_urls"][u] = body
                            state["fetched_urls"][final_u] = body
                            state["allowed_urls"].add(final_u)
                            sub_links = fr.get("links") or []
                            for sl in sub_links:
                                state["allowed_urls"].add(sl)
                            link_preview = "\n".join(f"- {sl}" for sl in sub_links[:15])
                            out = (f"抓取成功（HTTP {fr.get('status')}，终址：{final_u}"
                                   + ("，已截断" if fr.get("truncated") else "") + "）\n"
                                   + (f"标题：{fr.get('title')}\n" if fr.get("title") else "")
                                   + f"正文：\n{body}"
                                   + (f"\n\n页面内可进一步抓取的部分链接：\n{link_preview}" if link_preview else ""))
                else:
                    out = f"未知工具：{tname}"

                if hint_n is not None and n >= int(hint_n):
                    tail = f"；到第 {int(stop_n)} 次会强制收尾" if stop_n is not None else ""
                    out += f"\n\n（系统提示：这是第 {n} 次以相同参数调用 {tname}，结果不会变，请换策略或直接调用 submit_verification{tail}。）"
                msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": out[:TOOL_OUT_MAX]})

            if submitted is not None:
                return self._validate_submission(submitted, pre, state, fetched_ts)
            if repeat:
                record_fuse(b, "agent", self.aid, "repeat", repeat)
                b.say(self.aid, f"保险触发：{repeat}，结束核验。")
                return {"titles": [], "failed": repeat, "fuse": "repeat"}

        detail = f"核验 {pre['name']} 连续 {max_turns} 步仍未提交（{FUSE_NOTE}）"
        record_fuse(b, "agent", self.aid, "steps", detail)
        b.say(self.aid, f"保险触发：{detail}。")
        return {"titles": [], "failed": detail, "fuse": "steps"}

    def _validate_submission(self, sub: dict, pre: dict, state: dict, fetched_ts: str) -> dict:
        """代码逐字核对模型提交的每个头衔与来源 URL / evidence，拦截任何凭记忆编造。"""
        sp = sub.get("same_person") if sub.get("same_person") in ("yes", "likely", "no", "unknown") else "unknown"
        reason = (sub.get("reason") or "").strip()
        titles: list[dict] = []
        dropped = 0
        # 官方名单 URL -> 文本语料（用于名单条目核对）
        list_corpus = {}
        for h in pre.get("list_hits") or []:
            u = h.get("source") or ""
            list_corpus[u] = (list_corpus.get(u, "") + f" {h['list']} {h['name']} {h.get('affiliation') or ''} {h.get('year') or ''} {h.get('citation') or ''}")

        if sp in ("yes", "likely"):
            for t in sub.get("titles") or []:
                if not isinstance(t, dict):
                    continue
                t_name = (t.get("title") or "").strip()
                src_u = (t.get("source_url") or "").strip()
                ev = (t.get("evidence") or "").strip()
                if not t_name or not src_u or not ev:
                    dropped += 1
                    continue
                if is_plain_membership_title(t_name):
                    dropped += 1
                    continue
                if any(_squash(x["title"]) == _squash(t_name) for x in titles):
                    continue
                ev_sq = _squash(ev)
                if len(ev_sq) < 6:
                    dropped += 1
                    continue
                via = None
                if src_u in state["fetched_urls"] and ev_sq in _squash(state["fetched_urls"][src_u]):
                    via = "网页核实"
                elif src_u in state["snippet_urls"] and ev_sq in _squash(state["snippet_urls"][src_u]):
                    via = "网页搜索"
                elif src_u in list_corpus and ev_sq in _squash(list_corpus[src_u]):
                    via = "官方名单"
                else:
                    # 兼容模型给出跳转前或规范化略有差异的已抓 URL：在整个已抓正文/摘要池核查
                    hit_f = next((u for u, txt in state["fetched_urls"].items() if ev_sq in _squash(txt)), None)
                    hit_s = next((u for u, txt in state["snippet_urls"].items() if ev_sq in _squash(txt)), None)
                    if hit_f:
                        src_u, via = hit_f, "网页核实"
                    elif hit_s:
                        src_u, via = hit_s, "网页搜索"
                if not via:
                    dropped += 1
                    continue
                titles.append({"title": t_name, "year": t.get("year"), "source": src_u, "affiliation": None,
                               "via": via, "evidence": ev[:260], "fetched": fetched_ts})

        # 将采纳的头衔回填到最近一条成功的搜索记录（供 report.py 统计 kept）
        if titles and state["recs"]:
            ok_recs = [r for r in state["recs"] if r.get("status") == "ok"]
            target_rec = ok_recs[-1] if ok_recs else state["recs"][-1]
            target_rec["kept"] = [t["title"] for t in titles]

        if dropped and not titles:
            reason = (reason + f"（提交的 {dropped} 条头衔未能通过原文逐字核对，已剔除）").strip()
        if not titles and state["any_search_attempted"] and state["search_failed_all"]:
            last_fail = next((r.get("reason") for r in reversed(state["recs"]) if r.get("reason")), "网页搜索全部失败")
            return {"titles": [], "failed": last_fail, "final": bool(state["cap_hit"]), "same_person": sp, "reason": reason}
        return {"titles": titles, "same_person": sp, "reason": reason,
                "fetched_n": len(state["fetched_urls"]), "search_n": state["search_used"]}

    def prescreen(self, author: dict, authors_block: str = "") -> dict:
        name = author.get("name") or ""
        meta = self.s2.get(author.get("authorId") or "", {})
        expanded = expand_abbrev_from_block(name, authors_block) if authors_block else None
        hits = self.index.match(expanded, allow_abbrev=False) if expanded else []
        if not hits:
            hits = self.index.match(name)
        flag = (meta.get("hIndex") or 0) >= self.th["h_index"] or (meta.get("citationCount") or 0) >= self.th["citations"]
        return {"name": name, "expanded_name": expanded, "authorId": author.get("authorId"), "list_hits": hits, "flag": flag,
                "h": meta.get("hIndex"), "cites": meta.get("citationCount"),
                "affiliations": meta.get("affiliations") or [], "homepage": meta.get("homepage") or None}

    def _reuse_name_cache(self, pre: dict) -> dict | None:
        """双键缓存复用：若同名学者此前已在其他 S2 authorId 下确认拥有头衔且单位不冲突，直接复用避免重搜超时。"""
        for cand_name in (pre.get("expanded_name"), pre.get("name")):
            nk = norm_name(cand_name or "")
            if not nk or nk not in self.name_cache:
                continue
            prev = self.name_cache[nk]
            if not prev.get("titles") or prev.get("verdict") not in ("confirmed", "likely", "web"):
                continue
            # 单位兼容性检查：若两边都给出了单位且完全无共同词，不贸然复用（防同名不同人）
            aff_cur = {w for s in (pre.get("affiliations") or []) for w in re.findall(r"[a-z]{3,}", s.lower())}
            aff_prev = {w for s in ((prev.get("pre") or {}).get("affiliations") or []) for w in re.findall(r"[a-z]{3,}", s.lower())}
            stop_aff = {"university", "institute", "college", "school", "department", "lab", "laboratory", "research", "technology", "science", "china", "national"}
            aff_cur -= stop_aff
            aff_prev -= stop_aff
            if aff_cur and aff_prev and not (aff_cur & aff_prev):
                continue
            return prev
        return None

    async def verify(self, author: dict, paper: dict, doc: Doc | None, requester: str, *, allow_web: bool = True) -> dict:
        key = author.get("authorId") or norm_name(author.get("name"))
        pre = self.prescreen(author, (doc.authors_block if doc else "") or "")
        names = [a.get("name") for a in paper.get("authors") or []]
        pos = names.index(author.get("name")) if author.get("name") in names else -1
        role = "唯一作者" if len(names) == 1 else ("第一作者" if pos == 0 else ("末位作者" if pos == len(names) - 1 else "中间作者"))
        self.board.msg(requester, self.id, "request", f"请核验 {pre['name']}" + ("（深度核验）" if allow_web else "（名单核验）"))
        cached = self.cache.get(key)
        if not cached:
            reused = self._reuse_name_cache(pre)
            if reused:
                cached = dict(reused, name=pre["name"], pre=pre)
                self.cache[key] = cached
                self.board.persons[key] = cached
        if cached:
            # 缓存升级：此前在过滤论文中仅做了本地轻量核验，现在在正向论文中遇到且具备联网深查价值 → 升级重查
            needs_upgrade = (allow_web and not cached.get("_web_done")
                             and (pre["flag"] or (pre["list_hits"] and cached.get("verdict") == "unknown")))
            if not needs_upgrade:
                self.n_cached += 1
                self._hub_status()
                res = cached | {"role": role}
                self.board.msg(self.id, requester, "reply", f"{pre['name']}：{_short(res['summary'], 70)}（缓存）",
                               full=f"{pre['name']}：{res['summary']}（缓存）")
                return res
        if key in self.inflight:  # 另一个分析员正在核验同一人：等它的结果
            res = await asyncio.shield(self.inflight[key])
            if not (allow_web and not res.get("_web_done")
                    and (pre["flag"] or (pre["list_hits"] and res.get("verdict") == "unknown"))):
                self.board.msg(self.id, requester, "reply", f"{pre['name']}：{_short(res['summary'], 70)}（与并发请求共用一次核验）",
                               full=f"{pre['name']}：{res['summary']}（与并发请求共用一次核验）")
                return res | {"role": role}
        fl = self.failed.get(key)
        if fl and allow_web and (fl.get("final") or fl["attempts"] >= 2):  # 网页搜索已失败 2 次或已达保险：不再重试
            res = fl["res"]
            self.board.msg(self.id, requester, "reply", f"{pre['name']}：{_short(res['summary'], 70)}（此前失败，不再重试）",
                           full=f"{pre['name']}：{res['summary']}（此前失败，不再重试）")
            return res | {"role": role}
        task = asyncio.ensure_future(self._check(key, pre, paper, doc, role, allow_web=allow_web))
        self._tasks.add(task)
        self.inflight[key] = task

        def _cleanup(t: asyncio.Task, k: str = key):
            self._tasks.discard(t)
            if self.inflight.get(k) is t:
                self.inflight.pop(k, None)
            if not t.cancelled():
                t.exception()  # 防止孤儿任务异常未回收告警

        task.add_done_callback(_cleanup)
        res = await asyncio.shield(task)  # 请求方被取消时立即穿透 CancelledError，但不连带取消共用这次核验的其他请求方
        self.board.msg(res.get("_by") or self.id, requester, "reply", f"{pre['name']}：{_short(res['summary'], 70)}", full=f"{pre['name']}：{res['summary']}")
        return res | {"role": role}

    def _needs_agent(self, pre: dict, allow_web: bool) -> bool:
        """要调模型或联网才生成子节点；纯代码就能判定的（名单未命中且不联网/未达门槛）在调度节点上直接完成。"""
        if pre["list_hits"]:
            return True
        return bool(allow_web and pre["flag"] and (self.search or (self.fetcher and pre.get("homepage"))))

    def _hub_status(self):
        parts = [f"核查中 {self.active} 人"] if self.active else []
        parts.append(f"已核查 {self.n_done} 人")
        if self.n_cached:
            parts.append(f"缓存命中 {self.n_cached} 次")
        self.board.status(self.id, "working" if self.active else "idle", " · ".join(parts))

    async def _check(self, key: str, pre: dict, paper: dict, doc: Doc | None, role: str, *, allow_web: bool = True) -> dict:
        self.active += 1
        cid, token = None, None
        if self._needs_agent(pre, allow_web):
            self.n_child += 1
            cid = f"verifier-{self.n_child}"
            mode = "深度核查（可联网）" if allow_web else "名单核查"
            self.board.spawn(cid, "verifier", f"核查 {_short(pre['name'], 24)}", parent=self.id,
                             info={"person": pre["name"], "paper": paper.get("title"), "mode": mode,
                                   "list_hits": [h.get("list") for h in pre.get("list_hits") or []],
                                   "h": pre.get("h"), "cites": pre.get("cites"),
                                   "desc": "头衔核查智能体：只负责这一位学者，比对官方名单，必要时联网搜索并核实主页正文"})
            self.board.msg(self.id, cid, "dispatch", f"核查 {pre['name']}（{mode}）")
            self.board.status(cid, "working", f"核查 {pre['name']}")
            token = _V_AID.set(cid)
        self._hub_status()
        res = None
        try:
            res = await self._check_inner(key, pre, paper, doc, role, allow_web=allow_web)
            return res
        finally:
            if token is not None:
                _V_AID.reset(token)
            if cid:
                v = (res or {}).get("verdict")
                failed = res is None or v == "search_failed" or bool((res or {}).get("llm_error"))
                self.board.status(cid, "failed" if failed else "done",
                                  VERDICT_ZH.get(v, v or "未完成") if res else "未完成")
                if res:
                    res["_by"] = cid
            self.active -= 1
            self.n_done += 1
            self._hub_status()

    async def _check_inner(self, key: str, pre: dict, paper: dict, doc: Doc | None, role: str, *, allow_web: bool = True) -> dict:
        if not pre["list_hits"]:
            if not allow_web:
                summary = (f"名单未命中；h={pre['h']}，被引={pre['cites']}，"
                           + ("非正向候选论文，跳过多轮网页核验" if pre["flag"] else "未达疑似门槛"))
                res = {"name": pre["name"], "verdict": "no_title", "titles": [], "summary": summary, "pre": pre,
                       "_web_done": not pre["flag"]}
                self.cache[key] = res
                self.board.persons[key] = res
                self.board.write(self.aid, "persons", f"{pre['name']}：{res['verdict']}")
                return res
            web = await self.web_check(pre, paper, doc, role, list_unknown=False)
            if web and web.get("failed"):  # 搜索失败 / 达到保险：和“未达门槛”“没找到头衔”分开记
                res = {"name": pre["name"], "verdict": "search_failed", "titles": [], "pre": pre, "search_error": web["failed"],
                       "_web_done": True,
                       "summary": f"名单未命中；h={pre['h']}，被引={pre['cites']}；网页核验未完成（{web['failed']}）"}
                prev = self.failed.get(key) or {"attempts": 0}
                self.failed[key] = {"res": res, "attempts": prev["attempts"] + 1, "final": bool(web.get("final"))}
                self.board.persons[key] = res
                self.board.write(self.aid, "persons", f"{pre['name']}：search_failed")
                return res
            if web and web["titles"]:
                label = "、".join(f"{t['title']} {t['year'] or ''}".strip() for t in web["titles"])
                via_tag = "网页正文核实" if any(t.get("via") == "网页核实" for t in web["titles"]) else "网页搜索佐证"
                res = {"name": pre["name"], "verdict": "web", "titles": web["titles"], "pre": pre, "_web_done": True,
                       "summary": f"名单未命中；{via_tag} {label}（搜索 {web.get('search_n', 0)} 次、抓页 {web.get('fetched_n', 0)} 页）；{web['reason']}"}
            else:
                tail = (f"；多轮网页核验（搜 {web.get('search_n', 0)} 次、抓 {web.get('fetched_n', 0)} 页）未找到可核实头衔" if web else "") if pre["flag"] else ""
                summary = (f"名单未命中；h={pre['h']}，被引={pre['cites']}，"
                           + ("疑似高声望，但无头衔来源，不能作为头衔证据" if pre["flag"] else "未达疑似门槛") + tail)
                res = {"name": pre["name"], "verdict": "no_title", "titles": [], "summary": summary, "pre": pre, "_web_done": True}
        else:
            hit_txt = "\n".join(
                f"- {h['list']}（{h.get('year')}）：{h['name']}，{h.get('affiliation') or '名单未给机构'}"
                + ("（首字母缩写候选，请严格核对单位与方向）" if h.get("abbrev_match") else "")
                for h in pre["list_hits"]
            )
            full_hint = f"（正文作者栏还原全名：{pre['expanded_name']}）" if pre.get("expanded_name") else ""
            user = (f"施引论文：{paper.get('title')}\n作者：{pre['name']}{full_hint}（作者序位：{role}）\n"
                    f"施引论文作者与单位文本：{(doc.authors_block if doc else '') or '（未取得）'}\n"
                    f"S2 档案单位：{pre['affiliations'] or '（空）'}；h={pre['h']}；被引={pre['cites']}\n名单条目：\n{hit_txt}")
            try:
                j = await self.llm.json_call(VERIFY_SYS, user, agent=self.aid, role="verifier", thinking=True, max_tokens=3000)
            except RuntimeError as e:
                llm_failed(self.board, self.aid, e)
                res = {"name": pre["name"], "verdict": "unknown", "titles": [], "pre": pre, "llm_error": str(e)[:160],
                       "_web_done": False,
                       "summary": f"名单同名，但核验调用失败（{str(e)[:80]}），未能确认是否同一人"}
                prev = self.failed.get(key) or {"attempts": 0}
                self.failed[key] = {"res": res, "attempts": prev["attempts"] + 1, "final": False}
                self.board.persons[key] = res
                self.board.write(self.aid, "persons", f"{pre['name']}：unknown")
                return res
            sp = j.get("same_person", "unknown")
            # 若名单命中但单轮因信息不足判 unknown，且允许联网 → 启动多轮网页补查作者单位做消歧
            if sp == "unknown" and allow_web and (self.search or (self.fetcher and pre.get("homepage"))):
                web = await self.web_check(pre, paper, doc, role, list_unknown=True)
                if web and not web.get("failed"):
                    sp2 = web.get("same_person") or "unknown"
                    if sp2 in ("yes", "likely", "no"):
                        sp = sp2
                        j["reason"] = web.get("reason") or j.get("reason", "")
                    extra_titles = web.get("titles") or []
                else:
                    extra_titles = []
            else:
                extra_titles = []
            titles = ([{"title": h["list"], "year": h.get("year"), "source": h["source"], "affiliation": h.get("affiliation"),
                        "via": "官方名单"} for h in pre["list_hits"]]
                      if sp in ("yes", "likely") else [])
            for et in extra_titles:
                if not any(_squash(x["title"]) == _squash(et["title"]) for x in titles):
                    titles.append(et)
            verdict = {"yes": "confirmed", "likely": "likely", "unknown": "unknown"}.get(sp, "not_confirmed")
            label = "、".join(f"{t['title']} {t['year'] or ''}".strip() for t in titles)
            summary = (f"确认 {label}" if verdict == "confirmed" else f"大概率是 {label}" if verdict == "likely"
                       else "名单同名但无法确认是同一人") + f"；{j.get('reason', '')}"
            res = {"name": pre["name"], "verdict": verdict, "titles": titles, "summary": summary, "pre": pre,
                   "_web_done": bool(allow_web or verdict != "unknown")}
        self.cache[key] = res
        if res.get("titles") and res.get("verdict") in ("confirmed", "likely", "web"):
            for cand_name in (pre.get("name"), pre.get("expanded_name")):
                nk = norm_name(cand_name or "")
                if nk:
                    self.name_cache[nk] = res
        self.board.persons[key] = res
        self.board.write(self.aid, "persons", f"{pre['name']}：{res['verdict']}")
        return res


# ---------------------------------------------------------------- 引用分析（每篇施引论文一个）

ANALYST_SYS = f"""你是引用分析员，负责一篇施引论文：判断它如何引用目标论文，并给出可回查原文的证据。
{RULES}
工作方式：
- 先看给出的引用位置。语境太短、只在相关工作出现、或无法判断是否真正使用时，主动调用工具补读：expand_context 读前后段落，read_section 读实验/方法章节，search_text 在全文找方法名（例如是否出现在结果表格中）。
- 发现作者里可能有知名学者时，可调用 check_person 请核验官核验；共同作者身份不等于其本人评价。
- 每次调用工具都要在 why 参数里用一句中文说明理由。
- 最后必须调用 submit_finding 提交结论；quote 是逐字摘自原文的英文句子片段。"""


def _tool(name, desc, props, req):
    props = props | {"why": {"type": "string", "description": "一句中文：为什么要做这一步"}}
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": req + ["why"]}}}


ANALYST_TOOLS = [
    _tool("expand_context", "读取某个段落及其前后 k 段", {"para": {"type": "integer"}, "k": {"type": "integer"}}, ["para"]),
    _tool("read_section", "读取标题包含关键词的章节（如 Experiments、Method）", {"keyword": {"type": "string"}}, ["keyword"]),
    _tool("search_text", "在全文（含表格）中搜索关键词，返回上下文片段", {"pattern": {"type": "string"}}, ["pattern"]),
    _tool("check_person", "请身份核验官核验施引论文的某位作者是否有头衔", {"name": {"type": "string"}}, ["name"]),
    _tool("submit_finding", "提交最终结论", {
        "label": {"type": "string", "enum": list(LABELS)},
        "quote": {"type": "string", "description": "逐字摘自原文的英文句子片段，30-300 字符"},
        "occurrence": {"type": "string", "description": "依据的引用位置编号，如 o1"},
        "rationale": {"type": "string", "description": "不超过 80 字的中文理由"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]}}, ["label", "quote", "occurrence", "rationale"]),
]


DOC_TOOLS = ANALYST_TOOLS[:3]  # expand_context / read_section / search_text：分析员与审计员共用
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


class Analyst:
    def __init__(self, idx: int, ctx, paper_item: dict, triage_res: dict):
        self.id = f"analyst-{idx:02d}"
        self.defer_final = False  # True：提交结论后先标“等待核查与复核”，最终状态由调度方在复核结束后设定
        self.parent = getattr(ctx, "paperlead", "paperlead")
        self.ctx = ctx
        self.item = paper_item
        self.p = paper_item["citingPaper"]
        self.tri = triage_res
        self.doc: Doc | None = None
        self.loc: dict | None = None
        self.msgs: list[dict] = []
        self.session = str(uuid.uuid4())
        self.finding: dict | None = None
        self.turns = 0
        self.work_secs = 0.0  # 累计工作时间（模型思考与读原文；不含排队下载全文、等审计员），墙钟保险按它算

    @property
    def b(self):
        return self.ctx.board

    def _fuse(self, kind: str, detail: str):
        """保险触发：结论记为“无法判断”，注明触发原因。"""
        if not self.finding:
            self.finding = {"label": "unclear", "quote": "", "occurrence": "", "confidence": "low", "fuse": kind,
                            "rationale": f"无法判断：{detail}（已达保护限制）"}
        record_fuse(self.b, "agent", self.id, kind, detail)
        self.b.say(self.id, f"达到保护限制：{detail}，结论记为“无法判断”。")

    async def _exec(self, name, args) -> str:
        why = args.get("why") or ""
        # expand_context / read_section / check_person 已写带动作标签的 decision_trace，不再重复写同句 say
        if why and name not in ("expand_context", "read_section", "check_person"):
            self.b.say(self.id, why)
        d = self.doc
        out = doc_tool(self.b, self.id, d, name, args, why)
        if out is not None:
            return out
        if name == "check_person":
            nm = args.get("name", "")
            au = next((a for a in self.p.get("authors") or [] if norm_name(a.get("name")) == norm_name(nm)), None)
            if not au:
                return f"{nm} 不在这篇施引论文的作者列表中。"
            self.b.status(self.id, "waiting", f"等待核查 {nm}")
            self.b.decision_trace(self.id, "学者头衔核查", why, {"name": nm})
            r = await self.ctx.verifier.verify(au, self.p, d, self.id, allow_web=True)
            self.b.status(self.id, "working", "继续分析")
            return json.dumps({"核验结论": r["verdict"], "头衔": r["titles"], "作者序位": r["role"], "说明": r["summary"]}, ensure_ascii=False)
        return "未知工具"

    async def run(self):
        b, p = self.b, self.p
        if self.id not in b.agents:  # 排队阶段已由调度方生成节点（收在“排队中”里）时不重复生成
            label, info = analyst_node(self.ctx, self.item, self.tri)
            b.spawn(self.id, "analyst", label, parent=self.parent, info=info)
        b.msg(self.parent, self.id, "dispatch", self.item.get("_pick_reason") or "精读")
        b.status(self.id, "working", "取全文")
        self.doc, src_note = await self.ctx.get_doc(self.p)
        fused = getattr(self.ctx, "fused", None)
        if fused and fused():  # 代表作或整次运行的时长上限已到：不再开始新的精读
            self.finding = {"label": "unclear", "quote": "", "occurrence": "", "confidence": "low", "fuse": "wallclock",
                            "rationale": "未精读：代表作或整次调研已达时长上限，停止分配新任务", "skipped_by_fuse": True}
            b.status(self.id, "filtered", "已达时限，跳过精读")
            return self._finish()
        if not self.doc:
            b.say(self.id, "拿不到可读全文，只能标记为“缺原文，用途未知”。")
            self.finding = {"label": "unclear", "quote": "", "occurrence": "", "rationale": "缺原文：" + src_note,
                            "confidence": "low", "no_fulltext": True}
            b.status(self.id, "done", "缺原文")
            return self._finish()
        t = self.ctx.target
        self.loc = self.ctx.locate(self.doc)
        if not self.loc["occurrences"]:  # 与初筛一致：定位器没找到时用 S2 引用原句反查
            s2_kept, _ = clean_contexts(self.item.get("contexts") or [])
            if s2_kept:
                relocate_by_sentences(self.doc, self.loc, s2_kept)
        occ = self.loc["occurrences"]
        b.status(self.id, "working", f"定位到 {len(occ)} 处引用")
        b.say(self.id, f"读的是 {self.doc.version}；找到 {len(occ)} 处，分布在：" + "；".join(dict.fromkeys(o["section"] for o in occ))[:120] if occ else "全文里没找到引用标记，改用全文搜索。")
        occ_txt = "\n".join(f"[{o['occ']}] 类型={o['kind']}｜段落#{o['para']}｜章节：{o['section']}\n句子：{o['sentence']}\n所在段落：{o['paragraph'][:12000]}" for o in occ)
        ctx_txt = "\n".join(f"- {c}" for c in (self.item.get("contexts") or []))
        user = (f"目标论文：{t['title']}（简称 {t['short']}）。\n目标论文摘要：{t['summary'] or '（无）'}\n\n施引论文：{p.get('title')}（{p.get('year')}，{p.get('venue') or '未知'}）\n"
                f"作者：{', '.join(a.get('name') for a in (p.get('authors') or []))}\n全文版本：{self.doc.version}\n"
                f"参考文献条目：{self.loc['ref_text'] or '未找到'}\n\n引用位置：\n{occ_txt or '（未定位到）'}\n\n"
                f"Semantic Scholar 引用原句：\n{ctx_txt or '（无）'}\n\n章节列表：{'；'.join(self.doc.sections())}")
        self.msgs = [{"role": "system", "content": ANALYST_SYS}, {"role": "user", "content": user}]
        await self._loop()
        return self._finish()

    async def _loop(self):
        """一轮工作（初次分析或回应一次质询），直到 submit_finding。保险：步数、累计墙钟、同一工具同一参数重复调用。
        用户在对话里说“停止”时，取消照常向上传递（wait_for 只把超时转成保险，不吞取消）。"""
        cfg = self.ctx.cfg
        wall = cfg_num(cfg, "analyst_wallclock_s", 900, "analyst_fuse_wallclock_s")
        left = None if wall is None else wall - self.work_secs
        t0 = time.monotonic()
        try:
            if left is not None and left <= 0:
                raise asyncio.TimeoutError
            await asyncio.wait_for(self._steps(), timeout=left)
        except asyncio.TimeoutError:
            used = self.work_secs + time.monotonic() - t0
            self._fuse("wallclock", f"累计工作 {used:.0f} s，超过限时 {wall:.0f} s 仍未提交")
        finally:
            self.work_secs += time.monotonic() - t0

    async def _steps(self):
        b, cfg = self.b, self.ctx.cfg
        max_turns = int(cfg_num(cfg, "analyst_fuse_steps", 40) or 40)  # 失控保险，不是工作轮数上限
        hint_n = cfg_num(cfg, "tool_repeat_hint", 3)
        stop_n = cfg_num(cfg, "tool_repeat_fuse", 5)
        seen: dict[str, int] = {}
        start = self.turns
        while self.turns - start < max_turns:
            self.turns += 1
            b.status(self.id, "thinking", f"第 {self.turns} 轮思考")
            force = (self.turns - start) == max_turns
            msgs = self.msgs + ([{"role": "user", "content": "你已经连续调用了很多次工具仍未提交，请根据已读到的原文调用 submit_finding 提交结论。"}] if force else [])
            try:
                m = await self.ctx.llm.chat(msgs, agent=self.id, role="analyst", session=self.session, tools=ANALYST_TOOLS, max_tokens=8000)
            except RuntimeError as e:  # 重试后仍失败：这一篇记为无法判断，不拖垮整次运行
                llm_failed(b, self.id, e)
                if not self.finding:
                    self.finding = {"label": "unclear", "quote": "", "occurrence": "", "confidence": "low",
                                    "rationale": f"无法判断：模型调用失败（{str(e)[:80]}）", "llm_error": True}
                return
            am = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("reasoning_content"):
                am["reasoning_content"] = m["reasoning_content"]
            if m.get("tool_calls"):
                am["tool_calls"] = m["tool_calls"]
            self.msgs.append(am)
            if m.get("reasoning_content"):
                b.thought(self.id, m["reasoning_content"])
            if not m.get("tool_calls"):
                if m.get("content"):
                    b.say(self.id, _short(m["content"], 120))
                self.msgs.append({"role": "user", "content": "请调用工具继续，或用 submit_finding 提交结论。"})
                continue
            submitted, repeat = None, None
            for tc in m["tool_calls"]:  # 每个工具调用都要有对应的 tool 消息，否则下一轮（如回应质询）接口会拒绝
                name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                    if not isinstance(args, dict):
                        args = {}
                except json.JSONDecodeError:
                    args = {}
                if name == "submit_finding":
                    self.msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "已提交。"})
                    submitted = submitted or args
                    continue
                if submitted is not None or repeat:
                    self.msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行（本轮已提交结论或已触发保险）。"})
                    continue
                sig = tool_sig(name, args)
                seen[sig] = seen.get(sig, 0) + 1
                n = seen[sig]
                if stop_n is not None and n >= int(stop_n):
                    repeat = f"第 {n} 次以相同参数调用 {name}（{_short(sig, 100)}）"
                    self.msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行：重复调用保险已触发。"})
                    continue
                out = (await self._exec(name, args))[:TOOL_OUT_MAX]
                if hint_n is not None and n >= int(hint_n):
                    tail = f"；同样的调用到第 {int(stop_n)} 次会强制收尾，结论记为无法判断" if stop_n is not None else ""
                    out += (f"\n\n（系统提示：这是你第 {n} 次以相同参数调用 {name}，结果不会变。请换个思路——换关键词、换章节——"
                            f"或根据已读到的原文直接提交结论{tail}。）")
                self.msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": out})
            if submitted is not None:
                self.finding = {k: submitted.get(k) for k in ("label", "quote", "occurrence", "rationale", "confidence")}
                if self.finding["label"] not in LABELS:
                    self.finding["label"] = "unclear"
                b.say(self.id, f"结论：{LABELS[self.finding['label']]}。{_short(self.finding.get('rationale'), 80)}")
                return
            if repeat:
                self._fuse("repeat", repeat)
                return
        if not self.finding:
            self._fuse("steps", f"连续 {max_turns} 步仍未提交（{FUSE_NOTE}）")

    async def respond(self, challenge: str):
        """回应红队质询：可以继续读原文，直到重新提交（只受失控保险约束）。"""
        self.finding = None
        self.msgs.append({"role": "user", "content": f"红队审计官质询：{challenge}\n请据理回应：可以补读原文后坚持、修改或降级结论，然后重新调用 submit_finding。"})
        self.b.status(self.id, "working", "回应复核质疑")
        await self._loop()
        return self.finding

    def _finish(self):
        f = self.finding or {"label": "unclear", "quote": "", "occurrence": "", "confidence": "low", "rationale": "无法判断：未提交结论"}
        self.finding = f
        p = self.p
        occ = next((o for o in (self.loc or {}).get("occurrences", []) if o["occ"] == f.get("occurrence")), None)
        if self.doc and f.get("quote") and not (occ and quote_in_text(f["quote"], occ.get("paragraph") or "")):
            # 代码复核位置：按短引在全文中重新找段落，避免位置编号与短引对不上
            hit = next((p for p in self.doc.paras if quote_in_text(f["quote"], p["text"])), None)
            if hit:
                occ = {"occ": "relocated", "kind": "relocated", "para": hit["i"], "section": hit["section"] or "（未识别章节）",
                       "sentence": f["quote"], "paragraph": hit["text"]}
                self.b.decision_trace(self.id, "位置校正", "原文摘录不在所报位置，已按原文重新定位", {"para": hit["i"]})
        draft = {"paper_id": p.get("paperId"), "title": p.get("title"), "year": p.get("year"), "venue": p.get("venue"),
                 "authors": [a.get("name") for a in p.get("authors") or []], "arxiv": (p.get("externalIds") or {}).get("ArXiv"),
                 "doi": (p.get("externalIds") or {}).get("DOI"), "version": self.doc.version if self.doc else None,
                 "url": self.doc.url if self.doc else None, "finding": f, "location": occ,
                 "n_occurrences": len((self.loc or {}).get("occurrences", [])),
                 "occ_sections": list(dict.fromkeys(o["section"] for o in (self.loc or {}).get("occurrences", []))),
                 "analyst": self.id, "self_cite": self.item.get("_self"), "pick_reason": self.item.get("_pick_reason")}
        self.b.drafts[self.id] = draft
        self.b.write(self.id, "drafts", f"{LABELS[f['label']]}：{_short(p.get('title'), 40)}")
        if self.defer_final:
            self.b.status(self.id, "waiting", f"已提交（{LABELS[f['label']]}），等待核查与复核")
        else:
            self.b.status(self.id, "done" if f["label"] in ISSUABLE else "filtered", LABELS[f["label"]])
        return draft


# ---------------------------------------------------------------- 红队审计

AUDIT_SYS = f"""你是红队审计官，职责是防止过度拔高。你看不到分析员的推理，只看它提交的结论、短引和引用位置；你可以自己读原文核查。
{RULES}
逐项检查：短引是否支持所给标签；是否把数据复用写成方法采用；是否把背景或并列提及当成正面评价；是否把对比基线当成采用。
工作方式：
- 先看给出的位置附近原文。拿不准时自己用工具查：expand_context 读前后段落，read_section 读方法、实验等章节，
  search_text 在全文（含表格）搜方法名，看它是否只出现在相关工作或结果表的对比行里。每次调用都在 why 里写一句理由。
- 你只能维持或降低结论，不能上调。
- 降级、驳回或要求补证据时，在 evidence_quote 里给出你依据的原文（逐字英文片段），在 evidence_para 给出段落编号。
- 最后必须调用 submit_verdict 提交。"""

AUDIT_TOOLS = DOC_TOOLS + [
    _tool("submit_verdict", "提交审计结论", {
        "verdict": {"type": "string", "enum": ["pass", "downgrade", "reject", "need_more"]},
        "final_label": {"type": "string", "enum": list(LABELS)},
        "reason": {"type": "string", "description": "不超过 60 字的中文理由"},
        "request": {"type": "string", "description": "need_more 时要求分析员补充什么（中文），否则空串"},
        "evidence_quote": {"type": "string", "description": "你依据的原文，逐字英文片段（降级、驳回、要求补证据时必填）"},
        "evidence_para": {"type": "integer", "description": "依据所在段落编号"}}, ["verdict", "final_label", "reason"]),
]


class Auditor:
    id = "auditor"

    def __init__(self, ctx):
        self.ctx = ctx

    def _active_set(self) -> set[str]:
        """会话级在审案件集合（放在 ctx / board 上，避免多运行或并发串台）。"""
        s = getattr(self.ctx, "red_active", None)
        if s is None:
            s = getattr(self.ctx.board, "_red_active", None)
            if s is None:
                s = set()
                setattr(self.ctx.board, "_red_active", s)
        return s

    def deterministic(self, draft: dict, doc: Doc | None) -> list[str]:
        f, probs = draft["finding"], []
        if not doc:
            probs.append("无全文")
        elif not quote_in_text(f.get("quote") or "", doc.full_text + "\n" + "\n".join(p["text"] for p in doc.paras)):
            probs.append("短引在所读原文中找不到逐字对应")
        if not draft.get("location"):
            probs.append("没有给出有效的引用位置编号")
        return probs

    def _package(self, draft, analyst) -> str:
        f, loc, d = draft["finding"], draft.get("location") or {}, analyst.doc
        around = d.neighbors(loc["para"], 2, TOOL_OUT_MAX) if (d and loc.get("para") is not None) else (loc.get("paragraph") or "")
        mention = "\n---\n".join(d.search(self.ctx.target["short"], n=20, width=300)) if d else ""
        return (f"目标论文：{self.ctx.target['title']}（{self.ctx.target['short']}）\n施引论文：{draft['title']}\n"
                f"全文版本：{d.version if d else '无'}\n"
                f"分析员给出的标签：{f['label']}（{LABELS[f['label']]}）\n短引：{f.get('quote')}\n"
                f"引用位置：{loc.get('section')}（段落 #{loc.get('para')}）\n"
                f"位置附近原文：\n{around}\n\n全文中方法名出现处：\n{mention or '（无）'}\n\n"
                f"章节列表：{'；'.join(d.sections()) if d else '（无）'}")

    def _fuse_verdict(self, draft: dict, case_id: str, kind: str, detail: str) -> dict:
        record_fuse(self.ctx.board, "agent", case_id, kind, detail)
        self.ctx.board.say(case_id, f"达到保护限制：{detail}，交总控决定。")
        return {"verdict": "need_more", "final_label": draft["finding"]["label"],
                "reason": f"复核达到保护限制（{FUSE_KIND_ZH.get(kind, kind)}）：{detail}", "request": "", "fuse": kind}

    async def llm_audit(self, draft, analyst, case_id: str, state: dict) -> dict:
        """一轮复核：带单篇超时、轮数上限、防重复保护与多工具混排支持。不吞 asyncio.CancelledError。"""
        cfg = self.ctx.cfg
        wall = cfg_num(cfg, "auditor_wallclock_s", 600, "auditor_fuse_wallclock_s")
        work_secs = float(state.get("work_secs") or 0.0)
        left = None if wall is None else wall - work_secs
        t0 = time.monotonic()
        try:
            if left is not None and left <= 0:
                raise asyncio.TimeoutError
            return await asyncio.wait_for(self._audit_steps(draft, analyst, case_id, state), timeout=left)
        except asyncio.TimeoutError:
            used = work_secs + time.monotonic() - t0
            return self._fuse_verdict(draft, case_id, "wallclock", f"单篇累计复核 {used:.0f} s，超过限时 {wall:.0f} s 仍未提交")
        finally:
            state["work_secs"] = work_secs + time.monotonic() - t0

    async def _audit_steps(self, draft, analyst, case_id: str, state: dict) -> dict:
        b, d, cfg = self.ctx.board, analyst.doc, self.ctx.cfg
        pkg = self._package(draft, analyst)
        if not state.get("msgs"):
            state["msgs"] = [{"role": "system", "content": AUDIT_SYS}, {"role": "user", "content": pkg}]
            state["session"] = str(uuid.uuid4())
        else:
            state["msgs"].append({"role": "user", "content": "分析员回应了你的质询并重新提交（你仍看不到它的推理）。新的证据包：\n" + pkg})
        max_turns = int(cfg_num(cfg, "auditor_fuse_steps", 40) or 40)  # 失控保险，不是步数上限
        hint_n = cfg_num(cfg, "tool_repeat_hint", 3)
        stop_n = cfg_num(cfg, "tool_repeat_fuse", 5)
        seen: dict[str, int] = {}
        for step in range(1, max_turns + 1):
            force = step == max_turns
            msgs = state["msgs"] + ([{"role": "user", "content": "你已经连续调用了很多次工具仍未提交，请根据已读到的原文调用 submit_verdict 提交。"}] if force else [])
            b.status(case_id, "thinking", "独立复核" if step == 1 else f"核查原文（第 {step} 步）")
            try:
                m = await self.ctx.llm.chat(msgs, agent=case_id, role="auditor", session=state["session"], tools=AUDIT_TOOLS, max_tokens=8000)
            except RuntimeError as e:
                llm_failed(b, case_id, e)
                return {"verdict": "need_more", "final_label": draft["finding"]["label"],
                        "reason": f"复核调用失败（{str(e)[:80]}），交总控决定", "request": "", "llm_error": True}
            am = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("reasoning_content"):
                am["reasoning_content"] = m["reasoning_content"]
                b.thought(case_id, m["reasoning_content"])
            if m.get("tool_calls"):
                am["tool_calls"] = m["tool_calls"]
            state["msgs"].append(am)
            if not m.get("tool_calls"):
                txt = (m.get("content") or "").strip()
                st, en = txt.find("{"), txt.rfind("}")
                if st >= 0 and en > st:  # 少数情况下模型直接回 JSON
                    try:
                        v = json.loads(txt[st:en + 1])
                        if isinstance(v, dict) and v.get("verdict"):
                            return self._check_verdict(v, d, case_id)
                    except json.JSONDecodeError:
                        pass
                state["msgs"].append({"role": "user", "content": "请调用工具继续核查，或用 submit_verdict 提交。"})
                continue
            submitted, repeat = None, None
            for tc in m["tool_calls"]:  # 每个 tool_call 必须补齐对应 tool 消息，避免多工具混排或第二轮审查报 400
                name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                    if not isinstance(args, dict):
                        args = {}
                except json.JSONDecodeError:
                    args = {}
                if name == "submit_verdict":
                    state["msgs"].append({"role": "tool", "tool_call_id": tc["id"], "content": "已提交。"})
                    submitted = submitted or args
                    continue
                if submitted is not None or repeat:
                    state["msgs"].append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行（本轮已提交结论或已触发保险）。"})
                    continue
                sig = tool_sig(name, args)
                seen[sig] = seen.get(sig, 0) + 1
                n = seen[sig]
                if stop_n is not None and n >= int(stop_n):
                    repeat = f"第 {n} 次以相同参数调用 {name}（{_short(sig, 100)}）"
                    state["msgs"].append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行：重复调用保险已触发。"})
                    continue
                why = args.get("why") or ""
                if why and name not in ("expand_context", "read_section"):
                    b.say(case_id, why)
                out = (doc_tool(b, case_id, d, name, args, why) or "未知工具")[:TOOL_OUT_MAX]
                if hint_n is not None and n >= int(hint_n):
                    tail = f"；同样的调用到第 {int(stop_n)} 次会强制收尾并交 Commander 裁决" if stop_n is not None else ""
                    out += (f"\n\n（系统提示：这是你第 {n} 次以相同参数调用 {name}，结果不会变。请换个思路——换关键词、换章节——"
                            f"或根据已读到的原文直接调用 submit_verdict 提交{tail}。）")
                state["msgs"].append({"role": "tool", "tool_call_id": tc["id"], "content": out})
            if submitted is not None:
                return self._check_verdict(submitted, d, case_id)
            if repeat:
                return self._fuse_verdict(draft, case_id, "repeat", repeat)
        return self._fuse_verdict(draft, case_id, "steps", f"连续 {max_turns} 步仍未提交（{FUSE_NOTE}）")

    def _check_verdict(self, v: dict, d: Doc | None, case_id: str) -> dict:
        """代码复核审计员给的原文依据：能否在所读原文里逐字找到。"""
        out = {k: v.get(k) for k in ("verdict", "final_label", "reason", "request", "evidence_quote", "evidence_para")}
        out["verdict"] = out["verdict"] if out["verdict"] in ("pass", "downgrade", "reject", "need_more") else "need_more"
        out["reason"] = out.get("reason") or ""
        out["request"] = out.get("request") or ""
        q = out.get("evidence_quote") or ""
        if q:
            out["evidence_verified"] = bool(d and quote_in_text(q, d.full_text + "\n" + "\n".join(p["text"] for p in d.paras)))
            if not out["evidence_verified"]:
                out["reason"] += "（复核附上的原文依据未能逐字对上）"
        elif out["verdict"] in ("downgrade", "reject"):
            out["evidence_verified"] = False
            out["reason"] += "（复核未附原文依据）"
        return out

    async def review(self, analyst: Analyst, draft: dict) -> dict:
        b = self.ctx.board
        f = draft["finding"]
        cid = "auditor-" + analyst.id.split("-")[1]
        active = self._active_set()
        b.spawn(cid, "auditor_case", f"复核 · #{analyst.id.split('-')[1]}", parent="redteam",
                info={"desc": "独立复核员：看不到分析员的推理过程，自己翻原文核实结论是否成立", "paper": draft["title"],
                      "target": self.ctx.target["short"]})
        active.add(cid)
        b.status("redteam", "working", f"正在复核 {len(active)} 篇")
        b.msg("redteam", cid, "dispatch", f"复核 {analyst.id} 的结论")

        def _sub(fd, dr):
            loc = dr.get("location") or {}
            return f"{LABELS[fd['label']]}：原文摘录“{fd.get('quote') or ''}”（{loc.get('section') or '位置未知'}，段落 #{loc.get('para')}）"
        b.msg(analyst.id, cid, "submit", f"{LABELS[f['label']]}：{_short(f.get('quote'), 80)}", full=_sub(f, draft))
        b.status(cid, "working", "逐字核对原文摘录")
        history = []
        state: dict = {}
        try:
            for rnd in range(2):
                fused = getattr(self.ctx, "fused", None)
                if fused and fused():
                    verdict = {"verdict": "need_more", "final_label": f["label"],
                               "reason": "代表作或整次调研已达时长上限，结束复核并交总控决定",
                               "request": "", "fuse": "wallclock"}
                    history.append({"round": rnd + 1, "label": f["label"], "quote": f.get("quote"), **verdict, "deterministic": []})
                    break
                probs = self.deterministic(draft, analyst.doc)
                if probs:
                    verdict = {"verdict": "need_more", "final_label": f["label"], "reason": "；".join(probs),
                               "request": "请给出能在原文中逐字找到的原文摘录，并注明引用位置编号"}
                else:
                    verdict = await self.llm_audit(draft, analyst, cid, state)
                verdict["final_label"] = verdict.get("final_label") if verdict.get("final_label") in LABELS else f["label"]
                if STRENGTH[verdict["final_label"]] > STRENGTH[f["label"]]:
                    verdict["upgrade_blocked"] = verdict["final_label"]
                    verdict["reason"] = "（复核员提出上调，按规则不予上调）" + verdict.get("reason", "")
                history.append({"round": rnd + 1, "label": f["label"], "quote": f.get("quote"), **verdict, "deterministic": probs})
                v = verdict.get("verdict")
                if v == "pass" and verdict["final_label"] == f["label"]:
                    b.msg(cid, analyst.id, "verdict", f"通过：{_short(verdict.get('reason'), 70)}", full=f"通过：{verdict.get('reason', '')}")
                    break
                if verdict.get("fuse") or verdict.get("llm_error"):
                    b.msg(cid, analyst.id, "challenge", _short(verdict.get("reason") or "复核达到保护限制", 110), full=verdict.get("reason") or "")
                    break
                text = (f"{'未通过' if v == 'reject' else ('主张改为' if verdict.get('upgrade_blocked') else '下调为') + LABELS[verdict['final_label']] if v == 'downgrade' else '依据不足'}："
                        f"{verdict.get('reason', '')} {verdict.get('request', '')}").strip()
                if verdict.get("evidence_quote"):
                    text += f"\n复核原文依据（段落 #{verdict.get('evidence_para')}）：“{verdict['evidence_quote']}”"
                b.msg(cid, analyst.id, "challenge", _short(text, 110), full=text)
                if rnd == 1:
                    break
                new = await analyst.respond(text)
                if not new:
                    break
                draft = analyst._finish()
                f = draft["finding"]
                b.msg(analyst.id, cid, "rebuttal", f"{LABELS[f['label']]}：{_short(f.get('quote'), 70)}", full=_sub(f, draft))
                if f.get("fuse") or f.get("llm_error"):
                    history.append({"round": rnd + 2, "label": f["label"], "quote": f.get("quote"), "verdict": "need_more",
                                    "final_label": "unclear", "reason": f.get("rationale") or "分析员回应质疑时超时或调用失败",
                                    "request": "", "deterministic": []})
                    break
        finally:
            active.discard(cid)
            b.status("redteam", "working" if active else "idle", f"正在复核 {len(active)} 篇" if active else "")
        last = history[-1]
        agreed = last.get("verdict") == "pass" and last["final_label"] == f["label"]
        b.status(cid, "done" if agreed else "waiting", "通过" if agreed else "仍有分歧，上报")
        return {"draft": draft, "history": history, "agreed": agreed, "case": cid, "auditor_label": last["final_label"],
                "analyst_label": f["label"]}


# ---------------------------------------------------------------- Arbiter：复核分歧终裁（每桩分歧一个，挂在 Red Team 下）

ARBITER_SYS = f"""你是仲裁员 Arbiter，负责对一桩复核分歧做终裁。分析员与复核员对同一处引用给出了不同结论，双方已经过质询仍不一致。
{RULES}
你可以自己读原文（expand_context / read_section / search_text），每次调用都在 why 里写一句理由。
裁决只能三选一：analyst（支持分析员的标签）、auditor（支持复核员的标签）、uncertain（证据不足以判断，标为存疑，不计入收录）。
不能自创第三个标签，也不能比分析员的标签更强。
选 analyst 或 auditor 时必须在 evidence_quote 里给出支持该标签的原文（逐字英文片段）和段落编号；摘录对不上原文会被自动改判为存疑。
最后必须调用 submit_ruling 提交。"""

ARBITER_TOOLS = DOC_TOOLS + [
    _tool("submit_ruling", "提交终裁", {
        "ruling": {"type": "string", "enum": ["analyst", "auditor", "uncertain"]},
        "rationale": {"type": "string", "description": "不超过 80 字的中文理由"},
        "evidence_quote": {"type": "string", "description": "支持所选标签的原文，逐字英文片段（选 analyst/auditor 时必填）"},
        "evidence_para": {"type": "integer", "description": "依据所在段落编号"}}, ["ruling", "rationale"]),
]


class Arbiter:
    """复核分歧终裁：看原文、看双方理由，在双方标签中二选一或标为存疑。失败、超时一律按存疑兜底。"""

    def __init__(self, ctx):
        self.ctx = ctx

    def _package(self, draft, analyst, rv) -> str:
        f, loc, d = draft["finding"], draft.get("location") or {}, analyst.doc
        around = d.neighbors(loc["para"], 2, TOOL_OUT_MAX) if (d and loc.get("para") is not None) else (loc.get("paragraph") or "")
        hist = []
        for h in rv.get("history") or []:
            line = (f"第 {h.get('round')} 轮：分析员标签 {LABELS.get(h.get('label'), h.get('label'))}，摘录“{_short(h.get('quote'), 200)}”；"
                    f"复核员 {h.get('verdict')} → {LABELS.get(h.get('final_label'), h.get('final_label'))}：{h.get('reason') or ''}")
            if h.get("evidence_quote"):
                line += f"（复核员依据，段落 #{h.get('evidence_para')}：“{_short(h['evidence_quote'], 200)}”）"
            hist.append(line)
        return (f"目标论文：{self.ctx.target['title']}（{self.ctx.target['short']}）\n施引论文：{draft['title']}\n"
                f"分析员的标签：{rv['analyst_label']}（{LABELS[rv['analyst_label']]}）\n"
                f"复核员的标签：{rv['auditor_label']}（{LABELS[rv['auditor_label']]}）\n"
                f"分析员摘录：{f.get('quote')}\n分析员理由：{f.get('rationale') or ''}\n"
                f"引用位置：{loc.get('section')}（段落 #{loc.get('para')}）\n位置附近原文：\n{around}\n\n"
                f"质询记录：\n" + "\n".join(hist) + f"\n\n章节列表：{'；'.join(d.sections()) if d else '（无）'}")

    def _fallback(self, aid: str, why: str, kind: str | None = None) -> dict:
        if kind:
            record_fuse(self.ctx.board, "agent", aid, kind, why)
        return {"decision": "mark_uncertain", "ruling": "uncertain", "fallback": True, "rationale": f"{why}，按保守规则标为存疑"}

    async def judge(self, analyst, draft: dict, rv: dict, seq: int) -> dict:
        b, cfg = self.ctx.board, self.ctx.cfg
        aid = f"arbiter-{seq}"
        b.spawn(aid, "arbiter", f"仲裁 · #{analyst.id.split('-')[1]}", parent="redteam",
                info={"desc": "仲裁员：读原文和双方理由，对复核分歧做终裁", "paper": draft["title"], "target": self.ctx.target["short"]})
        b.msg(rv["case"], aid, "escalate", f"{analyst.id} 仍有分歧：分析员={LABELS[rv['analyst_label']]}，复核员={LABELS[rv['auditor_label']]}")
        b.status(rv["case"], "done", "已上报仲裁")
        wall = cfg_num(cfg, "arbiter_wallclock_s", 600)
        try:
            out = await asyncio.wait_for(self._steps(analyst, draft, rv, aid), timeout=wall)
        except asyncio.TimeoutError:
            out = self._fallback(aid, f"仲裁超过限时 {wall:.0f} s 仍未提交", "wallclock")
        lab = {"analyst": rv["analyst_label"], "auditor": rv["auditor_label"]}.get(out.get("ruling"))
        out["label"] = lab
        out["arbiter"] = aid
        txt = (f"支持{'分析员' if out['ruling'] == 'analyst' else '复核员'}：{LABELS[lab]}" if lab else "标为存疑") + f"。{out.get('rationale', '')}"
        if out.get("evidence_quote") and lab:
            txt += f"\n依据（段落 #{out.get('evidence_para')}）：“{out['evidence_quote']}”"
        b.msg(aid, analyst.id, "decision", _short(txt, 110), full=txt)
        b.decision_trace(aid, "分歧终裁", out.get("rationale", ""), {"analyst": analyst.id, "ruling": out["ruling"], "label": lab})
        b.status(aid, "done", (f"终裁：{LABELS[lab]}" if lab else "终裁：存疑"))
        return out

    async def _steps(self, analyst, draft, rv, aid) -> dict:
        b, d, cfg = self.ctx.board, analyst.doc, self.ctx.cfg
        msgs = [{"role": "system", "content": ARBITER_SYS}, {"role": "user", "content": self._package(draft, analyst, rv)}]
        session = str(uuid.uuid4())
        max_turns = int(cfg_num(cfg, "arbiter_fuse_steps", 40) or 40)
        stop_n = cfg_num(cfg, "tool_repeat_fuse", 5)
        seen: dict[str, int] = {}
        same = rv["analyst_label"] == rv["auditor_label"]
        for step in range(1, max_turns + 1):
            force = step == max_turns
            ask = msgs + ([{"role": "user", "content": "请根据已读到的原文调用 submit_ruling 提交。"}] if force else [])
            b.status(aid, "thinking", "阅读双方理由" if step == 1 else f"核查原文（第 {step} 步）")
            try:
                m = await self.ctx.llm.chat(ask, agent=aid, role="arbiter", session=session, tools=ARBITER_TOOLS, max_tokens=8000)
            except RuntimeError as e:
                llm_failed(b, aid, e)
                return self._fallback(aid, f"仲裁调用失败（{str(e)[:60]}）")
            am = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("reasoning_content"):
                am["reasoning_content"] = m["reasoning_content"]
                b.thought(aid, m["reasoning_content"])
            if m.get("tool_calls"):
                am["tool_calls"] = m["tool_calls"]
            msgs.append(am)
            if not m.get("tool_calls"):
                msgs.append({"role": "user", "content": "请调用工具继续核查，或用 submit_ruling 提交。"})
                continue
            ruling, repeat = None, None
            for tc in m["tool_calls"]:
                name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                    args = args if isinstance(args, dict) else {}
                except json.JSONDecodeError:
                    args = {}
                if name == "submit_ruling":
                    msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "已提交。"})
                    ruling = ruling or args
                    continue
                if ruling is not None or repeat:
                    msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行（本轮已提交或已触发保险）。"})
                    continue
                sig = tool_sig(name, args)
                seen[sig] = seen.get(sig, 0) + 1
                if stop_n is not None and seen[sig] >= int(stop_n):
                    repeat = f"第 {seen[sig]} 次以相同参数调用 {name}"
                    msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行：重复调用保险已触发。"})
                    continue
                why = args.get("why") or ""
                if why and name not in ("expand_context", "read_section"):
                    b.say(aid, why)
                out = (doc_tool(b, aid, d, name, args, why) or "未知工具")[:TOOL_OUT_MAX]
                msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": out})
            if ruling is not None:
                return self._check(ruling, d, rv, same)
            if repeat:
                return self._fallback(aid, repeat, "repeat")
        return self._fallback(aid, f"连续 {max_turns} 步仍未提交", "steps")

    @staticmethod
    def _check(v: dict, d, rv: dict, same: bool) -> dict:
        """代码核对：判决只能在双方标签里选；选了标签就必须附上能逐字对上原文的摘录。"""
        r = v.get("ruling") if v.get("ruling") in ("analyst", "auditor", "uncertain") else "uncertain"
        out = {"ruling": r, "rationale": v.get("rationale") or "", "evidence_quote": v.get("evidence_quote") or "",
               "evidence_para": v.get("evidence_para")}
        if same and r == "auditor":
            out["ruling"] = r = "analyst"  # 双方标签相同时两种支持等价
        if r != "uncertain":
            q = out["evidence_quote"]
            ok = bool(q and d and quote_in_text(q, d.full_text + "\n" + "\n".join(p["text"] for p in d.paras)))
            out["evidence_verified"] = ok
            if not ok:
                out["ruling"] = "uncertain"
                out["rationale"] += "（未附原文依据或依据对不上原文，改判为存疑）"
        out["decision"] = "mark_uncertain" if out["ruling"] == "uncertain" else "ruled"
        return out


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


# ---------------------------------------------------------------- 生态深挖与生态红队（EcoAnalyst + EcoAuditor）

ECO_LABELS = {
    "official_repo": "官方开源实现",
    "third_party_adoption": "第三方项目采用/复现",
    "third_party_extension": "第三方扩展/集成应用",
    "benchmark_or_collection": "榜单/综述仓库收录",
    "industry_product": "产业：产品或服务集成",
    "industry_adoption": "产业：企业技术采用",
    "platform_hosting": "产业：平台官方托管",
    "unrelated_collision": "同名撞车或无关项目",
    "unclear": "证据不足、无法确认",
}
ECO_STRENGTH = {
    "industry_product": 4,
    "industry_adoption": 3,
    "platform_hosting": 2,
    "third_party_extension": 4,
    "third_party_adoption": 3,
    "official_repo": 2,
    "benchmark_or_collection": 1,
    "unrelated_collision": 0,
    "unclear": 0,
}
ECO_ISSUABLE = {"official_repo", "third_party_adoption", "third_party_extension", "benchmark_or_collection",
                "industry_product", "industry_adoption", "platform_hosting"}
ECO_INDUSTRY = {"industry_product", "industry_adoption", "platform_hosting"}


def eco_weaker(a: str, b: str) -> str:
    return a if ECO_STRENGTH.get(a, 0) <= ECO_STRENGTH.get(b, 0) else b


ECO_RULES = """生态核查判定口径（必须严格遵守）：
- official_repo：目标论文作者团队自己发布的官方开源代码/数据/模型仓库（需核对论文标题、作者或 arXiv/ACL 链接）。
- third_party_adoption：非原论文作者的第三方开源项目/框架/工具直接复现、集成或使用了目标论文的方法或代码。
- third_party_extension：第三方在目标论文方法或代码基础上做了明确扩展、改进或二开产品化。
- benchmark_or_collection：仅在 Awesome 列表、论文汇总仓库、榜单或教程中收录/提及，未见代码采用。
- unrelated_collision：仅仅缩写/关键词重名，实际上是别的论文、别的工具或无关项目（例如把 Google 的同名数据集误匹配给目标论文）。
- industry_product：某公司在**自己的**产品页、开发文档或服务说明里写明产品/服务使用或集成了目标论文的方法或模型。
- industry_adoption：某公司在**自己的**技术博客、技术报告或工程文档里明确说明采用了目标论文的方法或模型。
- platform_hosting：云平台或模型平台（如云厂商模型库、模型市场）**官方**上架了目标论文的模型（页面属于该平台本身）。
- 产业类结论的 quote 必须逐字摘自该公司或平台自己域名下的页面；新闻报道、第三方转述、个人博客只能当线索，不能单独构成产业结论（只有这些时提交 unclear）。
- unclear：README 与网页信息不足以确认是否与目标论文有关。
严禁拔高：不能把作者官方仓说成第三方采用；不能把 Awesome 列表说成采用；不能把关键词撞车的无关仓库归入生态；quote 必须逐字摘自已读到的 README、网页正文或搜索摘要。"""


ECO_ANALYST_SYS = f"""你是生态调研分析员（EcoAnalyst），负责深入核实某个候选开源仓库（或目标论文的外部开源/产业生态）与目标论文的真实关系。
{ECO_RULES}
工作方式：
- 认真核对 README 中的论文标题、作者名、年份、arXiv/DOI 链接或 BibTeX，排除同名撞车。
- 如需核查仓库 README 里的关联项目或外部生态，可调用 read_readme、web_fetch（限允许链接）或 web_search（单实例最多 2 次）。
- 每次调用工具必须在 why 中用一句中文写清理由。
- 最后必须调用 submit_eco_finding 提交结论。"""


ECO_INDUSTRY_SYS = f"""你是产业生态调研分析员（EcoAnalyst · 产业线），负责查明目标论文在产业界的真实落地：公司产品或服务集成、企业技术采用、云/模型平台官方托管。
{ECO_RULES}
工作方式：
- 用 web_search 找公司产品页、开发文档、技术博客、云平台模型页中明确提到目标论文方法名或模型名的页面，再用 web_fetch 打开原页核对。
- 必须核对页面确实指向目标论文（方法名、论文标题、作者或 arXiv 链接），排除同名撞车；只在新闻或第三方文章里出现的，不能算产业结论。
- 每次调用工具必须在 why 中用一句中文写清理由。
- 最后调用 submit_eco_finding 提交一条最有代表性、证据最硬的产业结论；找不到可核实的公司或平台自有页面时提交 unclear。"""


ECO_ANALYST_TOOLS = [
    _tool("read_readme", "读取指定 GitHub 仓库的 README 原文（格式 owner/repo）",
          {"repo": {"type": "string", "description": "owner/repo 格式仓库全名"}}, ["repo"]),
    _tool("web_fetch", "抓取指定公开网页正文（仅限搜索结果或 README/已抓页中的链接）",
          {"url": {"type": "string", "description": "公开 http/https URL"}}, ["url"]),
    _tool("web_search", "搜索该论文相关的官方代码库、第三方复现或开源生态（单实例最多 2 次）",
          {"query": {"type": "string", "description": "英文检索词"}}, ["query"]),
    _tool("submit_eco_finding", "提交生态核查结论", {
        "label": {"type": "string", "enum": list(ECO_LABELS)},
        "repo_or_project": {"type": "string", "description": "被核实的项目或仓库名（如 owner/repo 或项目名）"},
        "source_url": {"type": "string", "description": "核实依据对应的真实 URL"},
        "quote": {"type": "string", "description": "逐字摘自所读 README/网页/搜索摘要的原文片段（15-300 字符；unrelated_collision 或 unclear 可给最能说明无关/缺失的一句）"},
        "rationale": {"type": "string", "description": "不超过 90 字的中文理由，说明它与目标论文的真实关系及核实依据"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
    }, ["label", "repo_or_project", "source_url", "quote", "rationale"]),
]


ECO_AUDIT_SYS = f"""你是生态红队审计官（Eco Red Team），职责是独立复核 EcoAnalyst 提交的开源/生态证据，严防同名撞车和过度拔高。
你看不到 EcoAnalyst 的推理，只看它提交的项目名、标签、短引、来源 URL 和原始 README/网页摘录；你也可以自己调用 read_readme / web_fetch 核查原文。
{ECO_RULES}
逐项核查：
1. 是否为同名撞车（例如缩写相同但对应完全不同的论文/作者/机构）；
2. 是否把官方仓库错标为第三方采用，或把 Awesome 收录错标为采用/扩展；
3. 短引是否在 README 或网页原文中逐字出现，且确实支撑所给标签。
规则：你只能维持或降级/驳回，不能上调；降级、驳回或要求补证据时，必须在 evidence_quote 给出逐字原文依据；最后必须调用 submit_verdict。"""


ECO_AUDIT_TOOLS = [
    _tool("read_readme", "独立读取指定 GitHub 仓库的 README 原文（格式 owner/repo）",
          {"repo": {"type": "string"}}, ["repo"]),
    _tool("web_fetch", "独立抓取来源或相关公开网页正文（限允许链接）",
          {"url": {"type": "string"}}, ["url"]),
    _tool("submit_verdict", "提交生态审计结论", {
        "verdict": {"type": "string", "enum": ["pass", "downgrade", "reject", "need_more"]},
        "final_label": {"type": "string", "enum": list(ECO_LABELS)},
        "reason": {"type": "string", "description": "不超过 70 字的中文理由"},
        "request": {"type": "string", "description": "need_more 时要求 EcoAnalyst 补充什么，否则空串"},
        "evidence_quote": {"type": "string", "description": "逐字原文依据（降级/驳回/要求补证据时必填）"},
    }, ["verdict", "final_label", "reason"]),
]


_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>()\"'\]]{6,300}")


def _extract_urls_from_text(text: str) -> list[str]:
    out, seen = [], set()
    for m in _URL_IN_TEXT_RE.findall(text or ""):
        u = m.rstrip(".,;:!)")
        if u not in seen and "arxiv.org" not in u.lower():
            seen.add(u)
            out.append(u)
            if len(out) >= 40:
                break
    return out


class EcoAnalyst:
    """挂在 EcoScout 下的生态深挖智能体：核实单个高星仓库或做综合生态深查。"""

    def __init__(self, aid: str, parent: str, ctx, repo: dict | None = None, *,
                 fallback_repos: list[dict] | None = None, hf_models: list[dict] | None = None,
                 mode: str = "open_source", hf_extra: dict | None = None):
        self.id = aid
        self.mode = mode  # open_source：开源仓库核查；industry：产业生态（产品/企业采用/平台托管）
        self.hf_extra = hf_extra or {}
        self.search_cap = int(cfg_num(ctx.cfg, "eco_industry_search_cap", 6) or 6) if mode == "industry" else 2
        self.parent = parent
        self.ctx = ctx
        self.repo = repo  # 单仓模式下的仓库 dict；None 表示无高星时的综合生态模式
        self.fallback_repos = fallback_repos or []
        self.hf_models = hf_models or []
        self.msgs: list[dict] = []
        self.session = str(uuid.uuid4())
        self.finding: dict | None = None
        self.turns = 0
        self.work_secs = 0.0
        self.search_used = 0
        self.corpus: dict[str, str] = {}       # source_url -> 已读原文文本（供逐字校验与红队共享）
        self.readmes: dict[str, dict] = {}     # full_name -> readme 结果
        self.allowed_urls: set[str] = set()

    @property
    def b(self):
        return self.ctx.board

    def _fuse(self, kind: str, detail: str):
        if not self.finding:
            proj = (self.repo or {}).get("name") or f"{self.ctx.target['short']} 生态汇总"
            url = (self.repo or {}).get("url") or ""
            self.finding = {"label": "unclear", "repo_or_project": proj, "source_url": url, "quote": "",
                            "confidence": "low", "fuse": kind, "rationale": f"无法确认：{detail}（已达保护限制）"}
        record_fuse(self.b, "agent", self.id, kind, detail)
        self.b.say(self.id, f"达到保护限制：{detail}，结论记为“无法确认”。")

    async def _read_repo(self, full_name: str, default_branch: str | None = None) -> dict:
        fn = (full_name or "").strip().strip("/")
        if fn in self.readmes:
            return self.readmes[fn]
        r = await self.ctx.eco_readme(fn, default_branch)
        self.readmes[fn] = r
        if r.get("ok") and r.get("text"):
            u = r.get("url") or f"https://github.com/{fn}"
            self.corpus[u] = r["text"]
            self.corpus[f"https://github.com/{fn}"] = r["text"]
            self.allowed_urls.add(u)
            self.allowed_urls.add(f"https://github.com/{fn}")
            for sl in _extract_urls_from_text(r["text"]):
                self.allowed_urls.add(sl)
        return r

    async def _exec(self, name: str, args: dict) -> str:
        why = args.get("why") or ""
        if why and name not in ("read_readme",):
            self.b.say(self.id, why)
        if name == "read_readme":
            rp = (args.get("repo") or "").strip()
            self.b.status(self.id, "working", f"读 README：{rp}")
            self.b.decision_trace(self.id, "读仓库 README", why or f"读取 {rp} README", {"repo": rp})
            br = self.repo.get("default_branch") if (self.repo and self.repo.get("name") == rp) else None
            r = await self._read_repo(rp, br)
            if not r.get("ok"):
                return f"读取 {rp} README 失败：{r.get('error')}"
            return f"仓库 {rp} README（URL: {r.get('url')}）：\n{r['text']}"
        if name == "web_fetch":
            u = (args.get("url") or "").strip()
            if not u:
                return "参数错误：url 不能为空。"
            if u not in self.allowed_urls:
                return "拒绝抓取：该 URL 不在允许列表中（仅限仓库链接、搜索结果 URL 或 README/已抓页面中的公开链接）。"
            self.b.status(self.id, "working", f"抓取生态网页：{_short(u, 45)}")
            fr = await self.ctx.eco_fetch(u)
            if not fr.get("ok"):
                return f"抓取失败：{fr.get('error')}"
            final_u = fr.get("url") or u
            body = fr.get("text") or ""
            self.corpus[u] = body
            self.corpus[final_u] = body
            self.allowed_urls.add(final_u)
            for sl in fr.get("links") or []:
                self.allowed_urls.add(sl)
            return f"抓取成功（终址：{final_u}）\n标题：{fr.get('title') or '无'}\n正文：\n{body}"
        if name == "web_search":
            q = (args.get("query") or "").strip()
            if not q:
                return "参数错误：query 不能为空。"
            if self.search_used >= self.search_cap:
                return f"已达本分析员 web_search 上限（{self.search_cap} 次），请基于已读材料调用 read_readme / web_fetch 或 submit_eco_finding。"
            if not getattr(self.ctx, "eco_search", None):
                return "未配置网页搜索，请基于仓库 README 判断并提交。"
            self.search_used += 1
            self.b.status(self.id, "working", f"生态检索：{_short(q, 40)}")
            results, err = await self.ctx.eco_search(self.id, q, f"核实 {self.ctx.target['short']} 开源生态")
            if err:
                return f"搜索失败：{err}"
            if not results:
                return "搜索无结果。"
            lines = []
            for i, r in enumerate(results):
                u = (r.get("url") or "").strip()
                if u:
                    self.allowed_urls.add(u)
                    self.corpus[u] = f"{r.get('title') or ''} {r.get('snippet') or ''}"
                lines.append(f"[{i}] {r.get('title')}\n    URL: {u}\n    摘要: {r.get('snippet')}")
            return f"搜索结果（共 {len(results)} 条，剩余搜索额度：{self.search_cap - self.search_used} 次）：\n" + "\n".join(lines)
        return f"未知工具：{name}"

    async def run(self) -> dict:
        b = self.b
        t = self.ctx.target
        title_lbl = (f"产业生态 · {t['short']}" if self.mode == "industry"
                     else (f"生态 · {self.repo['name']}" if self.repo else f"生态综合 · {t['short']}"))
        b.spawn(self.id, "eco_analyst", _short(title_lbl, 44), parent=self.parent,
                info={"desc": ("产业生态核查智能体：查公司产品页、技术博客、开发文档与平台模型页，只认公司或平台自有页面"
                               if self.mode == "industry" else "开源生态核查智能体：核实仓库 README 与网页内容，排除同名无关项目"),
                      "mode": self.mode,
                      "repo": (self.repo or {}).get("name"), "stars": (self.repo or {}).get("stars"),
                      "target": t["short"]})
        b.msg(self.parent, self.id, "dispatch", f"核查 {(self.repo or {}).get('name') or (t['short'] + ' 开源生态')}")
        fused = getattr(self.ctx, "fused", None)
        if fused and fused():
            self.finding = {"label": "unclear", "repo_or_project": (self.repo or {}).get("name") or t["short"],
                            "source_url": (self.repo or {}).get("url") or "", "quote": "", "confidence": "low",
                            "rationale": "已达时长上限，未启动开源项目核查", "skipped_by_fuse": True}
            b.status(self.id, "filtered", "已达时限，未核查")
            return self._finish()

        if self.mode == "industry":
            hx = self.hf_extra
            hf_lines = [f"- HF 模型 {m.get('id')}（downloads={m.get('downloads')}, likes={m.get('likes')}）" for m in self.hf_models[:6]]
            user = (f"目标论文：{t['title']}（简称 {t['short']}，年份 {t.get('year')}）\n"
                    f"目标论文作者：{', '.join((t.get('authors') or [])[:12])}\n"
                    f"目标论文摘要：{t.get('summary') or '（无）'}\n\n"
                    "Hugging Face 参考数据（只作线索，不能单独构成产业结论）：\n"
                    + ("\n".join(hf_lines) if hf_lines else "（无相关模型）") + "\n"
                    + (f"- 以 {hx.get('base_model')} 为基础模型派生的模型：{hx.get('derived_n')} 个\n" if hx.get("base_model") else "")
                    + (f"- 名称含 {t['short']} 的 Spaces：{hx.get('spaces_n')} 个\n" if hx.get("spaces_n") is not None else "")
                    + f"\n请用 web_search（最多 {self.search_cap} 次）与 web_fetch 查找公司或平台自有页面上的产业落地证据，核实后提交一条最有代表性的产业结论。")
        elif self.repo:
            if self.repo.get("url"):
                self.allowed_urls.add(self.repo["url"])
            if self.repo.get("homepage"):
                self.allowed_urls.add(self.repo["homepage"])
            b.status(self.id, "working", f"读取 {self.repo['name']} README")
            rm = await self._read_repo(self.repo["name"], self.repo.get("default_branch"))
            rm_txt = f"README 原文（{rm.get('url')}）：\n{rm['text']}" if rm.get("ok") else f"README 读取失败：{rm.get('error')}"
            user = (f"目标论文：{t['title']}（简称 {t['short']}，年份 {t.get('year')}）\n"
                    f"目标论文作者：{', '.join((t.get('authors') or [])[:12])}\n"
                    f"目标论文摘要：{t.get('summary') or '（无）'}\n\n"
                    f"待核查 GitHub 仓库：{self.repo['name']}\n"
                    f"URL：{self.repo.get('url')} | Stars：{self.repo.get('stars')} | Forks：{self.repo.get('forks')}\n"
                    f"仓库简介：{self.repo.get('desc') or '（空）'}\n"
                    f"主页：{self.repo.get('homepage') or '（空）'}\n\n{rm_txt}\n\n"
                    "请仔细核查这个仓库与目标论文的真实关系（尤其检查是否只是缩写/关键词同名撞车），给出逐字摘自 README 或网页的 quote 并调用 submit_eco_finding。")
        else:
            cand_lines = []
            for rp in self.fallback_repos[:4]:
                if rp.get("url"):
                    self.allowed_urls.add(rp["url"])
                rm = await self._read_repo(rp["name"], rp.get("default_branch"))
                snip = (rm.get("text") or "")[:2000] if rm.get("ok") else f"（README 不可读：{rm.get('error')}）"
                cand_lines.append(f"- 仓库 {rp['name']}（★{rp.get('stars')}，{rp.get('url')}）：{rp.get('desc') or '无简介'}\n  README 片段：{snip}")
            hf_lines = [f"- HF 模型 {m.get('id')}（downloads={m.get('downloads')}, likes={m.get('likes')}）" for m in self.hf_models[:6]]
            user = (f"目标论文：{t['title']}（简称 {t['short']}，年份 {t.get('year')}）\n"
                    f"目标论文作者：{', '.join((t.get('authors') or [])[:12])}\n"
                    f"目标论文摘要：{t.get('summary') or '（无）'}\n\n"
                    "GitHub 上未发现达到高星门槛的仓库。以下是低星候选与 Hugging Face 检索结果，你也可以用 web_search（最多 2 次）核查该论文是否有官方代码库或外部开源采用：\n"
                    + ("\n".join(cand_lines) if cand_lines else "（GitHub 无候选仓库）") + "\n"
                    + ("\n".join(hf_lines) if hf_lines else "（Hugging Face 无候选模型）")
                    + "\n\n请核实后提交最具代表性的一条真实生态结论（若均无关或找不到，提交 unrelated_collision 或 unclear）。")

        self.msgs = [{"role": "system", "content": ECO_INDUSTRY_SYS if self.mode == "industry" else ECO_ANALYST_SYS},
                     {"role": "user", "content": user}]
        await self._loop()
        return self._finish()

    async def _loop(self):
        cfg = self.ctx.cfg
        wall = cfg_num(cfg, "eco_wallclock_s", 240)
        left = None if wall is None else wall - self.work_secs
        t0 = time.monotonic()
        try:
            if left is not None and left <= 0:
                raise asyncio.TimeoutError
            await asyncio.wait_for(self._steps(), timeout=left)
        except asyncio.TimeoutError:
            used = self.work_secs + time.monotonic() - t0
            self._fuse("wallclock", f"生态核查累计耗时 {used:.0f} s，超过墙钟保险 {wall:.0f} s")
        finally:
            self.work_secs += time.monotonic() - t0

    async def _steps(self):
        b, cfg = self.b, self.ctx.cfg
        max_turns = int(cfg_num(cfg, "eco_fuse_steps", 20) or 20)
        hint_n = cfg_num(cfg, "tool_repeat_hint", 3)
        stop_n = cfg_num(cfg, "tool_repeat_fuse", 5)
        seen: dict[str, int] = {}
        start = self.turns
        while self.turns - start < max_turns:
            self.turns += 1
            b.status(self.id, "thinking", f"第 {self.turns} 轮核查")
            force = (self.turns - start) == max_turns
            msgs = self.msgs + ([{"role": "user", "content": "已连续调用多轮工具仍未提交，请立即调用 submit_eco_finding 提交结论。"}] if force else [])
            try:
                m = await self.ctx.llm.chat(msgs, agent=self.id, role="eco_analyst", session=self.session,
                                            tools=ECO_ANALYST_TOOLS, max_tokens=5000)
            except RuntimeError as e:
                llm_failed(b, self.id, e)
                if not self.finding:
                    proj = (self.repo or {}).get("name") or self.ctx.target["short"]
                    self.finding = {"label": "unclear", "repo_or_project": proj, "source_url": (self.repo or {}).get("url") or "",
                                    "quote": "", "confidence": "low", "rationale": f"生态核查调用失败（{str(e)[:80]}）", "llm_error": True}
                return
            am = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("reasoning_content"):
                am["reasoning_content"] = m["reasoning_content"]
                b.thought(self.id, m["reasoning_content"])
            if m.get("tool_calls"):
                am["tool_calls"] = m["tool_calls"]
            self.msgs.append(am)
            if not m.get("tool_calls"):
                self.msgs.append({"role": "user", "content": "请调用工具核查，或调用 submit_eco_finding 提交结论。"})
                continue
            submitted, repeat = None, None
            for tc in m["tool_calls"]:
                name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                    if not isinstance(args, dict):
                        args = {}
                except json.JSONDecodeError:
                    args = {}
                if name == "submit_eco_finding":
                    self.msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "已提交。"})
                    submitted = submitted or args
                    continue
                if submitted is not None or repeat:
                    self.msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行（本轮已提交或已触发保险）。"})
                    continue
                sig = tool_sig(name, args)
                seen[sig] = seen.get(sig, 0) + 1
                n = seen[sig]
                if stop_n is not None and n >= int(stop_n):
                    repeat = f"第 {n} 次以相同参数调用 {name}（{_short(sig, 80)}）"
                    self.msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行：重复调用保险已触发。"})
                    continue
                out = (await self._exec(name, args))[:TOOL_OUT_MAX]
                if hint_n is not None and n >= int(hint_n):
                    out += f"\n\n（系统提示：这是第 {n} 次以相同参数调用 {name}，请换策略或直接调用 submit_eco_finding。）"
                self.msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": out})
            if submitted is not None:
                lab = submitted.get("label") if submitted.get("label") in ECO_LABELS else "unclear"
                self.finding = {
                    "label": lab,
                    "repo_or_project": (submitted.get("repo_or_project") or (self.repo or {}).get("name") or self.ctx.target["short"]).strip(),
                    "source_url": (submitted.get("source_url") or (self.repo or {}).get("url") or "").strip(),
                    "quote": (submitted.get("quote") or "").strip(),
                    "rationale": (submitted.get("rationale") or "").strip(),
                    "confidence": submitted.get("confidence") or "medium",
                }
                b.say(self.id, f"生态结论：{ECO_LABELS[lab]}（{self.finding['repo_or_project']}）。{_short(self.finding['rationale'], 80)}")
                return
            if repeat:
                self._fuse("repeat", repeat)
                return
        if not self.finding:
            self._fuse("steps", f"连续 {max_turns} 步仍未提交（{FUSE_NOTE}）")

    async def respond(self, challenge: str):
        self.finding = None
        self.msgs.append({"role": "user", "content": f"生态红队审计官质询：{challenge}\n请补查或重核 README/网页后坚持、修改或降级结论，并重新调用 submit_eco_finding。"})
        self.b.status(self.id, "working", "回应开源复核质疑")
        await self._loop()
        return self.finding

    def _finish(self) -> dict:
        f = self.finding or {"label": "unclear", "repo_or_project": (self.repo or {}).get("name") or self.ctx.target["short"],
                             "source_url": (self.repo or {}).get("url") or "", "quote": "", "rationale": "未提交结论", "confidence": "low"}
        self.finding = f
        draft = {
            "target": self.ctx.target["short"],
            "eco_analyst": self.id,
            "repo": (self.repo or {}).get("name") or f["repo_or_project"],
            "mode": self.mode,
            "stars": (self.repo or {}).get("stars"),
            "forks": (self.repo or {}).get("forks"),
            "url": f.get("source_url") or (self.repo or {}).get("url") or "",
            "finding": f,
        }
        self.b.status(self.id, "done" if f["label"] in ECO_ISSUABLE else "filtered", ECO_LABELS[f["label"]])
        return draft


class EcoAuditor:
    """生态红队（Eco Red Team）：代码方盒 id='eco_redteam'，每案派生朝上独立审计员 eco-auditor-XX。"""
    id = "eco_redteam"

    def __init__(self, ctx):
        self.ctx = ctx

    def _active_set(self) -> set[str]:
        s = getattr(self.ctx, "eco_red_active", None)
        if s is None:
            s = getattr(self.ctx.board, "_eco_red_active", None)
            if s is None:
                s = set()
                setattr(self.ctx.board, "_eco_red_active", s)
        return s

    def deterministic(self, draft: dict, eco_an: EcoAnalyst) -> list[str]:
        f, probs = draft["finding"], []
        q = (f.get("quote") or "").strip()
        if not q or len(_norm(q)) < 12:
            probs.append("缺少有效的原文短引（至少 12 字符）")
            return probs
        corpus_all = "\n".join(eco_an.corpus.values())
        if not corpus_all or not quote_in_text(q, corpus_all):
            probs.append("短引在已读 README 或网页原文中找不到逐字对应")
        return probs

    def _package(self, draft: dict, eco_an: EcoAnalyst) -> str:
        f = draft["finding"]
        t = self.ctx.target
        src_u = f.get("source_url") or draft.get("url") or ""
        src_txt = eco_an.corpus.get(src_u) or "\n---\n".join(list(eco_an.corpus.values())[:2])
        return (f"目标论文：{t['title']}（简称 {t['short']}，年份 {t.get('year')}）\n"
                f"目标论文作者：{', '.join((t.get('authors') or [])[:12])}\n"
                f"候选项目/仓库：{draft['repo']}（Stars={draft.get('stars')}，URL={src_u}）\n"
                f"EcoAnalyst 给出的标签：{f['label']}（{ECO_LABELS[f['label']]}）\n"
                f"短引：{f.get('quote')}\n理由：{f.get('rationale')}\n\n"
                f"原始 README/网页正文摘录：\n{(src_txt or '（无，请调用 read_readme 或 web_fetch 独立核查）')[:12000]}")

    def _check_verdict(self, v: dict, corpus_map: dict[str, str]) -> dict:
        out = {k: v.get(k) for k in ("verdict", "final_label", "reason", "request", "evidence_quote")}
        out["verdict"] = out["verdict"] if out["verdict"] in ("pass", "downgrade", "reject", "need_more") else "need_more"
        out["reason"] = out.get("reason") or ""
        out["request"] = out.get("request") or ""
        q = (out.get("evidence_quote") or "").strip()
        full_txt = "\n".join(corpus_map.values())
        if q:
            out["evidence_verified"] = bool(full_txt and quote_in_text(q, full_txt))
            if not out["evidence_verified"]:
                out["reason"] += "（开源复核依据未能逐字核对）"
        elif out["verdict"] in ("downgrade", "reject"):
            out["evidence_verified"] = False
            out["reason"] += "（开源复核未附原文依据）"
        return out

    async def llm_audit(self, draft: dict, eco_an: EcoAnalyst, case_id: str, state: dict) -> dict:
        cfg = self.ctx.cfg
        wall = cfg_num(cfg, "eco_wallclock_s", 240)
        work_secs = float(state.get("work_secs") or 0.0)
        left = None if wall is None else wall - work_secs
        t0 = time.monotonic()
        try:
            if left is not None and left <= 0:
                raise asyncio.TimeoutError
            return await asyncio.wait_for(self._audit_steps(draft, eco_an, case_id, state), timeout=left)
        except asyncio.TimeoutError:
            used = work_secs + time.monotonic() - t0
            detail = f"开源复核累计耗时 {used:.0f} s，超过限时 {wall:.0f} s"
            record_fuse(self.ctx.board, "agent", case_id, "wallclock", detail)
            return {"verdict": "need_more", "final_label": draft["finding"]["label"],
                    "reason": f"开源复核超时：{detail}", "request": "", "fuse": "wallclock"}
        finally:
            state["work_secs"] = work_secs + time.monotonic() - t0

    async def _audit_steps(self, draft: dict, eco_an: EcoAnalyst, case_id: str, state: dict) -> dict:
        b, cfg = self.ctx.board, self.ctx.cfg
        pkg = self._package(draft, eco_an)
        corpus = dict(eco_an.corpus)
        allowed = set(eco_an.allowed_urls)
        if draft.get("url"):
            allowed.add(draft["url"])
        if not state.get("msgs"):
            state["msgs"] = [{"role": "system", "content": ECO_AUDIT_SYS}, {"role": "user", "content": pkg}]
            state["session"] = str(uuid.uuid4())
        else:
            state["msgs"].append({"role": "user", "content": "EcoAnalyst 回应了你的质询并重新提交。新的证据包：\n" + pkg})
        max_turns = int(cfg_num(cfg, "eco_fuse_steps", 20) or 20)
        hint_n = cfg_num(cfg, "tool_repeat_hint", 3)
        stop_n = cfg_num(cfg, "tool_repeat_fuse", 5)
        seen: dict[str, int] = {}
        for step in range(1, max_turns + 1):
            force = step == max_turns
            msgs = state["msgs"] + ([{"role": "user", "content": "已连续调用多轮工具，请立即调用 submit_verdict 提交结论。"}] if force else [])
            b.status(case_id, "thinking", "开源独立复核" if step == 1 else f"复核开源原文（第 {step} 步）")
            try:
                m = await self.ctx.llm.chat(msgs, agent=case_id, role="eco_auditor", session=state["session"],
                                            tools=ECO_AUDIT_TOOLS, max_tokens=5000)
            except RuntimeError as e:
                llm_failed(b, case_id, e)
                return {"verdict": "need_more", "final_label": draft["finding"]["label"],
                        "reason": f"开源复核调用失败（{str(e)[:80]}）", "request": "", "llm_error": True}
            am = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("reasoning_content"):
                am["reasoning_content"] = m["reasoning_content"]
                b.thought(case_id, m["reasoning_content"])
            if m.get("tool_calls"):
                am["tool_calls"] = m["tool_calls"]
            state["msgs"].append(am)
            if not m.get("tool_calls"):
                state["msgs"].append({"role": "user", "content": "请调用工具继续复核，或调用 submit_verdict 提交。"})
                continue
            submitted, repeat = None, None
            for tc in m["tool_calls"]:
                name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                    if not isinstance(args, dict):
                        args = {}
                except json.JSONDecodeError:
                    args = {}
                if name == "submit_verdict":
                    state["msgs"].append({"role": "tool", "tool_call_id": tc["id"], "content": "已提交。"})
                    submitted = submitted or args
                    continue
                if submitted is not None or repeat:
                    state["msgs"].append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行。"})
                    continue
                sig = tool_sig(name, args)
                seen[sig] = seen.get(sig, 0) + 1
                n = seen[sig]
                if stop_n is not None and n >= int(stop_n):
                    repeat = f"第 {n} 次以相同参数调用 {name}"
                    state["msgs"].append({"role": "tool", "tool_call_id": tc["id"], "content": "未执行：重复调用保险已触发。"})
                    continue
                why = args.get("why") or ""
                if why and name not in ("read_readme",):
                    b.say(case_id, why)
                if name == "read_readme":
                    rp = (args.get("repo") or "").strip()
                    b.decision_trace(case_id, "复核仓库 README", why or f"复核 {rp}", {"repo": rp})
                    r = await eco_an._read_repo(rp)
                    if r.get("ok") and r.get("text"):
                        corpus[r.get("url") or rp] = r["text"]
                        out = f"仓库 {rp} README：\n{r['text']}"
                    else:
                        out = f"读取失败：{r.get('error')}"
                elif name == "web_fetch":
                    u = (args.get("url") or "").strip()
                    if u not in allowed:
                        out = "拒绝抓取：该 URL 不在允许列表中。"
                    else:
                        fr = await self.ctx.eco_fetch(u)
                        if fr.get("ok"):
                            body = fr.get("text") or ""
                            corpus[u] = body
                            corpus[fr.get("url") or u] = body
                            out = f"抓取成功（{fr.get('url') or u}）：\n{body}"
                        else:
                            out = f"抓取失败：{fr.get('error')}"
                else:
                    out = f"未知工具：{name}"
                if hint_n is not None and n >= int(hint_n):
                    out += f"\n\n（系统提示：这是第 {n} 次以相同参数调用 {name}，请换策略或直接提交。）"
                state["msgs"].append({"role": "tool", "tool_call_id": tc["id"], "content": out[:TOOL_OUT_MAX]})
            if submitted is not None:
                return self._check_verdict(submitted, corpus)
            if repeat:
                record_fuse(b, "agent", case_id, "repeat", repeat)
                return {"verdict": "need_more", "final_label": draft["finding"]["label"],
                        "reason": f"开源复核触发防重复保护：{repeat}", "request": "", "fuse": "repeat"}
        detail = f"开源复核连续 {max_turns} 步仍未提交"
        record_fuse(b, "agent", case_id, "steps", detail)
        return {"verdict": "need_more", "final_label": draft["finding"]["label"],
                "reason": detail, "request": "", "fuse": "steps"}

    async def review(self, eco_an: EcoAnalyst, draft: dict, seq_no: int) -> dict:
        b = self.ctx.board
        f = draft["finding"]
        cid = f"eco-auditor-{seq_no:02d}"
        active = self._active_set()
        b.spawn(cid, "eco_auditor_case", f"开源复核 · #{seq_no:02d}", parent="eco_redteam",
                info={"desc": "独立开源复核员：核查仓库 README 与网页内容，排除同名无关项目和夸大表述",
                      "repo": draft["repo"], "target": self.ctx.target["short"]})
        active.add(cid)
        b.status("eco_redteam", "working", f"正在复核 {len(active)} 项")
        b.msg("eco_redteam", cid, "dispatch", f"复核 {eco_an.id}：{draft['repo']}")
        b.msg(eco_an.id, cid, "submit", f"{ECO_LABELS[f['label']]}：{draft['repo']}",
              full=f"{ECO_LABELS[f['label']]}（{draft['repo']}）：原文摘录“{f.get('quote') or ''}”")
        b.status(cid, "working", "逐字核对开源依据")
        history = []
        state: dict = {}
        try:
            for rnd in range(2):
                fused = getattr(self.ctx, "fused", None)
                if fused and fused():
                    verdict = {"verdict": "need_more", "final_label": f["label"],
                               "reason": "已达时长上限，结束开源复核", "request": "", "fuse": "wallclock"}
                    history.append({"round": rnd + 1, "label": f["label"], "quote": f.get("quote"), **verdict, "deterministic": []})
                    break
                probs = self.deterministic(draft, eco_an)
                if probs:
                    verdict = {"verdict": "need_more", "final_label": f["label"], "reason": "；".join(probs),
                               "request": "请给出在 README 或已抓网页中能逐字找到的原文摘录"}
                else:
                    verdict = await self.llm_audit(draft, eco_an, cid, state)
                verdict["final_label"] = verdict.get("final_label") if verdict.get("final_label") in ECO_LABELS else f["label"]
                if ECO_STRENGTH[verdict["final_label"]] > ECO_STRENGTH[f["label"]]:
                    verdict["upgrade_blocked"] = verdict["final_label"]
                    verdict["reason"] = "（开源复核员提出上调，按规则不予上调）" + verdict.get("reason", "")
                history.append({"round": rnd + 1, "label": f["label"], "quote": f.get("quote"), **verdict, "deterministic": probs})
                v = verdict.get("verdict")
                if v == "pass" and verdict["final_label"] == f["label"]:
                    b.msg(cid, eco_an.id, "verdict", f"通过：{_short(verdict.get('reason'), 70)}", full=f"通过：{verdict.get('reason', '')}")
                    break
                if verdict.get("fuse") or verdict.get("llm_error"):
                    b.msg(cid, eco_an.id, "challenge", _short(verdict.get("reason") or "开源复核达到保护限制", 110))
                    break
                text = (f"{'未通过' if v == 'reject' else '下调为' + ECO_LABELS[verdict['final_label']] if v == 'downgrade' else '依据不足'}："
                        f"{verdict.get('reason', '')} {verdict.get('request', '')}").strip()
                if verdict.get("evidence_quote"):
                    text += f"\n开源复核依据：“{verdict['evidence_quote']}”"
                b.msg(cid, eco_an.id, "challenge", _short(text, 110), full=text)
                if rnd == 1:
                    break
                new = await eco_an.respond(text)
                if not new:
                    break
                draft = eco_an._finish()
                f = draft["finding"]
                b.msg(eco_an.id, cid, "rebuttal", f"{ECO_LABELS[f['label']]}：{draft['repo']}",
                      full=f"{ECO_LABELS[f['label']]}（{draft['repo']}）：原文摘录“{f.get('quote') or ''}”")
                if f.get("fuse") or f.get("llm_error"):
                    history.append({"round": rnd + 2, "label": f["label"], "quote": f.get("quote"), "verdict": "need_more",
                                    "final_label": "unclear", "reason": f.get("rationale") or "回应质疑时超时或调用失败", "request": "", "deterministic": []})
                    break
        finally:
            active.discard(cid)
            b.status("eco_redteam", "working" if active else "idle", f"正在复核 {len(active)} 项" if active else "")
        last = history[-1]
        agreed = last.get("verdict") == "pass" and last["final_label"] == f["label"]
        b.status(cid, "done" if agreed else "waiting", "通过" if agreed else "分歧保守处理")
        # 仍分歧时保守取较弱标签（如任一方判无关/存疑则降级排除）
        final = f["label"] if agreed else eco_weaker(f["label"], last["final_label"])
        if not agreed and final in ECO_ISSUABLE and last.get("verdict") in ("reject", "need_more"):
            final = "unclear"
        return {"draft": draft, "history": history, "agreed": agreed, "case": cid,
                "auditor_label": last["final_label"], "analyst_label": f["label"], "final_label": final}


# ---------------------------------------------------------------- 报告撰写
# 已移到 swarm/writer.py（模型只写每条证据一句话，带文风检查）；正文由 swarm/report.py 按数据生成。
