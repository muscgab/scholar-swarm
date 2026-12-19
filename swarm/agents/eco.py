"""生态调查与生态红队智能体（EcoAnalyst + EcoAuditor）：开源仓库与产业应用核查。"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid

from .common import (
    FUSE_NOTE, TOOL_OUT_MAX,
    _norm, _short, _tool, cfg_num, llm_failed, quote_in_text, record_fuse, tool_sig,
)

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
