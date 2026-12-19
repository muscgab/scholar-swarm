"""红队复核智能体（Auditor）：盲审原文并独立验证 Analyst 结论。"""
from __future__ import annotations

import asyncio
import json
import time
import uuid

from ..locate import Doc
from .analyst import Analyst
from .common import (
    DOC_TOOLS, FUSE_KIND_ZH, FUSE_NOTE, ISSUABLE, LABELS, POSITIVE, RULES, STRENGTH, TOOL_OUT_MAX,
    _short, _tool, cfg_num, doc_tool, llm_failed, quote_in_text, record_fuse, tool_sig, weaker,
)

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
