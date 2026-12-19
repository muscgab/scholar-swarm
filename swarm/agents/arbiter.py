"""分歧终裁智能体（Arbiter）：Analyst 与 Auditor 质询后仍有分歧时独立读原文做终裁。"""
from __future__ import annotations

import asyncio
import json
import time
import uuid

from ..locate import Doc
from .common import (
    DOC_TOOLS, FUSE_NOTE, ISSUABLE, LABELS, RULES, TOOL_OUT_MAX,
    _short, _tool, cfg_num, doc_tool, llm_failed, quote_in_text, record_fuse, tool_sig,
)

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
