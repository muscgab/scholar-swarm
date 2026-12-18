"""Commander 的对话与前期决策：理解指令 → 定位学者（拿不准才问人）→ 选代表作。"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid

from .agents import llm_failed
from .prestige import norm_name
from .sources import oa_author_candidates, oa_institutions, oa_top_works, oa_works, s2_match


class Human:
    """Commander 与用户之间的唯一通道。没有前端连接时按默认值继续，并记录在案。"""

    def __init__(self, board, interactive: bool, timeout: float = 600):
        self.board, self.interactive, self.timeout = board, interactive, timeout
        self.pending: dict[str, asyncio.Future] = {}
        self.log: list[dict] = []

    async def ask(self, text: str, options: list[dict], default: str, why: str) -> dict:
        qid = uuid.uuid4().hex[:8]
        self.board.status("commander", "waiting", "等待用户确认")
        self.board.emit("question", "commander", {"qid": qid, "text": text, "options": options, "default": default, "why": why,
                                                  "timeout": self.timeout})
        ans, how = default, "无前端连接，按默认值继续"
        if self.interactive:
            fut = asyncio.get_running_loop().create_future()
            self.pending[qid] = fut
            try:
                ans = await asyncio.wait_for(fut, self.timeout)
                how = "用户回答"
            except asyncio.TimeoutError:
                how = f"{int(self.timeout)} 秒未回答，按默认值继续"
            finally:
                self.pending.pop(qid, None)
        rec = {"qid": qid, "question": text, "why": why, "answer": ans, "how": how, "ts": time.strftime("%H:%M:%S")}
        self.log.append(rec)
        self.board.notes.setdefault("human", []).append(rec)
        self.board.emit("answer", "user", {"qid": qid, "answer": ans, "how": how})
        self.board.status("commander", "working", "继续")
        return rec

    def answer(self, qid: str, text: str) -> bool:
        fut = self.pending.get(qid)
        if fut and not fut.done():
            fut.set_result(text)
            return True
        return False


PARSE_SYS = """你是 Commander，理解用户的调研指令。只抽取用户原文里出现的信息，不要补充你自己知道的任何背景（实验室、方向、主页等）。
中文姓名必须转写为拼音英文名（名在前姓在后，如 陈露→Lu Chen），中文机构名必须译成英文正式名称——这是转写，不算补充。只输出 JSON：
{"name_zh": 中文姓名或空串, "name_en": 英文/拼音姓名（如 Lu Chen）, "affiliation_en": 机构英文名或空串, "affiliation_zh": 机构中文名或空串,
 "hints": "其他消歧线索（方向、主页、ORCID 等）原文", "orcid": ORCID 或空串, "max_papers": 用户要求的代表作篇数（未提则 0）,
 "focus": "用户关注的方向或问题，未提则空串"}"""

DISAMBIG_SYS = """你是 Commander，正在把用户要查的人对应到学术数据库里的作者档案。
数据库常见两类错误：同名不同人；同一人被拆成多个档案。候选已按研究子领域分组（同一子领域里也可能有不同的人，要看主题、机构和代表作）。
同一机构、同一领域、合作者或代表作吻合的多个小档案通常是同一人被拆分，可以一起选（chosen 放多个 id）。
只依据用户给出的条件和候选数据判断，不要用你记忆中的人物知识补条件；person_label 也只能写候选数据里出现的信息（机构、领域）。
一个档案里若混有明显不同领域的论文（如 NLP 与心脏电生理），说明数据库把不同人合并了：person_label 只写用户要找的那个方向，不要把两个方向拼在一起。
只要用户给的条件能把范围收敛到一个人（一个领域组），就判 confident；如果同一机构下有多个不同领域的同名者、而用户没给方向，判 uncertain，
options 按“领域组”给出（每个选项的 id 用该组里最主要的档案 id，label 写成“领域｜代表作一篇｜档案数与论文数”）。
只输出 JSON：{"decision": "confident|uncertain", "chosen": ["A…"], "person_label": "一句话描述此人（机构、方向）",
 "reason": "不超过 80 字中文", "question": "uncertain 时要问用户的一句话", "options": [{"id": "A…", "label": "候选描述"}]}"""

SELECT_SYS = """你是 Commander，为目标学者挑选代表作。依据候选表（被引、年份、作者序位、类型、渠道），按公开规则选择：
优先该学者为第一或末位作者的方法类论文；综述、观点、大型合作基准降权；覆盖不同方向；数据库档案可能把同名的另一个人合并进来：与“确认方向”明显无关的论文一律视为混入，放进 excluded，绝不能选。
只输出 JSON：{"papers": [{"wid": "W…", "short": "论文简称（如模型名缩写，没有就取标题前几个词）", "reason": "不超过 40 字中文"}],
 "excluded": [{"wid": "W…", "reason": "…"}], "rule": "不超过 80 字中文，概括本次筛选规则"}"""


async def parse_instruction(llm, text: str, board=None) -> dict:
    try:
        return await llm.json_call(PARSE_SYS, text, agent="commander", role="commander", thinking=False, max_tokens=600)
    except RuntimeError as e:
        if board is not None:
            llm_failed(board, "commander", e, scope="run")
        en = re.findall(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2}\b", text)
        orcid = re.search(r"\b\d{4}-\d{4}-\d{4}-\d{3}[\dX]\b", text)
        return {"name_zh": "", "name_en": en[0] if en else "", "affiliation_en": "", "affiliation_zh": "",
                "hints": text[:200], "orcid": orcid.group(0) if orcid else "", "max_papers": 0, "focus": "",
                "fallback": True, "error": str(e)[:160]}


def _cand_row(a: dict, top: list[dict]) -> dict:
    insts = [i.get("display_name") for i in (a.get("last_known_institutions") or [])][:2]
    hist = [f"{x['institution']['display_name']}({min(x.get('years') or [0])}-{max(x.get('years') or [0])})"
            for x in (a.get("affiliations") or [])[:4]]
    return {"id": a["id"].split("/")[-1], "name": a["display_name"], "orcid": (a.get("orcid") or "")[-19:],
            "works": a.get("works_count"), "cites": a.get("cited_by_count"), "h": (a.get("summary_stats") or {}).get("h_index"),
            "last_inst": insts, "inst_history": hist, "topics": [t["display_name"] for t in (a.get("topics") or [])[:3]],
            "field": (((a.get("topics") or [{}])[0].get("subfield") or {}).get("display_name")
                      or ((a.get("topics") or [{}])[0].get("field") or {}).get("display_name")),
            "top_papers": [f"{w['title'][:80]}（{w['publication_year']}，被引{w['cited_by_count']}）" for w in top]}


def _name_key(n: str) -> frozenset:
    import unicodedata
    n = unicodedata.normalize("NFKD", n or "")
    n = "".join(c for c in n if not unicodedata.combining(c)).lower()
    return frozenset(t for t in re.split(r"[^a-z]+", n) if t)


async def _candidates(ctx, req: dict, inst) -> list[dict]:
    net = ctx.net
    want = _name_key(req["name_en"])
    raw = await oa_author_candidates(net, req["name_en"], inst["id"].split("/")[-1] if inst else None, n=50)
    if not raw and inst:
        raw = await oa_author_candidates(net, req["name_en"], None, n=50)
    keep = [a for a in raw if _name_key(a["display_name"]) == want
            or any(_name_key(x) == want for x in a.get("display_name_alternatives") or [])]
    keep.sort(key=lambda a: -(a.get("works_count") or 0))
    rows = []
    for a in keep[:40]:  # 同一人常被拆成多个小档案：严格同名的全部保留，不只取论文最多的几个
        top = await oa_top_works(net, a["id"].split("/")[-1], 3 if (a.get("works_count") or 0) >= 3 else 1)
        r = _cand_row(a, top)
        r["current_at_inst"] = bool(inst) and any((i.get("id") or "").endswith(inst["id"].split("/")[-1])
                                                  for i in a.get("last_known_institutions") or [])
        rows.append(r)
    return rows


def _field_groups(rows: list[dict]) -> dict:
    g = {}
    for r in rows:
        g.setdefault(r["field"] or "未知领域", []).append(r["id"])
    return g


def _dominance(rows: list[dict]) -> dict:
    """按子领域汇总同名档案的论文数，判断同名者是否分属多个研究方向（代码规则，写入决策记录）。
    “某机构的 X”指现在在该机构的人：有现任档案时只比较现任档案（OpenAlex 的 last_known_institutions）。"""
    cur = [r for r in rows if r.get("current_at_inst")]
    rows = cur or rows
    tot = {}
    for r in rows:
        tot[r["field"] or "未知领域"] = tot.get(r["field"] or "未知领域", 0) + (r["works"] or 0)
    ranked = sorted(tot.items(), key=lambda x: -x[1])
    top = ranked[0] if ranked else (None, 0)
    second = ranked[1] if len(ranked) > 1 else (None, 0)
    return {"ranked": ranked, "multiple": len(ranked) > 1, "top": top, "second": second, "basis": "现任档案" if cur else "全部档案"}


def _group_options(rows: list[dict], limit: int = 8) -> list[dict]:
    """提问选项：每个研究方向一组，标签写具体代表作（比主题名更容易认人）。"""
    cur = [r for r in rows if r.get("current_at_inst")]
    rows = cur + [r for r in rows if not r.get("current_at_inst")] if cur else rows
    by = {}
    for r in rows:
        by.setdefault(r["field"] or "未知领域", []).append(r)
    opts = []
    for fld, rs in sorted(by.items(), key=lambda x: (-any(r.get("current_at_inst") for r in x[1]), -sum(r["works"] or 0 for r in x[1])))[:limit]:
        rs.sort(key=lambda r: -(r["works"] or 0))
        papers = [p for r in rs for p in r["top_papers"]][:3]
        now = "现任" if any(r.get("current_at_inst") for r in rs) else "曾任/合作"
        opts.append({"id": rs[0]["id"], "label": f"{fld}｜{now}｜{len(rs)} 个档案、{sum(r['works'] or 0 for r in rs)} 篇",
                     "papers": papers})
    return opts


async def _decide(ctx, req, rows, extra="", fallback_ids=None):
    user = (f"用户指令：{ctx.instruction}\n解析：{json.dumps(req, ensure_ascii=False)}\n{extra}"
            f"候选按领域分组：{json.dumps(_field_groups(rows), ensure_ascii=False)}\n候选档案：{json.dumps(rows, ensure_ascii=False)}")
    try:
        return await ctx.llm.json_call(DISAMBIG_SYS, user, agent="disambiguator", role="disambiguator", thinking=True, max_tokens=5000)
    except RuntimeError as e:
        llm_failed(ctx.board, "disambiguator", e, scope="agent")
        return {"decision": "uncertain", "chosen": list(fallback_ids or []),
                "reason": f"核对同名学者时模型调用失败（{str(e)[:80]}），交用户确认或改用备选规则",
                "question": "自动核对同名学者暂时失败，请确认你要查的是以下哪一位？", "options": [], "fallback": True}


async def disambiguate(ctx, req: dict) -> dict:
    b, net = ctx.board, ctx.net
    b.spawn("disambiguator", "disambiguator", "身份核对", parent="commander",
            info={"desc": "比对机构、研究方向与代表作，区分同名学者并合并拆分档案"})
    b.msg("commander", "disambiguator", "dispatch", f"定位 {req.get('name_zh') or ''} {req.get('name_en')}")
    b.status("disambiguator", "working", "查机构与候选档案")
    inst = None
    if req.get("affiliation_en"):
        insts = await oa_institutions(net, req["affiliation_en"])
        inst = insts[0] if insts else None
    rows = await _candidates(ctx, req, inst) if req.get("name_en") else []
    if not rows:
        b.say("disambiguator", f"OpenAlex 里找不到与“{req.get('name_en') or req.get('name_zh')}”同名的档案。")
        b.say("commander", "找不到这个人，停止。请换一种写法（英文名、ORCID 或主页）再下指令。")
        b.status("disambiguator", "failed", "无同名档案")
        return {"ids": [], "rows": [], "label": req.get("name_zh") or req.get("name_en"), "direction": None}
    groups = _field_groups(rows)
    b.say("disambiguator", f"OpenAlex 同名档案 {len(rows)} 个" + (f"（限定 {inst['display_name']}）" if inst else "")
          + "，分属 " + "、".join(f"{k}（{len(v)}）" for k, v in list(groups.items())[:5]) + "。")
    b.status("disambiguator", "thinking", "比对候选")
    j = await _decide(ctx, req, rows)
    ids = {r["id"] for r in rows}
    chosen = [c for c in (j.get("chosen") or []) if c in ids]
    dom = _dominance(rows)
    has_clue = bool(req.get("hints") or req.get("focus") or req.get("orcid"))
    gate = dom["multiple"] and not has_clue  # 用户要求：同名者不止一个方向就直接问，不做主导性判断
    if gate:
        dirs = "、".join(f"{k} {v} 篇" for k, v in dom["ranked"][:6])
        j["reason"] = (f"同名{dom['basis']}分属 {len(dom['ranked'])} 个研究方向（{dirs}），用户未给方向，按用户要求直接确认。"
                       f"模型原判断：{j.get('decision')}，{j.get('reason', '')}")
    if gate or j.get("decision") != "confident" or not chosen:
        opts = _group_options(rows)
        if not gate:
            opts = [o for o in (j.get("options") or []) if o.get("id") in ids][:5] or opts
        if gate:
            j["question"] = f"{(inst or {}).get('display_name', '所给机构')} 下有多位同名的“{req.get('name_zh') or req.get('name_en')}”，分属不同领域。你要查的是哪一位？"
        b.say("disambiguator", f"拿不准：{j.get('reason', '')}")
        b.msg("disambiguator", "commander", "escalate", "身份不确定，需要用户确认")
        b.msg("commander", "user", "ask", j.get("question") or "你要查的是哪一位？")
        rec = await ctx.human.ask(j.get("question") or "我找到了几位同名学者，你要查的是哪一位？", opts,
                                  default=opts[0]["id"], why=j.get("reason", ""))
        ans = rec["answer"]
        direction = next((o["label"] + "；代表作：" + "；".join(o.get("papers") or []) for o in opts if o["id"] == ans), ans)
        if ans in ids:
            fld = next(r["field"] for r in rows if r["id"] == ans)
            j2 = await _decide(ctx, req, rows, f"用户已确认：要查的是领域为“{fld}”、含档案 {ans} 的那位。请在同领域档案中找出属于同一人的全部档案，判 confident。\n",
                               fallback_ids=[ans])
            chosen = [c for c in (j2.get("chosen") or []) if c in ids] or [ans]
            j = j2 if chosen else j
        else:  # 用户用自然语言补充了线索：再判一次，不再追问
            j2 = await _decide(ctx, req, rows, f"用户补充线索：{ans}\n", fallback_ids=[opts[0]["id"]])
            chosen = [c for c in (j2.get("chosen") or []) if c in ids] or [opts[0]["id"]]
            j = j2
        b.decision_trace("commander", "身份确认", f"存在多位同名学者，向用户确认（{rec['how']}）后采用 {', '.join(chosen)}：{j.get('reason', '')}",
                         {"chosen": chosen})
    else:
        direction = None
        b.decision_trace("commander", "身份确认", f"条件足以定位（同名{dom['basis']}只在一个研究方向，或用户已给方向/ORCID）：{j.get('reason', '')}",
                         {"chosen": chosen})
    picked = [r for r in rows if r["id"] in chosen]
    label = j.get("person_label") or (picked[0]["name"] if picked else req["name_en"])
    direction = direction or req.get("hints") or req.get("focus") or label
    b.say("commander", f"锁定：{label}（{len(chosen)} 个档案，合计 {sum(r['works'] or 0 for r in picked)} 篇）。")
    b.notes["person"] = {"request": req, "candidates": rows, "chosen": chosen, "label": label,
                         "reason": j.get("reason"), "decision": "confident" if not ctx.human.log else "asked",
                         "institution": inst and inst["display_name"]}
    b.write("disambiguator", "person", f"学者：{label}")
    b.status("disambiguator", "done", "已定位")
    return {"ids": chosen, "rows": picked, "label": label, "direction": direction}


def _arxiv_of(w: dict) -> str | None:
    for loc in w.get("locations") or []:
        u = (loc.get("landing_page_url") or "") + " " + (loc.get("pdf_url") or "")
        m = re.search(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5})", u)
        if m:
            return m.group(1)
    return None


async def select_papers(ctx, person: dict, req: dict, k_max: int) -> list[dict]:
    b, net, llm = ctx.board, ctx.net, ctx.llm
    if not person["ids"]:
        return []
    b.status("commander", "working", "拉取发表列表")
    works, seen = [], set()
    for aid in person["ids"]:
        for w in await oa_works(net, aid, cap=400):
            key = re.sub(r"\W+", " ", (w.get("title") or "").lower()).strip()
            if key and key not in seen:
                seen.add(key)
                works.append(w | {"_aid": aid})
    works.sort(key=lambda w: -(w.get("cited_by_count") or 0))
    pool = []
    for w in works[:int(ctx.cfg.get("select_pool", 80))]:  # 候选范围放宽：不只看被引前 20
        auths = w.get("authorships") or []
        pos = next((i for i, a in enumerate(auths) if ((a.get("author") or {}).get("id") or "").endswith(w["_aid"])), -1)
        role = "唯一作者" if len(auths) == 1 else ("第一作者" if pos == 0 else ("末位作者" if pos == len(auths) - 1 else f"第{pos + 1}/{len(auths)}作者"))
        pool.append({"wid": w["id"].split("/")[-1], "title": w.get("title"), "year": w.get("publication_year"),
                     "cites": w.get("cited_by_count"), "type": w.get("type"), "role": role, "n_authors": len(auths),
                     "venue": ((w.get("primary_location") or {}).get("source") or {}).get("display_name"),
                     "doi": (w.get("doi") or "").replace("https://doi.org/", ""), "arxiv": _arxiv_of(w)})
    b.write("commander", "works", f"发表 {len(works)} 篇（按标题去重），按被引取前 {len(pool)} 篇为候选")
    # 用户没说篇数时按配置默认（3 篇）；用户明确要求时最多 5 篇（2026-12-15 用户决定的代表作上限）
    k = max(1, min(max(k_max, 5), req.get("max_papers") or k_max))
    b.status("commander", "thinking", f"挑选不超过 {k} 篇代表作")
    user = (f"学者：{person.get('label')}\n确认方向（来自用户指令或用户回答）：{person.get('direction') or '未指定'}\n"
            f"用户关注：{req.get('focus') or '未指定'}\n最多选 {k} 篇。\n候选：{json.dumps(pool, ensure_ascii=False)}")
    try:
        j = await llm.json_call(SELECT_SYS, user, agent="commander", role="commander", thinking=True, max_tokens=16000)
    except RuntimeError as e:  # 模型两次都没给出合法 JSON 或超时：退回透明的规则选法，并记录保险与决策
        llm_failed(b, "commander", e, scope="run")
        ranked = sorted(pool, key=lambda c: (c["role"] not in ("第一作者", "末位作者", "唯一作者"), -(c["cites"] or 0)))
        j = {"papers": [{"wid": c["wid"], "short": " ".join(c["title"].split()[:4]), "reason": f"备选规则：{c['role']}，被引 {c['cites']}"} for c in ranked[:k]],
             "excluded": [], "rule": "模型选择失败，自动按“第一/末位作者优先、再按被引”的备选规则筛选（未做方向过滤）", "fallback": True}
        b.say("commander", "挑选代表作时模型调用失败，已自动按备选规则筛选，结果写入报告。")
    chosen = []
    for p in (j.get("papers") or [])[:k]:
        c = next((x for x in pool if x["wid"] == p.get("wid")), None)
        if not c:
            continue
        sid = f"arXiv:{c['arxiv']}" if c["arxiv"] else (f"DOI:{c['doi']}" if c["doi"] else None)
        if not sid:
            m = await s2_match(net, c["title"])
            sid = m and m.get("paperId")
        if not sid:
            continue
        short = (p.get("short") or c["title"].split(":")[0])[:40].strip()
        title_clean = " ".join((c["title"] or "").split())
        pats: list[str] = []
        if title_clean:
            pats.append(re.escape(title_clean))
        if short and short.lower() != title_clean.lower():
            # 仅在简称具区分度时纳入匹配词（避免过短常用词）
            if len(short) >= 4 or "-" in short or any(ch.isdigit() for ch in short) or (short.isalpha() and short.isupper() and len(short) >= 3):
                pats.append(re.escape(short))
        if ":" in title_clean:
            sub = " ".join(title_clean.split(":", 1)[1].split()[:7])
            if len(sub.split()) >= 5:
                pats.append(re.escape(sub))
        else:
            head = " ".join(title_clean.split()[:6])
            if len(head.split()) >= 5 and head != title_clean:
                pats.append(re.escape(head))
        pats = list(dict.fromkeys(pats)) or [re.escape(short or title_clean)]
        chosen.append({"id": sid, "short": short, "title": c["title"], "match_patterns": pats, "selection_note": p.get("reason", ""),
                       "cand": c})
    b.notes["selection_rule"] = {"rule": j.get("rule"), "pool": pool, "chosen": [{k2: v for k2, v in c.items() if k2 != "cand"} for c in chosen],
                                 "excluded": j.get("excluded")}
    b.decision_trace("commander", "选代表作", j.get("rule") or "", {"chosen": [c["short"] for c in chosen]})
    b.say("commander", "代表作：" + "；".join(f"{c['short']}（{c['selection_note']}）" for c in chosen))
    return chosen
