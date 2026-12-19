"""引用分析智能体（Analyst）：精读施引论文并提交可回查原文的引用结论。"""
from __future__ import annotations

import asyncio
import json
import time
import uuid

from ..locate import Doc, relocate_by_sentences
from ..prestige import norm_name
from .common import (
    DOC_TOOLS, FUSE_NOTE, ISSUABLE, LABELS, RULES, TOOL_OUT_MAX,
    _short, _tool, analyst_node, cfg_num, clean_contexts, doc_tool, llm_failed, quote_in_text, record_fuse, tool_sig,
)

# ---------------------------------------------------------------- 引用分析（每篇施引论文一个）

ANALYST_SYS = f"""你是引用分析员，负责一篇施引论文：判断它如何引用目标论文，并给出可回查原文的证据。
{RULES}
工作方式：
- 先看给出的引用位置。语境太短、只在相关工作出现、或无法判断是否真正使用时，主动调用工具补读：expand_context 读前后段落，read_section 读实验/方法章节，search_text 在全文找方法名（例如是否出现在结果表格中）。
- 发现作者里可能有知名学者时，可调用 check_person 请核验官核验；共同作者身份不等于其本人评价。
- 每次调用工具都要在 why 参数里用一句中文说明理由。
- 最后必须调用 submit_finding 提交结论；quote 是逐字摘自原文的英文句子片段。"""




ANALYST_TOOLS = [
    *DOC_TOOLS,
    _tool("check_person", "请身份核验官核验施引论文的某位作者是否有头衔", {"name": {"type": "string"}}, ["name"]),
    _tool("submit_finding", "提交最终结论", {
        "label": {"type": "string", "enum": list(LABELS)},
        "quote": {"type": "string", "description": "逐字摘自原文的英文句子片段，30-300 字符"},
        "occurrence": {"type": "string", "description": "依据的引用位置编号，如 o1"},
        "rationale": {"type": "string", "description": "不超过 80 字的中文理由"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]}}, ["label", "quote", "occurrence", "rationale"]),
]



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
