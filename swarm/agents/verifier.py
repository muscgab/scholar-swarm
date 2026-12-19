"""身份核验智能体（Verifier）：官方名单比对、多轮网页核验与缓存升级。"""
from __future__ import annotations

import asyncio
import contextvars
import json
import re
import time
import unicodedata
import uuid

from ..locate import Doc
from ..prestige import PrestigeIndex, expand_abbrev_from_block, norm_name
from .common import FUSE_NOTE, TOOL_OUT_MAX, _short, cfg_num, llm_failed, record_fuse, tool_sig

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
