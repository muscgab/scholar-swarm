"""Commander 的代码部分：会话、编排、派发规则、预算与收尾。

两种入口：
- 指令模式（标准模式）：用户一句话“帮我查 X”，Commander 自己定位学者、选代表作、推进；只有拿不准时才问用户。
- 配置模式：python -m swarm.run configs/lgesql_demo.json（代表作由配置指定，用于复现）。
"""
from __future__ import annotations

import asyncio
import csv
import json
import logging
import math
import random
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from . import agents as A
from .board import Board
from .checkpoint import RunCheckpoint
from .commander import Human, disambiguate, parse_instruction, select_papers
from .llm import LLM, Ledger
from .locate import locate, parse_arxiv_html, parse_pdf, relocate_by_sentences, split_sentences
from .fulltext import load_doc, save_doc
from .gateway import Gateway
from .net import is_arxiv_host
from .prestige import PrestigeIndex, build_lists, expand_abbrev_from_block, norm_name
from .report import render as render_report
from .writer import write_report_text
from .sources import (arxiv_html, dedupe_citations, fetch_pdf, fetch_webpage, github_readme, github_repos, hf_models,
                      hf_derived_count, hf_spaces_count,
                      norm_arxiv_id, norm_doi_id, norm_title, s2_authors, s2_citations, s2_paper, tinyfish_key,
                      web_search, gcs_arxiv_name, merge_sources, oa_abstract, oa_author_stats, oa_citing,
                      oa_find_work, oa_short, oa_to_citation, _author_surnames)

HTML_PRIO_DEEP = 1000  # 已入选深读的论文：在下载队列里排最前


def export_html_url(ax: str) -> str:
    return f"https://export.arxiv.org/html/{ax}"

ROOT = Path(__file__).resolve().parent.parent
DEFAULTS = json.loads((ROOT / "configs" / "defaults.json").read_text(encoding="utf-8"))
POS_GUESS = {"adoption", "extension", "positive_eval"}  # 初筛为核心正向（采用/扩展/正面评价）一律全量精读不占名额；对比基准与数据复用回归总控名额竞争（知名学者命中仍保底）


def _index_update(entry: dict):
    f = ROOT / "runs" / "index.json"
    f.parent.mkdir(exist_ok=True)
    idx = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    idx = [x for x in idx if x["run_id"] != entry["run_id"]]
    idx.insert(0, entry)
    f.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")


EXTRA_FOCUS = {"priority": "按初筛评分从高到低", "vip_first": "作者疑似知名学者且初筛属有效引用的优先", "positive_first": "初筛判为采用/扩展/正面评价的优先"}


def remaining_profile(rest: list[dict]) -> dict:
    """给 Commander 的剩余论文画像：分数档、初筛类型分布、作者疑似知名学者的篇数。"""
    pr = [it["_tri"]["priority"] for it in rest]
    kinds: dict[str, int] = {}
    for it in rest:
        lab = A.LABELS.get(it["_tri"]["guess"], it["_tri"]["guess"])
        kinds[lab] = kinds.get(lab, 0) + 1
    return {"剩余可读未深读": len(rest),
            "其中优先级>=60": sum(1 for x in pr if x >= 60), "其中优先级40-59": sum(1 for x in pr if 40 <= x < 60),
            "其中优先级20-39": sum(1 for x in pr if 20 <= x < 40), "其中优先级<20": sum(1 for x in pr if x < 20),
            "剩余按初筛类型": dict(sorted(kinds.items(), key=lambda kv: -kv[1])),
            "剩余中初筛正向（采用/扩展/正面）的篇数": sum(1 for it in rest if it["_tri"]["guess"] in A.POSITIVE),
            "剩余中作者撞头衔名单的篇数": sum(1 for it in rest if it.get("_list_hits")),
            "剩余中作者高被引（未撞名单）的篇数": sum(1 for it in rest if it.get("_flags") and not it.get("_list_hits")),
            "剩余中撞名单且评分>=40 的篇数": sum(1 for it in rest if it.get("_list_hits") and it["_tri"]["priority"] >= 40),
            "剩余中作者疑似知名学者、且初筛属五类有效引用的篇数": sum(1 for it in rest if _vip_valid(it)),
            "剩余中作者疑似知名学者、但初筛为背景/负面/信息不足的篇数": sum(1 for it in rest if (it.get("_list_hits") or it.get("_flags")) and not _vip_valid(it))}


def _vip_valid(it: dict) -> bool:
    return bool(it.get("_list_hits") or it.get("_flags")) and it["_tri"]["guess"] in A.ISSUABLE


def spot_check_outcome(picks: list[dict], issued: list[dict]) -> dict:
    """首轮随机抽查的实际收效：低分论文深读后有多少能收录，供 Commander 判断低分段值不值得追加。"""
    pr = [it["_tri"]["priority"] for it in picks]
    return {"随机抽查深读": len(picks), "抽查论文的初筛评分范围": f"{min(pr)}–{max(pr)}" if pr else "无",
            "其中收录": len(issued), "其中核心正向（采用/扩展/正面）": sum(1 for e in issued if e.get("label") in A.POSITIVE),
            "其中含头衔学者的收录": sum(1 for e in issued if e.get("prestige"))}


def select_extra(rest: list[dict], n: int, focus: str = "priority") -> list[dict]:
    """按 Commander 指定的方式从剩余论文里取 n 篇。"""
    pr = lambda it: -it["_tri"]["priority"]
    if focus == "vip_first":
        # 先取“作者疑似知名学者且初筛属有效引用”的，再取其余疑似知名学者的，最后按评分
        key = lambda it: (not _vip_valid(it), not it.get("_list_hits"), not it.get("_flags"), pr(it))
    elif focus == "positive_first":
        key = lambda it: (it["_tri"]["guess"] not in A.POSITIVE, pr(it))
    else:
        key = pr
    return sorted(rest, key=key)[:max(0, int(n))]


def round_outcome(name: str, deep: int, issued: list[dict], seen_vip: set) -> dict:
    """一轮精读的实际收效；seen_vip 为此前已出现过的头衔学者（规范化姓名），函数会把本轮新出现的加进去。"""
    vip = {norm_name(p.get("name") or "") for e in issued for p in (e.get("prestige") or [])} - {""}
    new = vip - seen_vip
    seen_vip |= vip
    return {"轮次": name, "深读": deep, "收录": len(issued),
            "其中核心正向（采用/扩展/正面）": sum(1 for e in issued if e.get("label") in A.POSITIVE),
            "其中对比基准": sum(1 for e in issued if e.get("label") == "baseline"),
            "其中复用数据": sum(1 for e in issued if e.get("label") == "data_reuse"),
            "含头衔学者的收录": sum(1 for e in issued if e.get("prestige")), "新出现的头衔学者": len(new)}


def parse_extra(v) -> tuple[int, str]:
    """Commander 的 extra 既可能是整数，也可能是 {"n": 篇数, "focus": 方式}。"""
    if isinstance(v, dict):
        n, focus = v.get("n"), v.get("focus") or "priority"
    else:
        n, focus = v, "priority"
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 0
    return max(0, n), (focus if focus in EXTRA_FOCUS else "priority")


def _item_key(it: dict) -> str:
    cp = it.get("citingPaper") or {}
    return cp.get("paperId") or (f"title:{norm_title(cp.get('title'))}" if cp.get("title") else f"obj:{id(it)}")


def _find_duplicate_evidence(issued: list[dict], target_short: str, draft: dict) -> dict | None:
    """跨版本/同句去重：若已收录列表中存在同篇不同版本或同句重复，返回命中的既有证据条目。"""
    cur_ax = norm_arxiv_id(draft.get("arxiv"), draft.get("doi"))
    cur_doi = norm_doi_id(draft.get("doi"))
    cur_q = norm_title((draft.get("finding") or {}).get("quote") or "")
    cur_au = _author_surnames({"authors": draft.get("authors") or []})
    for prev in issued:
        if prev.get("target") != target_short:
            continue
        prev_ax = norm_arxiv_id(prev.get("arxiv"), prev.get("doi"))
        prev_doi = norm_doi_id(prev.get("doi"))
        prev_q = norm_title(prev.get("quote") or "")
        prev_au = _author_surnames({"authors": prev.get("authors") or []})
        same_id = bool((cur_ax and cur_ax == prev_ax) or (cur_doi and cur_doi == prev_doi))
        same_quote = len(cur_q) >= 40 and cur_q == prev_q and (bool(cur_au & prev_au) or not cur_au or not prev_au)
        if same_id or same_quote:
            prev.setdefault("merged_versions", []).append({
                "title": draft.get("title"), "year": draft.get("year"), "venue": draft.get("venue"),
                "arxiv": draft.get("arxiv"), "doi": draft.get("doi"),
            })
            return prev
    return None


async def _run_tasks_with_deadline(coros, deadline: float | None, grace_s: float, on_timeout):
    """并发执行 coros；绝不吞 asyncio.CancelledError。到达 deadline 时触发 on_timeout，
    给在途任务 grace_s 秒宽限期收尾，仍未结束的取消并照常返回已有结果。"""
    tasks = [asyncio.create_task(c) for c in coros]
    if not tasks:
        return []
    try:
        if deadline is None:
            done, pending = await asyncio.wait(tasks)
        else:
            rem = max(0.0, deadline - time.monotonic())
            done, pending = await asyncio.wait(tasks, timeout=rem)
        if pending:
            on_timeout()
            if grace_s > 0:
                done2, pending = await asyncio.wait(pending, timeout=grace_s)
                done |= done2
            if pending:
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
    except asyncio.CancelledError:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    log = logging.getLogger(__name__)
    out = []
    for t in tasks:
        if t.done() and not t.cancelled():
            exc = t.exception()
            if exc is not None:
                log.error("background task failed: %r", exc, exc_info=(type(exc), exc, exc.__traceback__))
            out.append(exc if exc is not None else t.result())
        else:
            out.append(None)
    return out


class Session:
    def __init__(self, cfg: dict, run_id: str, interactive: bool, resume_from: str | Path | None = None):
        self.cfg, self.run_id = cfg, run_id
        self.run_dir = ROOT / "runs" / run_id
        self.board = Board(self.run_dir)
        self.ckpt = RunCheckpoint(self.run_dir, resume_from=resume_from or cfg.get("resume_from"))
        (self.run_dir / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        self.ledger = Ledger(cfg.get("budget_usd"))  # None：不设花费上限，只记账
        b = self.board
        b.notes.setdefault("fuses", [])
        b.notes.setdefault("web_search", [])
        self.gw = Gateway(b, cfg)  # 数据网关：独立于 Commander，连本机与远程机器，按 configs/network.json 的路由下载
        self.net = self.gw.net
        self.llm = LLM(self.ledger, b, concurrency=cfg["concurrency"], timeout_s=A.cfg_num(cfg, "llm_timeout_s", 300),
                       priority_concurrency=int(A.cfg_num(cfg, "verifier_concurrency", 4) or 0))
        b.notes["llm_model"] = self.llm.model
        self.human = Human(b, interactive, timeout=cfg.get("ask_timeout", 600))
        self.search_key = tinyfish_key()
        self.html = self.gw.arxiv  # arXiv 通道（本机或远程，全局单连接）
        self.instruction = None
        self.issued: list[dict] = []
        self.filtered: list[dict] = []
        self.uncertain: list[dict] = []
        self.papers: list[dict] = []
        self.teacher_s2_ids: set[str] = set()
        self.evlock = asyncio.Lock()
        self.analyst_no = 0
        self.eco_auditor_no = 0
        self.verifier = None
        self.red_active: set[str] = set()      # 会话级论文红队在审集合
        self.eco_red_active: set[str] = set()  # 会话级生态红队在审集合
        self.eco_lock = asyncio.Lock()
        self.eco_fetch = None
        self.eco_readme = None
        self.eco_search = None
        self.more: dict = {}       # 代表作 → 追加深读函数（Commander 决定不停止时调用）
        self.remaining: dict = {}  # 代表作 → 剩余可读未深读的统计
        self.run_wallclock_s = A.cfg_num(cfg, "run_wallclock_s", 14400)
        self.run_deadline = (time.monotonic() + self.run_wallclock_s) if self.run_wallclock_s is not None else None
        self.run_fused = False
        self.paper_fused: dict[str, bool] = {}
        self.fuse_grace_s = A.cfg_num(cfg, "fuse_grace_s", 60) or 0.0

    def is_run_fused(self) -> bool:
        return self.run_fused or (self.run_deadline is not None and time.monotonic() >= self.run_deadline)

    def mark_run_fused(self, detail: str | None = None):
        if self.run_fused:
            return
        self.run_fused = True
        msg = detail or f"整次调研已达时长上限 {self.run_wallclock_s:.0f} s，停止分配新任务并在收尾后输出已有结果"
        A.record_fuse(self.board, "run", "commander", "wallclock", msg)
        self.board.say("commander", f"触发超时保护：{msg}。")

    async def close(self):
        self.ckpt.flush()
        if self.verifier:
            self.verifier.cancel_all()
        await self.gw.close()
        await self.llm.close()


async def run_paper(S: Session, k: int, tpaper: dict, teacher: dict):
    b, net, llm, cfg = S.board, S.net, S.llm, S.cfg
    lead = f"paperlead-{k}"
    paper_wall = A.cfg_num(cfg, "paper_wallclock_s", 5400)
    paper_deadline = (time.monotonic() + paper_wall) if paper_wall is not None else None
    paper_fused = {"hit": False}

    def eff_deadline() -> float | None:
        cands = [x for x in (paper_deadline, S.run_deadline) if x is not None]
        return min(cands) if cands else None

    def is_fused() -> bool:
        return S.is_run_fused() or paper_fused["hit"] or (paper_deadline is not None and time.monotonic() >= paper_deadline)

    def trigger_fuse():
        if S.is_run_fused():
            S.mark_run_fused()
        if not paper_fused["hit"] and paper_deadline is not None and time.monotonic() >= paper_deadline:
            paper_fused["hit"] = True
            S.paper_fused[tpaper["short"]] = True
            msg = f"代表作 {tpaper['short']} 已达时长上限 {paper_wall:.0f} s，停止分配新任务并在收尾后汇总已有结果"
            A.record_fuse(b, "paper", lead, "wallclock", msg)
            b.say(lead, f"触发超时保护：{msg}。")

    b.spawn(lead, "paperlead", f"代表作 · {tpaper['short']}", parent="commander",
            info={"desc": "单篇代表作调度模块：收集引用论文、去重、排除自引并安排精读", "paper": tpaper.get("title") or tpaper["short"]})
    b.msg("commander", lead, "dispatch", f"调研代表作 {tpaper['short']}")
    if is_fused():
        trigger_fuse()
        b.status(lead, "done", "已超时，未启动")
        S.papers.append({"short": tpaper["short"], "error": "已达时长上限，未开始调研"})
        return
    b.status(lead, "working", "获取代表作信息")
    tp, st = await s2_paper(net, tpaper["id"], with_status=True)
    ext0 = {}
    m = re.match(r"(?i)arxiv:(.+)", tpaper["id"])
    if m:
        ext0["ArXiv"] = m.group(1)
    elif tpaper["id"].startswith("10."):
        ext0["DOI"] = tpaper["id"]
    b.status("gateway", "working", f"OpenAlex 查代表作：{tpaper['short']}")
    ow = await oa_find_work(net, (tp or {}).get("externalIds") or ext0, (tp or {}).get("title") or tpaper.get("title"))
    b.status("gateway", "idle", "")
    if not tp and ow:  # Semantic Scholar 查不到或限流：改用 OpenAlex 继续
        why = "Semantic Scholar 限流（HTTP 429）" if st == 429 else f"Semantic Scholar 查不到（HTTP {st}）"
        b.say(lead, f"{why}，改用 OpenAlex 的信息继续；这篇的引用列表只来自 OpenAlex（没有 Semantic Scholar 引用摘录）。")
        tp = {"title": ow.get("title"), "year": ow.get("publication_year"), "abstract": oa_abstract(ow.get("abstract_inverted_index")),
              "authors": [{"name": (a.get("author") or {}).get("display_name"), "authorId": oa_short((a.get("author") or {}).get("id"))}
                          for a in ow.get("authorships") or []], "_from": "openalex"}
    if not tp:
        why = "Semantic Scholar 限流（HTTP 429）且 OpenAlex 也找不到" if st == 429 else f"Semantic Scholar 查不到这篇论文（HTTP {st}），OpenAlex 也找不到"
        b.say(lead, f"{why}，跳过这篇代表作。")
        b.status(lead, "failed", "查不到代表作")
        S.papers.append({"short": tpaper["short"], "error": why})
        return
    authors = tp.get("authors") or []
    if ow and tp.get("_from") != "openalex":  # 合并 OpenAlex 的作者号，用于识别仅 OpenAlex 有的施引论文里的自引
        authors = authors + [{"name": (a.get("author") or {}).get("display_name"), "authorId": oa_short((a.get("author") or {}).get("id"))}
                             for a in ow.get("authorships") or []]
    t_first = authors[0]["name"].split()[-1] if authors else ""
    target = {"title": tp["title"], "short": tpaper["short"], "year": tp.get("year"),
              "summary": " ".join(split_sentences(tp.get("abstract") or "")[:2]),
              "authors": list(dict.fromkeys(a["name"] for a in authors if a.get("name")))}
    tname = norm_name(teacher["name_en"])
    tids = {a["authorId"] for a in authors if a.get("authorId") and norm_name(a["name"]) == tname}
    if not tids and tname:  # 姓名写法不同（如 K. Yu）：姓 + 名首字母兜底
        t_last, t_init = tname.split()[-1], tname[:1]
        tids = {a["authorId"] for a in authors if a.get("authorId") and norm_name(a["name"]).split()[-1:] == [t_last]
                and norm_name(a["name"])[:1] == t_init}
    S.teacher_s2_ids |= tids
    coauthor = {a["authorId"]: a["name"] for a in authors if a.get("authorId")}
    pc = SimpleNamespace(**vars(S))
    pc.target, pc.paperlead, pc.fused = target, lead, is_fused

    raw = []
    if tp.get("_from") != "openalex":
        b.status("gateway", "working", f"Semantic Scholar 引用查询：{tpaper['short']}")
        raw = await s2_citations(net, tpaper["id"])
    oa_raw = []
    if ow:
        b.status("gateway", "working", f"OpenAlex 引用查询：{tpaper['short']}")
        oa_raw = [oa_to_citation(w) for w in await oa_citing(net, ow["id"])]
    merged, dup, src = merge_sources(raw, oa_raw)
    b.status("gateway", "idle", "")
    b.write(lead, "sources", f"{tpaper['short']}：Semantic Scholar {src['s2_rows']} 条、OpenAlex {src['oa_rows']} 条 → 去重合并 {src['merged']} 篇"
            f"（两边都有 {src['both']}，仅 Semantic Scholar {src['s2_only']}，仅 OpenAlex {src['oa_only']}）")
    self_n = nonind_n = 0
    pool = []
    for it in merged:
        ids = {a.get("authorId") for a in it["citingPaper"].get("authors") or []}
        names = {norm_name(a.get("name")) for a in it["citingPaper"].get("authors") or []}
        if ids & tids:
            self_n += 1
            continue
        ov = [coauthor[i] for i in ids & set(coauthor)]
        if ov:
            it["_self"] = "非独立：与代表作作者重合（" + "、".join(ov) + "）"
            nonind_n += 1
        elif tname in names:
            it["_self"] = "非独立：作者中有与目标学者同名者（未能确认是否本人）"
            nonind_n += 1
        pool.append(it)
    # 只有 OpenAlex 记录的论文常常缺 arXiv 编号，但开放链接指向 arxiv.org：从链接里取出编号，改走 GCS / export，不去 arxiv.org 主站
    n_ax_from_url = 0
    for it in pool:
        cp = it["citingPaper"]
        if (cp.get("externalIds") or {}).get("ArXiv"):
            continue
        u = (cp.get("openAccessPdf") or {}).get("url") or ""
        if is_arxiv_host(urlsplit(u).hostname):
            m = re.search(r"/(?:abs|pdf|html)/(\d{4}\.\d{4,5})(?:v\d+)?", u)
            if m:
                cp["externalIds"] = dict(cp.get("externalIds") or {}, ArXiv=m.group(1))
                n_ax_from_url += 1
    if n_ax_from_url:
        b.status(lead, "working", f"从开放链接补出 arXiv 编号 {n_ax_from_url} 篇")
    has_ft = lambda it: bool((it["citingPaper"].get("externalIds") or {}).get("ArXiv") or (it["citingPaper"].get("openAccessPdf") or {}).get("url"))
    # 用户决定（2026-12-17）：拿不到全文的施引论文从一开始就不要。补完 arXiv 编号后，没有任何全文来源（没有 arXiv 编号、
    # 也没有开放 PDF）的直接排除，后面查作者、分诊、深读都不碰它们，只计数；下载失败的要试过才知道，在分诊前排除。
    n_pool_all = len(pool)
    no_source = [it for it in pool if not has_ft(it)]
    for it in no_source:
        it["_no_ft"] = "没有全文来源"
    pool = [it for it in pool if has_ft(it)]
    b.say(lead, f"排除自引后 {n_pool_all} 篇；其中 {len(no_source)} 篇没有任何全文来源（没有 arXiv 编号、也没有公开 PDF），"
                "直接排除，不查作者、不初筛、不精读，只计数。")
    cap = cfg.get("triage_cap")
    sampled_from = len(pool) if cap and len(pool) > cap else None
    if cap and len(pool) > cap:
        pool = random.Random(cfg.get("seed", 7)).sample(pool, cap)
        b.say(lead, f"引用论文超过 {cap} 篇，随机抽 {cap} 篇进入初筛（规则写入报告）。")
    b.write(lead, "citations", f"{tpaper['short']}：引用 {len(raw)} 条，去重 {len(merged)} 篇，排除自引 {self_n}，非独立 {nonind_n}")

    all_auth = [a for it in pool for a in it["citingPaper"].get("authors") or []]
    s2_ids = [a.get("authorId") for a in all_auth if (a.get("authorId") or "").isdigit()]
    oa_ids = [a.get("authorId") for a in all_auth if (a.get("authorId") or "").startswith("A")]
    s2a = await s2_authors(net, s2_ids) if s2_ids else {}
    for _ in range(2):
        if s2a or not s2_ids:
            break
        await asyncio.sleep(5)
        s2a = await s2_authors(net, s2_ids)
    S.verifier.s2.update(s2a)
    S.verifier.s2.update(await oa_author_stats(net, oa_ids))  # 仅 OpenAlex 有的作者：被引与 h 指数取自 OpenAlex
    hit_papers = flag_n = 0
    for it in pool:
        pres = [S.verifier.prescreen(a) for a in it["citingPaper"].get("authors") or []]
        it["_list_hits"] = [p["name"] for p in pres if p["list_hits"]]
        it["_flags"] = [p["name"] for p in pres if p["flag"]]
        hit_papers += bool(it["_list_hits"])
        flag_n += bool(it["_flags"])
    uniq = len({a.get("authorId") or a.get("name") for a in all_auth})
    b.write("verifier", "prescreen", f"{tpaper['short']}：{uniq} 位作者比对，{hit_papers} 篇含名单同名作者，{flag_n} 篇含高被引作者")

    pdf_docs: dict = {}
    deep_docs: dict = {}

    async def _get_pdf(p):
        """分诊前定位用：GCS 的 arXiv PDF → GCS 没有时 arXiv HTML（export，单连接）→ 其他开放 PDF；只存解析文本，不落原 PDF。"""
        ax = (p.get("externalIds") or {}).get("ArXiv")
        oa = (p.get("openAccessPdf") or {}).get("url")
        if ax:
            key = f"gcs-arxiv:{ax}"
            d = await asyncio.to_thread(load_doc, key)
            if d:
                return d, "GCS PDF（解析缓存）"
            b.status("gateway", "working", f"GCS arXiv PDF {ax}")
            name = await S.gw.gcs_name(ax)
            if name:
                raw_pdf, final_url, via = await S.gw.pdf(f"https://storage.googleapis.com/arxiv-dataset/{name}", "gcs")
                if raw_pdf:
                    try:
                        d = await asyncio.to_thread(parse_pdf, raw_pdf, final_url)
                    except Exception as e:  # noqa
                        return None, f"PDF 解析失败：{e!r}"[:120]
                    d.version = f"arXiv:{name.rsplit('/', 1)[-1][:-4]}（PDF，GCS 镜像）"
                    await asyncio.to_thread(save_doc, key, d)
                    return d, f"GCS PDF（经{S.gw.label(via)}）"
            got = await _html_arxiv(p)  # 桶里还没有（最新几周）或下载失败：取 export 的 HTML
            if got:
                return got
            if oa and is_arxiv_host(urlsplit(oa).hostname):
                oa = None  # arXiv 论文不再去 arxiv.org 取 PDF（15.5 s 一次）；export 也取不到就算无全文
        if oa:
            d = await asyncio.to_thread(load_doc, f"pdf:{oa}")
            if d:
                return d, "PDF（解析缓存）"
            b.status("gateway", "working", f"PDF {oa[:60]}")
            raw_pdf, final_url, via = await S.gw.pdf(oa, "oa_pdf")
            if raw_pdf:
                try:
                    d = await asyncio.to_thread(parse_pdf, raw_pdf, final_url)
                except Exception as e:  # noqa
                    return None, f"PDF 解析失败：{e!r}"[:120]
                await asyncio.to_thread(save_doc, f"pdf:{oa}", d)
                return d, f"PDF（经{S.gw.label(via)}）"
        return None, "无全文：GCS 无、arXiv HTML 取不到、开放 PDF 下载失败或不开放"

    async def _html_arxiv(p):
        """arXiv HTML：经 arXiv 通道（本机或远程，全局单连接）从 export.arxiv.org 取；取不到返回 None。"""
        ax = (p.get("externalIds") or {}).get("ArXiv")
        if ax and S.html:
            key = f"export-html:{ax}"
            d = await asyncio.to_thread(load_doc, key)
            if d:
                return d, "arXiv HTML（解析缓存）"
            r = await S.html.request(export_html_url(ax), prio=HTML_PRIO_DEEP)
            if r and r.get("status") == 200 and r.get("data"):
                html = r["data"].decode("utf-8", "replace")
                if "ltx_page_content" in html:
                    d = await asyncio.to_thread(parse_arxiv_html, html, export_html_url(ax))
                    await asyncio.to_thread(save_doc, key, d)
                    return d, f"arXiv HTML（export，经{S.gw.label(S.gw.arxiv_machine)}）"
        return None

    async def _get_deep(p):
        """深读用：arXiv HTML（export.arxiv.org，经 arXiv 通道）→ 退回分诊时的 PDF 文本。"""
        return await _html_arxiv(p) or await get_pdf(p)

    async def get_pdf(p):  # 同一篇只取一次
        key = p.get("paperId") or p.get("title")
        if key not in pdf_docs:
            pdf_docs[key] = asyncio.ensure_future(_get_pdf(p))
        return await pdf_docs[key]

    async def get_deep(p):
        key = p.get("paperId") or p.get("title")
        if key not in deep_docs:
            deep_docs[key] = asyncio.ensure_future(_get_deep(p))
        return await deep_docs[key]
    pc.get_doc = get_deep
    pc.locate = lambda d: locate(d, tpaper["match_patterns"], t_first, target["year"], tpaper["short"], target["authors"])

    tri = f"triage-{k}"
    b.spawn(tri, "triage", f"初筛 · {tpaper['short']}", parent=lead,
            info={"desc": "快速初筛器（单轮快判，不深度推理）：逐篇快速判断引用方式和优先级"})
    b.msg(lead, tri, "dispatch", f"初筛 {len(pool)} 篇")
    ins_min_prio = int(cfg.get("insurance_min_priority") or 0)
    is_ins_cand = lambda it: bool(it.get("_list_hits") or (cfg.get("insurance_flagged", True) and it.get("_flags")))
    need = [it for it in pool if has_ft(it)]
    pf_min = cfg.get("html_prefetch_min_priority", 50)
    prefetched: dict[str, dict] = {}  # arXiv 号 -> item
    cnt = {"loc": 0, "tri": 0}
    if pool:
        b.say(tri, f"{len(need)} 篇有全文来源：逐篇下载并定位引用处（同时保留 Semantic Scholar 引用摘录），定位完立即初筛；"
                   "下载失败或正文中定位不到引用（且无引用摘录）的不在分析范围，不初筛（只计数）。")

    async def one(it):
        if is_fused():
            return
        if not has_ft(it):  # 用户决定（2026-12-17）：拿不到全文的施引论文不在分析范围，不分诊、不深读，只计数
            it["_no_ft"] = "没有全文来源"
            return
        if has_ft(it):
            d = None
            try:
                d, note = await get_pdf(it["citingPaper"])
                if d is None:
                    it["_locate_note"] = note
                    it["_no_ft"] = "下载失败"
                    cnt["loc"] += 1
                    return
                else:
                    info = pc.locate(d)
                    it["_located"] = A.located_snippets(info, pdf=(d.kind == "pdf"))
                    if not it["_located"]:
                        # 定位器没找到：用 S2 引用原句在全文里反查段落与章节（用户决定 2026-12-18，单独计数）
                        s2_kept, _ = A.clean_contexts(it.get("contexts") or [])
                        if s2_kept and relocate_by_sentences(d, info, s2_kept):
                            it["_located"] = A.located_snippets(info, pdf=(d.kind == "pdf"))
                            it["_s2_relocated"] = True
                    if not it["_located"]:
                        # 用户决定（2026-12-17 D4）：定位修完仍定位不到的丢弃（不分诊不深读，只计数）；有 S2 原句的保留
                        if not s2_kept:
                            it["_locate_note"] = f"{note}：全文中未定位到引用（不在分析范围）"
                            it["_no_ft"] = "全文中定位不到引用"
                            cnt["loc"] += 1
                            return
                        it["_locate_note"] = f"{note}：全文中未定位到引用（保留 S2 原句）"
                    else:
                        it["_locate_note"] = (f"{note}：按 S2 原句反查定位到 {len(it['_located'])} 处" if it.get("_s2_relocated")
                                              else f"{note}：定位到 {len(it['_located'])} 处")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa
                it["_locate_note"] = f"定位出错：{e!r}"[:120]
                if d is None:  # 下载本身出错：同样算拿不到全文
                    it["_no_ft"] = "下载失败"
                    cnt["loc"] += 1
                    return
                s2_kept, _ = A.clean_contexts(it.get("contexts") or [])
                if not s2_kept:
                    it["_no_ft"] = "全文中定位不到引用"
                    cnt["loc"] += 1
                    return
            cnt["loc"] += 1
        if is_fused():
            return
        it["_tri"] = await A.triage(llm, b, target, it, tri)
        cnt["tri"] += 1
        if cnt["tri"] % 10 == 0 or cnt["tri"] == len(pool):
            b.status(tri, "working", f"定位 {cnt['loc']}/{len(need)}，初筛 {cnt['tri']}")
        ax = (it["citingPaper"].get("externalIds") or {}).get("ArXiv")
        is_pos_guess = it["_tri"]["guess"] in POS_GUESS
        ins_ok = (is_ins_cand(it) and it["_tri"]["priority"] >= ins_min_prio) or is_pos_guess
        if S.html and ax and not is_fused() and (it["_tri"]["priority"] >= pf_min or ins_ok):  # 边初筛边预取精读 HTML
            prefetched[ax] = it
            S.html.request(export_html_url(ax), prio=it["_tri"]["priority"] + (120 if is_pos_guess else (100 if ins_ok else 0)))
    b.status(tri, "working", f"初筛 0/{len(pool)}")
    await _run_tasks_with_deadline([one(it) for it in pool], eff_deadline(), S.fuse_grace_s, trigger_fuse)
    triaged_pool = [it for it in pool if "_tri" in it]
    dl_failed = [it for it in pool if it.get("_no_ft") == "下载失败"]
    not_located = [it for it in pool if it.get("_no_ft") == "全文中定位不到引用"]
    out_scope = no_source + dl_failed + not_located
    oos = {"no_source": len(no_source), "download_failed": len(dl_failed), "not_located": len(not_located)}
    if S.html and prefetched:  # 预取上限：深读名额上限的 1.5 倍（初判正向必读与大牛保底优先），其余未发出的取消
        cap = math.ceil(cfg.get("html_prefetch_ratio", 1.5) * cfg["quota_bounds"][1])
        order = sorted(prefetched.items(), key=lambda kv: (kv[1]["_tri"]["guess"] not in POS_GUESS, not is_ins_cand(kv[1]), -kv[1]["_tri"]["priority"]))
        for ax, _ in order[cap:]:
            S.html.cancel(export_html_url(ax))
    dist = {}
    for it in triaged_pool:
        dist[it["_tri"]["guess"]] = dist.get(it["_tri"]["guess"], 0) + 1
    evs = [it["_tri"]["evidence"] for it in triaged_pool]
    toks = [e["tokens"] for e in evs]
    tstat = {"papers": len(triaged_pool), "pool_total": len(pool), "source_s2": sum(e["source"] == "S2 原句" for e in evs),
             "source_located": sum(e["source"] == "全文定位" for e in evs), "title_only": sum(e["source"] == "仅标题（无原句）" for e in evs),
             "source_both": sum(e["source"] == "S2 原句 + 全文定位" for e in evs),
             "s2_matched_in_fulltext": sum(e.get("s2_matched_in_fulltext", 0) for e in evs),
             "s2_unmatched": sum(e.get("s2_unmatched", 0) for e in evs),
             "fulltext_sources": {k2: sum(1 for it in need if (it.get("_locate_note") or "").startswith(k2))
                                  for k2 in ("GCS PDF", "PDF", "arXiv HTML", "无全文", "PDF 解析失败", "定位出错")},
             "s2_sentences_raw": sum(e["s2_raw"] for e in evs), "s2_sentences_kept": sum(e["s2_kept"] for e in evs),
             "s2_sentences_used": sum(e["s2_used"] for e in evs), "s2_dropped_fragments_dups": sum(e["s2_dropped"] for e in evs),
             "budget_cut_papers": sum(bool(e["budget_cut"]) for e in evs), "with_fulltext": len(need),
             "fulltext_downloaded": len(triaged_pool) + len(not_located),
             "located_paragraphs": sum(e["located"] for e in evs),
             "locate_failed": sum(1 for it in need if not it.get("_located")),
             "s2_relocated": sum(1 for it in triaged_pool if it.get("_s2_relocated")),
             "out_of_scope_no_fulltext": len(out_scope), "out_of_scope_no_source": oos["no_source"],
             "out_of_scope_download_failed": oos["download_failed"], "out_of_scope_not_located": oos["not_located"],
             "fulltext_ok": len(triaged_pool),
             "tokens_est_total": sum(toks), "tokens_est_mean": round(sum(toks) / max(1, len(toks)), 1), "tokens_est_max": max(toks or [0]),
             "budget": A.TRIAGE_BUDGET, "loc_max_tokens": A.LOC_MAX_TOK}
    b.notes.setdefault("triage_evidence", {})[tpaper["short"]] = tstat
    with open(S.run_dir / "triage.jsonl", "a", encoding="utf-8") as fh:
        for it in triaged_pool:
            cp = it["citingPaper"]
            fh.write(json.dumps({"target": tpaper["short"], "paperId": cp.get("paperId"), "title": cp.get("title"), "year": cp.get("year"),
                                 "guess": it["_tri"]["guess"], "priority": it["_tri"]["priority"], "reason": it["_tri"].get("reason"),
                                 "evidence": it["_tri"]["evidence"], "evidence_text": it["_tri"].pop("_text", "")}, ensure_ascii=False) + "\n")
    b.write(tri, "triage_evidence", f"{tpaper['short']} 初筛材料：Semantic Scholar 摘录 {tstat['source_s2']} 篇、全文定位 {tstat['source_located']} 篇、"
            f"摘录+定位 {tstat['source_both']} 篇（其中按 S2 原句反查定位 {tstat['s2_relocated']} 篇）、仅标题 {tstat['title_only']} 篇；定位不到排除 {oos['not_located']} 篇；材料约 {tstat['tokens_est_total']:,} tokens")
    readable = triaged_pool
    b.status(tri, "done", "初筛完成" if len(triaged_pool) + len(dl_failed) + len(not_located) == len(pool)
             else f"初筛 {len(triaged_pool)}/{len(pool) - len(dl_failed) - len(not_located)}（已达上限）")
    b.msg(tri, "commander", "report", f"{tpaper['short']} 初筛：" + "，".join(f"{A.LABELS[x]} {v}" for x, v in sorted(dist.items(), key=lambda z: -z[1])[:4]))

    hi = sum(1 for it in triaged_pool if it["_tri"]["priority"] >= 60)
    summary = {"代表作": tpaper["short"], "引用论文（合并去重、排除自引后）": n_pool_all, "取到全文、可分析": len(triaged_pool),
               "不在分析范围（无来源/下载失败/定位不到）": f"{len(out_scope)}（无来源 {oos['no_source']}、下载失败 {oos['download_failed']}、定位不到 {oos['not_located']}）",
               "初筛分布": dist, "评分>=60": hi,
               "含名单同名作者的论文": hit_papers, "估算费用（不设上限）": f"${S.ledger.total['list_cost']:.3f}"}
    if is_fused():
        trigger_fuse()
        q = {"quota": 0, "rationale": "已达时长上限，停止分配新的精读任务"}
    else:
        b.status("commander", "thinking", f"确定 {tpaper['short']} 的精读名额")
        q = await A.commander_quota(llm, summary, cfg["quota_bounds"], board=b)
        b.decision_trace("commander", f"精读名额（{tpaper['short']}）", q["rationale"], {"quota": q["quota"]})
        b.msg("commander", lead, "decision", f"精读名额 {q['quota']} 篇")
        b.status("commander", "working", "")

    quota = q["quota"]
    rnd = random.Random(cfg.get("seed", 7) + k)
    chosen, ids = [], set()

    def pick(it, reason) -> bool:
        pid = _item_key(it)
        if pid not in ids:
            ids.add(pid)
            it["_pick_reason"] = reason
            chosen.append(it)
            return True
        return False

    n_pos = n_ins = n_main = n_rand_actual = 0
    if not is_fused() and quota > 0:
        for it in sorted(readable, key=lambda x: -x["_tri"]["priority"]):
            if it["_tri"]["guess"] in POS_GUESS and pick(it, f"初筛看好（直接精读）：{A.LABELS[it['_tri']['guess']]}，评分 {it['_tri']['priority']}"):
                n_pos += 1
        ins_cap = cfg.get("insurance_cap")
        ins = [it for it in readable if is_ins_cand(it) and it["_tri"]["priority"] >= ins_min_prio]
        ins.sort(key=lambda x: (not x["_list_hits"], -x["_tri"]["priority"]))
        ins = ins[:int(ins_cap)] if ins_cap is not None else ins
        for it in ins:
            who = (f"作者含名单同名者 {', '.join(it['_list_hits'][:2])}" if it["_list_hits"]
                   else f"作者含高被引学者 {', '.join(it['_flags'][:2])}")
            if pick(it, f"知名学者优先：{who}；初筛={A.LABELS[it['_tri']['guess']]}，评分 {it['_tri']['priority']}"):
                n_ins += 1
        ratio = float(cfg.get("random_check_ratio") or 0.0)
        n_rand_target = min(quota - 1, max(1, math.ceil(quota * ratio))) if (ratio > 0 and quota > 1) else 0
        for it in sorted(readable, key=lambda x: -x["_tri"]["priority"]):
            if n_main >= quota - n_rand_target:
                break
            if _item_key(it) in ids:
                continue
            if pick(it, f"按初筛评分 {it['_tri']['priority']}：{A.LABELS[it['_tri']['guess']]}（{it['_tri'].get('reason', '')}）"):
                n_main += 1
        rest = [it for it in readable if _item_key(it) not in ids]
        for it in rnd.sample(rest, min(n_rand_target, len(rest))):
            if pick(it, f"随机抽查（检验漏判）；初筛={A.LABELS[it['_tri']['guess']]}，评分 {it['_tri']['priority']}"):
                n_rand_actual += 1
    if S.html:
        chosen_ax = {(it["citingPaper"].get("externalIds") or {}).get("ArXiv") for it in chosen} - {None}
        for ax in chosen_ax:
            S.html.request(export_html_url(ax), prio=HTML_PRIO_DEEP)
        for ax in set(prefetched) - chosen_ax:
            S.html.cancel(export_html_url(ax))
    unread_hi = [it for it in triaged_pool if it not in readable and it["_tri"]["priority"] >= 60]
    b.say(lead, f"安排精读 {len(chosen)} 篇：初筛看好必读 {n_pos}、知名学者优先 {n_ins}（都不占名额），按评分 {n_main}，"
                f"随机抽查 {n_rand_actual}；{len(out_scope)} 篇不在分析范围（无来源 {oos['no_source']}、下载失败 {oos['download_failed']}、定位不到 {oos['not_located']}）。")

    auditor = A.Auditor(pc)
    arbiter = A.Arbiter(pc)
    drafts = []
    work_cap = max(4, int(A.cfg_num(cfg, "work_pool_cap", max(24, int(cfg.get("concurrency") or 20))) or 30))
    # 工作池在整次运行内共用（三篇代表作并行时合计不超过 work_cap，而不是每篇各 work_cap）
    if getattr(S, "work_sem", None) is None:
        S.work_sem = asyncio.Semaphore(work_cap)
    work_sem = S.work_sem
    pool_state = {"active": 0, "done": 0, "total": len(chosen)}

    def _update_lead_progress():
        wait_n = max(0, pool_state["total"] - pool_state["active"] - pool_state["done"])
        if pool_state["active"] > 0 or wait_n > 0:
            b.status(lead, "working", f"精读 {pool_state['active']} · 已完 {pool_state['done']} · 待排 {wait_n}")

    def queue_nodes(items):
        """分派即生成分析员节点（状态 queued，前端收进“排队中”）；拿到工作池位置后才展开开工。"""
        for it in items:
            if it.get("_aid_no"):
                continue
            S.analyst_no += 1
            it["_aid_no"] = S.analyst_no
            aid = f"analyst-{S.analyst_no:02d}"
            label, info = A.analyst_node(pc, it, it["_tri"])
            b.spawn(aid, "analyst", label, parent=lead, info=info)
            b.status(aid, "queued", "排队等待精读")

    async def work(it):
        if is_fused():
            return
        async with work_sem:
            if is_fused():
                return
            pool_state["active"] += 1
            _update_lead_progress()
            an = None
            fin = ["failed", "未完成"]  # 复核等全部结束后才设定节点最终状态（期间显示“等待核查与复核”）
            try:
                if not it.get("_aid_no"):
                    S.analyst_no += 1
                    it["_aid_no"] = S.analyst_no
                ikey = _item_key(it)
                ckpt_hit = S.ckpt.get_case(tpaper["short"], ikey)
                if ckpt_hit is not None:
                    aid = f"analyst-{it['_aid_no']:02d}"
                    draft = ckpt_hit["draft"]
                    drafts.append(draft)
                    outcome = ckpt_hit["outcome"]
                    payload = ckpt_hit.get("payload") or {}
                    if outcome == "issued":
                        async with S.evlock:
                            dup_of = _find_duplicate_evidence(S.issued, tpaper["short"], draft)
                            if dup_of is None:
                                ev = dict(payload, eid=f"E{len(S.issued) + 1:02d}", target=tpaper["short"], analyst=aid)
                                S.issued.append(ev)
                                b.evidence.append(ev)
                        if dup_of is None:
                            b.emit("evidence", aid, ev)
                            b.write(aid, "evidence", f"断点复用 {ev['eid']}：{ev['label_zh']}｜{A._short(ev['title'], 40)}")
                            b.status(aid, "done", f"断点复用 {ev['eid']}")
                            fin[:] = ["done", f"断点复用 {ev['eid']}"]
                        else:
                            S.filtered.append(draft | {"final_label": "duplicate_version", "target": tpaper["short"], "duplicate_of": dup_of["eid"]})
                            b.status(aid, "filtered", f"断点复用（重复并入 {dup_of['eid']}）")
                            fin[:] = ["filtered", f"断点复用（并入 {dup_of['eid']}）"]
                    elif outcome == "uncertain":
                        S.uncertain.append(payload | {"target": tpaper["short"]})
                        b.bump("uncertain", aid, f"断点复用存疑：{A._short(draft.get('title', ''), 40)}")
                        b.status(aid, "filtered", "断点复用：存疑")
                        fin[:] = ["filtered", "断点复用：存疑"]
                    else:
                        S.filtered.append(payload | {"target": tpaper["short"]})
                        b.bump("filtered", aid, "断点复用：未收录")
                        b.status(aid, "filtered", "断点复用：未收录")
                        fin[:] = ["filtered", "断点复用：未收录"]
                    return
                an = A.Analyst(it["_aid_no"], pc, it, it["_tri"])
                an.defer_final = True
                draft = await an.run()
                draft_idx = len(drafts)
                drafts.append(draft)
                if draft["finding"].get("skipped_by_fuse"):
                    draft["authors_detail"] = author_detail(S, it["citingPaper"])
                    S.filtered.append(draft | {"target": tpaper["short"]})
                    b.bump("filtered", an.id, "已达时限，跳过精读")
                    fin[:] = ["filtered", "已达时限，跳过精读"]
                    return
                lab = draft["finding"]["label"]
                is_pos_cand = lab in A.ISSUABLE
                to_check = (set(it.get("_list_hits") or []) | set(it.get("_flags") or [])) if is_pos_cand else set(it.get("_list_hits") or [])
                # 拿到论文首页作者文本后，对缩写作者免费还原全名再撞官方名单，补捞初筛阶段漏掉的缩写大牛
                ab_blk = (an.doc.authors_block if an.doc else "") or ""
                if ab_blk:
                    for au in it["citingPaper"].get("authors") or []:
                        nm = au.get("name") or ""
                        if nm and nm not in to_check:
                            full_nm = expand_abbrev_from_block(nm, ab_blk)
                            if full_nm and S.verifier.index.match(full_nm, allow_abbrev=False):
                                to_check.add(nm)
                if to_check and not is_fused():
                    mode_zh = "深度核查头衔" if is_pos_cand else "官方名单本地核查"
                    b.decision_trace(an.id, "学者头衔核查", f"作者含{'名单同名或高被引' if is_pos_cand else '官方名单同名'}学者 {', '.join(sorted(to_check)[:3])}，{mode_zh}", {})
                    for au in it["citingPaper"].get("authors") or []:
                        if au.get("name") in to_check:
                            await S.verifier.verify(au, it["citingPaper"], an.doc, an.id, allow_web=is_pos_cand)
                draft["authors_detail"] = author_detail(S, it["citingPaper"])
                if lab not in A.ISSUABLE:
                    rec = draft | {"target": tpaper["short"]}
                    S.filtered.append(rec)
                    S.ckpt.save_case(tpaper["short"], ikey, "filtered", draft, rec)
                    b.bump("filtered", an.id, f"未收录：{A.LABELS[lab]}")
                    fin[:] = ["filtered", f"未收录：{A.LABELS[lab]}"]
                    return
                rv = await auditor.review(an, draft)
                draft = rv["draft"]
                detail = author_detail(S, it["citingPaper"])
                draft["authors_detail"] = detail
                drafts[draft_idx] = draft
                final = draft["finding"]["label"]
                esc = None
                if not rv["agreed"]:
                    # 复核分歧交给独立的 Arbiter 终裁（每桩一个，挂在 Red Team 下）；Commander 不再判断单篇证据
                    esc = await arbiter.judge(an, draft, rv, an.id.split("-")[1])
                    if esc["decision"] == "mark_uncertain":
                        rec = draft | {"audit": rv["history"], "arbitration": esc, "target": tpaper["short"]}
                        S.uncertain.append(rec)
                        S.ckpt.save_case(tpaper["short"], ikey, "uncertain", draft, rec)
                        b.bump("uncertain", esc["arbiter"], f"有分歧：{A._short(draft['title'], 40)}")
                        fin[:] = ["filtered", "复核有分歧，仲裁标为存疑"]
                        return
                    final = esc["label"]
                if final not in A.ISSUABLE:
                    rec = draft | {"audit": rv["history"], "final_label": final, "target": tpaper["short"]}
                    S.filtered.append(rec)
                    S.ckpt.save_case(tpaper["short"], ikey, "filtered", draft, rec)
                    b.bump("filtered", rv["case"], f"复核后未收录：{A.LABELS[final]}")
                    fin[:] = ["filtered", f"复核后未收录：{A.LABELS[final]}"]
                    return
                prestige = [{"name": a["name"], "titles": a["titles"], "role": a["role"], "verdict": a["verdict"],
                             "h": a["h"], "cites": a["cites"], "affiliation": a["affiliation"]} for a in detail if a["titles"]]
                loc = draft.get("location") or {}
                async with S.evlock:
                    dup_of = _find_duplicate_evidence(S.issued, tpaper["short"], draft)
                    if dup_of is None:
                        ev = {"eid": f"E{len(S.issued) + 1:02d}", "target": tpaper["short"], "label": final, "label_zh": A.LABELS[final],
                              "title": draft["title"], "year": draft["year"], "venue": draft["venue"], "authors": draft["authors"],
                              "arxiv": draft["arxiv"], "doi": draft["doi"], "url": draft["url"], "version": draft["version"],
                              "section": loc.get("section"), "para": loc.get("para"), "quote": draft["finding"].get("quote"),
                              "paragraph": loc.get("paragraph"), "rationale": draft["finding"].get("rationale"), "audit": rv["history"],
                              "prestige": prestige, "authors_detail": detail, "non_independent": it.get("_self"), "pick_reason": it.get("_pick_reason"),
                              "analyst": an.id, "auditor_case": rv["case"], "n_occurrences": draft["n_occurrences"],
                              "occ_sections": draft["occ_sections"], "merged_versions": it.get("_merged_versions") or [],
                              "arbitration": esc}
                        S.issued.append(ev)
                        b.evidence.append(ev)
                if dup_of is not None:
                    rec = draft | {"audit": rv["history"], "final_label": "duplicate_version",
                                   "target": tpaper["short"], "duplicate_of": dup_of["eid"]}
                    S.filtered.append(rec)
                    S.ckpt.save_case(tpaper["short"], ikey, "filtered", draft, rec)
                    b.decision_trace(rv["case"], "跨版本去重", f"与已收录 {dup_of['eid']}（{A._short(dup_of['title'], 35)}）为同篇不同版本或同句重复，合并记录不重复计条", {})
                    b.bump("filtered", rv["case"], f"跨版本重复，已合并至 {dup_of['eid']}")
                    fin[:] = ["filtered", f"跨版本重复（并入 {dup_of['eid']}）"]
                    return
                S.ckpt.save_case(tpaper["short"], ikey, "issued", draft, ev)
                b.emit("evidence", rv["case"], ev)
                b.write(rv["case"], "evidence", f"收录 {ev['eid']}：{ev['label_zh']}｜{A._short(ev['title'], 40)}")
                fin[:] = ["done", f"已收录 {ev['eid']}：{ev['label_zh']}"]
            finally:
                if an is not None:
                    b.status(an.id, fin[0], fin[1])
                pool_state["active"] = max(0, pool_state["active"] - 1)
                pool_state["done"] += 1
                _update_lead_progress()

    async def eco():
        es = f"ecoscout-{k}"
        b.spawn(es, "ecoscout", f"生态调查 · {tpaper['short']}", parent=lead,
                info={"desc": "生态调查模块：开源线检索 GitHub / Hugging Face，产业线查公司产品、技术博客与平台托管，逐个核查并独立复核"})
        b.status(es, "working", f"检索 GitHub / Hugging Face：{tpaper['short']}")
        # 精确短语优先（避免把 ACT-SQL / META-GUI 拆词搜出无关高星仓库），按 GitHub 相关度优先排序；再补论文主标题检索
        short_q = tpaper["short"].strip()
        phrase_q = f'"{short_q}"' if ("-" in short_q or " " in short_q) else short_q
        gh = await github_repos(net, phrase_q, sort=None)
        gh_items = list((gh or {}).get("items", []))
        seen_full = {r.get("full_name") for r in gh_items}
        if target.get("title"):
            title_head = re.sub(r"[^A-Za-z0-9\s-]", " ", target["title"].split(":")[0])
            title_q = " ".join(title_head.split()[:6])
            if title_q and title_q.lower() != short_q.lower() and (len(short_q) <= 4 or len(gh_items) < 4):
                gh2 = await github_repos(net, f'"{title_q}"' if len(title_q.split()) >= 2 else title_q, sort=None)
                for r in (gh2 or {}).get("items", []):
                    if r.get("full_name") not in seen_full:
                        gh_items.append(r)
                        seen_full.add(r.get("full_name"))
        # 优先保留“标题/简介含简称或相关度高”的非零星仓库，再按星标参考排前 10
        hf = await hf_models(net, tpaper["short"].lower())
        repos = [{"name": r["full_name"], "url": r["html_url"], "stars": r["stargazers_count"], "forks": r["forks_count"],
                  "desc": (r.get("description") or "")[:160], "default_branch": r.get("default_branch"),
                  "homepage": r.get("homepage") or ""} for r in gh_items[:10]]
        models = [{"id": m.get("id"), "downloads": m.get("downloads"), "likes": m.get("likes")} for m in (hf or [])[:10]]
        # 产业线参考数据：名称含简称、下载量最高的 HF 模型的派生模型数，以及名称含简称的 Spaces 数（只作线索）
        hf_extra = {}
        base = next((m for m in sorted(models, key=lambda m: -(m.get("downloads") or 0))
                     if short_q.lower().replace("-", "") in (m.get("id") or "").lower().replace("-", "")), None)
        if base:
            hf_extra["base_model"] = base["id"]
            hf_extra["derived_n"] = await hf_derived_count(net, base["id"])
        hf_extra["spaces_n"] = await hf_spaces_count(net, tpaper["short"].lower())
        top = repos[0] if repos else None
        b.say(es, (f"GitHub 检索到 {(gh or {}).get('total_count')} 个候选，最相关候选 {top['name']}（★{top['stars']}）。" if top else "GitHub 无直接候选仓库。")
              + f" HF 相关模型 {len(models)} 个。开始分派 EcoAnalyst 核查真伪。")

        star_th = int(cfg.get("eco_star_threshold", 10))
        max_repos = int(cfg.get("eco_max_repos", 4))
        high_repos = [r for r in repos if (r.get("stars") or 0) >= star_th][:max_repos]
        eco_auditor = A.EcoAuditor(pc)
        verified_list: list[dict] = []
        rejected_list: list[dict] = []
        n_eco_auditors = 0

        async def run_one_eco(sub_idx: int, repo_obj: dict | None, mode: str = "open_source"):
            nonlocal n_eco_auditors
            if is_fused():
                return
            aid = f"eco-{k}-ind" if mode == "industry" else f"eco-{k}-{sub_idx:02d}"
            ea = A.EcoAnalyst(aid, es, pc, repo=repo_obj,
                              fallback_repos=(repos[:4] if (repo_obj is None and mode != "industry") else None),
                              hf_models=(models if repo_obj is None else None), mode=mode, hf_extra=hf_extra)
            draft = await ea.run()
            if draft["finding"].get("skipped_by_fuse"):
                return
            lab = draft["finding"]["label"]
            if lab not in A.ECO_ISSUABLE:
                rejected_list.append({
                    "repo": draft["repo"], "stars": draft.get("stars"), "url": draft.get("url"),
                    "label": lab, "label_zh": A.ECO_LABELS[lab],
                    "rationale": draft["finding"].get("rationale"), "quote": draft["finding"].get("quote"),
                    "by": aid, "audited": False,
                })
                return
            async with S.eco_lock:
                S.eco_auditor_no += 1
                seq_no = S.eco_auditor_no
            n_eco_auditors += 1
            rv = await eco_auditor.review(ea, draft, seq_no)
            final_lab = rv["final_label"]
            draft = rv["draft"]
            entry = {
                "repo": draft["repo"], "stars": draft.get("stars"), "forks": draft.get("forks"),
                "url": draft["finding"].get("source_url") or draft.get("url"),
                "label": final_lab, "label_zh": A.ECO_LABELS[final_lab],
                "quote": draft["finding"].get("quote"), "rationale": draft["finding"].get("rationale"),
                "eco_analyst": aid, "auditor_case": rv["case"], "audit": rv["history"], "agreed": rv["agreed"],
                "kind": "industry" if final_lab in A.ECO_INDUSTRY else "open_source",
            }
            if final_lab in A.ECO_ISSUABLE:
                verified_list.append(entry)
                b.write(rv["case"], "ecosystem", f"生态核实：{A.ECO_LABELS[final_lab]}｜{draft['repo']}")
            else:
                rejected_list.append(entry | {"by": rv["case"], "audited": True})

        if high_repos:
            b.status(es, "working", f"安排核查 {len(high_repos)} 个高星开源仓库")
            await _run_tasks_with_deadline([run_one_eco(i + 1, rp) for i, rp in enumerate(high_repos)],
                                           eff_deadline(), S.fuse_grace_s, trigger_fuse)
            n_eco_analysts = len(high_repos)
            if not verified_list and not is_fused() and S.eco_search:
                b.status(es, "working", "高星候选均不相关，补充综合检索官方仓库")
                await _run_tasks_with_deadline([run_one_eco(n_eco_analysts + 1, None)],
                                               eff_deadline(), S.fuse_grace_s, trigger_fuse)
                n_eco_analysts += 1
        else:
            b.status(es, "working", "无高星仓库，安排 1 项综合开源核查")
            await _run_tasks_with_deadline([run_one_eco(1, None)], eff_deadline(), S.fuse_grace_s, trigger_fuse)
            n_eco_analysts = 1

        # 产业线：每篇代表作 1 位产业生态分析员（需要网页搜索）
        n_ind = 0
        if S.eco_search and not is_fused() and cfg.get("eco_industry", True):
            b.status(es, "working", "产业线：查公司产品、技术博客与平台托管")
            await _run_tasks_with_deadline([run_one_eco(0, None, mode="industry")], eff_deadline(), S.fuse_grace_s, trigger_fuse)
            n_ind = 1
        n_ind_ok = sum(1 for v in verified_list if v.get("kind") == "industry")
        b.say(es, f"生态调查完成：开源与产业共确认有效 {len(verified_list)} 项（其中产业 {n_ind_ok} 项），排除同名无关 {len(rejected_list)} 项（独立复核 {n_eco_auditors} 项）。")
        b.status(es, "done", f"确认 {len(verified_list)} / 排除 {len(rejected_list)}")
        return {"github_total": (gh or {}).get("total_count"), "repos": repos, "hf_models": models, "hf_extra": hf_extra,
                "industry_analysts": n_ind,
                "fetched": time.strftime("%Y-%m-%d %H:%M"), "query": tpaper["short"],
                "verified": verified_list, "rejected": rejected_list,
                "eco_analysts": n_eco_analysts, "eco_auditors": n_eco_auditors}

    b.status(lead, "working", f"安排 {len(chosen)} 位分析员精读")
    queue_nodes(chosen)
    res = await _run_tasks_with_deadline([eco(), *(work(it) for it in chosen)], eff_deadline(), S.fuse_grace_s, trigger_fuse)
    eco_data = res[0] if res and isinstance(res[0], dict) else {"github_total": None, "repos": [], "hf_models": [],
                                                                "fetched": time.strftime("%Y-%m-%d %H:%M"), "query": tpaper["short"]}
    by = {}
    for d in drafts:
        by[A.LABELS[d["finding"]["label"]]] = by.get(A.LABELS[d["finding"]["label"]], 0) + 1

    # 先构造 pinfo 并注册进 S.papers，再定义 more() 闭包，避免闭包引用未赋值的 pinfo
    pinfo = {"short": tpaper["short"], "title": target["title"], "year": target["year"], "id": tpaper["id"],
             "selection_note": tpaper.get("selection_note"), "raw": len(raw), "merged": len(merged), "dedup_removed": dup, "sources": src,
             "self_excluded": self_n, "non_independent": nonind_n, "triaged": len(triaged_pool), "readable": len(readable),
             "pool": n_pool_all, "out_of_scope_no_fulltext": len(out_scope), "out_of_scope_no_source": oos["no_source"],
             "out_of_scope_download_failed": oos["download_failed"], "out_of_scope_not_located": oos["not_located"],
             "triage_sampled_from": sampled_from,
             "quota": quota, "quota_why": q["rationale"], "deep_read": len(drafts), "positive_guess_must_read": n_pos,
             "insurance": n_ins, "random": n_rand_actual, "baseline_as_credit": True,
             "no_fulltext": sum(1 for d in drafts if d["finding"].get("no_fulltext")), "high_priority_unreadable": len(unread_hi),
             "deep_dist": by, "issued": sum(1 for e in S.issued if e["target"] == tpaper["short"]),
             "authors_unique": uniq, "list_hit_papers": hit_papers, "flag_papers": flag_n, "ecosystem": eco_data}
    S.papers.append(pinfo)
    seen_vip: set = set()
    mine = lambda: [e for e in S.issued if e["target"] == tpaper["short"]]
    pinfo["round_log"] = [round_outcome("首轮", len(drafts), mine(), seen_vip)]
    pinfo["spot_check"] = spot_check_outcome([it for it in chosen if (it.get("_pick_reason") or "").startswith("随机抽查")],
                                             [e for e in mine() if (e.get("pick_reason") or "").startswith("随机抽查")])

    def remaining():
        rest = [it for it in readable if _item_key(it) not in ids]
        return {**remaining_profile(rest), "各轮收效": pinfo.get("round_log", []), "首轮随机抽查收效": pinfo.get("spot_check")}

    async def more(n: int, rnd_no: int, focus: str = "priority") -> int:
        """Commander 决定不停止：从剩余可读论文中按指定方式再深读 n 篇。"""
        if is_fused():
            trigger_fuse()
            return 0
        cand = select_extra([it for it in readable if _item_key(it) not in ids], n, focus)
        issued_before = {id(e) for e in mine()}
        for it in cand:
            pick(it, f"总控追加精读（第 {rnd_no} 轮，{EXTRA_FOCUS.get(focus, focus)}）：初筛评分 {it['_tri']['priority']}，{A.LABELS[it['_tri']['guess']]}")
            ax = (it["citingPaper"].get("externalIds") or {}).get("ArXiv")
            if S.html and ax:
                S.html.request(export_html_url(ax), prio=HTML_PRIO_DEEP)
        if not cand:
            return 0
        b.msg("commander", lead, "dispatch", f"追加精读 {len(cand)} 篇（第 {rnd_no} 轮）")
        queue_nodes(cand)
        pool_state["total"] += len(cand)
        b.status(lead, "working", f"追加精读 {len(cand)} 篇")
        before = len(drafts)
        await _run_tasks_with_deadline([work(it) for it in cand], eff_deadline(), S.fuse_grace_s, trigger_fuse)
        dist = {}
        for d in drafts:
            dist[A.LABELS[d["finding"]["label"]]] = dist.get(A.LABELS[d["finding"]["label"]], 0) + 1
        added = len(drafts) - before
        pinfo.update({"deep_read": len(drafts), "deep_dist": dist, "issued": sum(1 for e in S.issued if e["target"] == tpaper["short"]),
                      "no_fulltext": sum(1 for d in drafts if d["finding"].get("no_fulltext")),
                      "extra_rounds": pinfo.get("extra_rounds", []) + [{"round": rnd_no, "n": added, "focus": focus}]})
        pinfo["round_log"].append(round_outcome(f"追加第 {rnd_no} 轮（{EXTRA_FOCUS.get(focus, focus)}）", added,
                                                [e for e in mine() if id(e) not in issued_before], seen_vip))
        b.status(lead, "done", "完成" if not is_fused() else "已达时限，提前收尾")
        return added

    S.more[tpaper["short"]] = more
    S.remaining[tpaper["short"]] = remaining
    b.status(lead, "done", "完成" if not is_fused() else "已达时限，提前收尾")


def author_detail(S, paper: dict) -> list[dict]:
    """施引论文每位作者：序位、被引、h 指数、单位（S2 / OpenAlex 档案），以及核验过的头衔或失败状态。"""
    names = [a.get("name") for a in paper.get("authors") or []]
    out = []
    for i, au in enumerate(paper.get("authors") or []):
        key = au.get("authorId") or norm_name(au.get("name"))
        meta = S.verifier.s2.get(au.get("authorId") or "", {}) if S.verifier else {}
        r = {}
        if S.verifier:
            r = (S.verifier.cache.get(key)
                 or (S.verifier.failed.get(key) or {}).get("res")
                 or S.board.persons.get(key)
                 or {})
        ok = r.get("verdict") in ("confirmed", "likely", "web")
        role = "唯一作者" if len(names) == 1 else ("第一作者" if i == 0 else ("末位作者" if i == len(names) - 1 else f"第 {i + 1} 作者"))
        out.append({"name": au.get("name"), "role": role, "h": meta.get("hIndex"), "cites": meta.get("citationCount"),
                    "affiliation": "；".join((meta.get("affiliations") or [])[:2]) or None,
                    "titles": r.get("titles") if ok else [],
                    "verdict": r.get("verdict") if (ok or r.get("verdict") in ("search_failed", "unknown")) else None,
                    "checked": bool(r), "summary": r.get("summary")})
    return out


async def run_session(cfg: dict, instruction: str | None, run_id: str, interactive: bool, on_session=None, resume_from: str | Path | None = None):
    S = Session(cfg, run_id, interactive, resume_from=resume_from)
    if on_session:
        on_session(S)
    b = S.board
    _index_update({"run_id": run_id, "status": "running", "time": time.strftime("%Y-%m-%d %H:%M"),
                   "instruction": instruction or cfg.get("teacher", {}).get("name")})
    try:
        b.emit("run_start", "commander", {"run_id": run_id, "config": cfg, "instruction": instruction})
        b.spawn("commander", "commander", "总控", info={"desc": "理解指令、确认学者身份、挑选代表作、决定精读名额、处理复核分歧与决定何时结束"})
        b.spawn("blackboard", "blackboard", "进展看板", parent="commander", info={"desc": "汇总精读进度、有效引用、头衔核查与关键决策"})
        S.gw.spawn_nodes()  # 下载调度独立于总控，下挂本机与远程机器
        b.spawn("verifier", "verifier_hub", "头衔核查", parent="commander",
                info={"desc": "头衔核查调度模块：查缓存、合并重复请求、比对官方名单；需要调模型或联网时，为每位学者指派一个核查员智能体"})
        b.spawn("redteam", "redteam", "引用复核", parent="commander",
                info={"desc": "独立复核调度模块：为每条待收录的引用结论指派独立的复核员检查"})
        b.spawn("eco_redteam", "eco_redteam", "开源复核", parent="commander",
                info={"desc": "开源项目复核调度模块：为每个开源项目结论指派独立复核员，排除同名无关项目与夸大描述"})
        S.red_active.clear()
        S.eco_red_active.clear()
        if instruction:
            S.instruction = instruction
            b.emit("user_msg", "user", {"text": instruction})
            b.status("commander", "thinking", "理解指令")
            req = await parse_instruction(S.llm, instruction, board=b)
            b.say("commander", f"收到。要查：{req.get('name_zh') or ''} {req.get('name_en')}，{req.get('affiliation_zh') or req.get('affiliation_en') or '机构未给'}。开始定位。")
            lists_task = asyncio.create_task(build_lists(S.net))
            try:
                person = await disambiguate(S, req)
                teacher = {"name": req.get("name_zh") or req.get("name_en"), "name_en": req.get("name_en"),
                           "affiliation": req.get("affiliation_zh") or req.get("affiliation_en") or "", "label": person.get("label")}
                papers = await select_papers(S, person, req, cfg["max_papers"])
                lists = await lists_task
            except BaseException:
                if not lists_task.done():
                    lists_task.cancel()
                raise
        else:
            teacher = cfg["teacher"]
            papers = cfg["representative_papers"]
            b.say("commander", f"按配置调研：{teacher['name']}，代表作 {', '.join(p['short'] for p in papers)}。")
            lists = await build_lists(S.net)
        pidx = PrestigeIndex(lists)
        ws_to = A.cfg_num(cfg, "web_search_timeout_s", 30) or 30.0
        search = (lambda q, purpose: web_search(S.net, q, purpose, S.search_key, timeout_s=ws_to)) if S.search_key else None
        web_cap = A.cfg_num(cfg, "web_search_cap", 500)
        wf_to = float(A.cfg_num(cfg, "web_fetch_timeout_s", 15) or 15.0)
        wf_bytes = int(A.cfg_num(cfg, "web_fetch_max_bytes", 524288) or 524288)
        wf_chars = int(A.cfg_num(cfg, "web_fetch_max_chars", 12000) or 12000)
        fetcher = lambda u: fetch_webpage(S.net, u, max_bytes=wf_bytes, max_chars=wf_chars, timeout_s=wf_to)
        S.verifier = A.Verifier(S.llm, b, pidx, {}, cfg["prestige_thresholds"],
                                search=search, web_cap=web_cap, fetcher=fetcher, cfg=cfg)
        S.eco_fetch = fetcher
        S.eco_readme = lambda repo, br=None: github_readme(S.net, repo, br, max_chars=wf_chars, timeout_s=wf_to)

        async def _eco_search(who: str, q: str, purpose: str):
            if not S.verifier or not S.verifier.search:
                return None, "网页搜索未配置"
            fetched = time.strftime("%Y-%m-%d %H:%M")
            rec = {"who": who, "query": q, "fetched": fetched, "n": 0, "status": "ok"}
            if S.verifier.web_cap is not None and S.verifier.web_used >= S.verifier.web_cap:
                rec.update(status="skipped", reason=f"达到全局网页搜索上限（{int(S.verifier.web_cap)} 次）")
                b.notes.setdefault("eco_web_search", []).append(rec)
                return None, rec["reason"]
            S.verifier.web_used += 1
            b.msg(who, "gateway", "request", f"生态网页搜索：{q}")
            try:
                res = await S.verifier.search(q, purpose)
                if res is None:
                    raise RuntimeError("网页搜索未配置")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa
                reason = str(e) or type(e).__name__
                rec.update(status="failed", reason=reason)
                b.notes.setdefault("eco_web_search", []).append(rec)
                return None, reason
            rec["n"] = len(res)
            if not res:
                rec["status"] = "empty"
            b.notes.setdefault("eco_web_search", []).append(rec)
            return res, None
        S.eco_search = _eco_search if search else None
        if search:
            b.write("gateway", "search",
                    f"网页搜索已启用（TinySearch）{'，全局上限 ' + str(int(web_cap)) + ' 次' if web_cap else ''}，单人核查上限 {S.verifier.per_person_search_cap} 次，单次超时 {int(ws_to)} s；网页正文读取已启用（≤{wf_bytes // 1024} KB / {int(wf_to)} s）")
        b.write("gateway", "lists", "头衔名单：" + "，".join(f"{x} {v} 人" for x, v in pidx.stats().items()))
        if not papers:
            b.say("commander", "没有选出可调研的代表作，停止。")
        b.status("commander", "working", f"并行调研 {len(papers)} 篇代表作")
        await _run_tasks_with_deadline([run_paper(S, i + 1, p, teacher) for i, p in enumerate(papers)],
                                       S.run_deadline, S.fuse_grace_s, S.mark_run_fused)

        coverage = {"代表作": [p["short"] for p in S.papers], "签发证据": len(S.issued), "存疑": len(S.uncertain),
                    "深读合计": sum(p.get("deep_read", 0) for p in S.papers), "过滤合计": len(S.filtered),
                    "已花费（标价，不设上限）": f"${S.ledger.total['list_cost']:.3f}", "模型调用": S.ledger.total["calls"],
                    "各代表作": {p["short"]: {k2: p.get(k2) for k2 in ("merged", "self_excluded", "pool", "out_of_scope_no_fulltext", "out_of_scope_not_located", "triaged", "readable", "positive_guess_must_read", "deep_read", "issued")} for p in S.papers}}
        rounds, fuse = 0, int(cfg.get("extra_round_fuse") or 3)
        while True:
            if not S.papers:  # 没有可调研的代表作：不必让模型判断，直接停止
                stop = {"stop": True, "reason": "没有可调研的代表作（未定位到学者或未选出论文）", "unknowns": []}
                break
            coverage = {"代表作": [p["short"] for p in S.papers], "签发证据": len(S.issued), "存疑": len(S.uncertain),
                        "深读合计": sum(p.get("deep_read", 0) for p in S.papers), "过滤合计": len(S.filtered),
                        "已花费（标价，不设上限）": f"${S.ledger.total['list_cost']:.3f}", "模型调用": S.ledger.total["calls"],
                        "各代表作": {p["short"]: {**{k2: p.get(k2) for k2 in ("merged", "self_excluded", "pool", "out_of_scope_no_fulltext", "out_of_scope_not_located", "triaged", "readable", "positive_guess_must_read", "deep_read", "issued", "deep_dist")},
                                              **(S.remaining[p["short"]]() if p["short"] in S.remaining else {})} for p in S.papers},
                        "已追加深读轮数": rounds}
            if S.is_run_fused():
                S.mark_run_fused()
                stop = {"stop": True, "reason": "整次调研已达时长上限，停止追加精读并输出已有结果与报告",
                        "unknowns": ["整次调研已达时长上限，部分论文未能完成精读或追加核查"]}
                break
            b.status("commander", "thinking", "决定是否结束调研")
            stop = await A.commander_stop(S.llm, coverage, board=b)
            extra = {k2: parse_extra(v) for k2, v in (stop.get("extra") or {}).items() if k2 in S.more}
            extra = {k2: v for k2, v in extra.items() if v[0] > 0}
            go = not stop.get("stop", True) and bool(extra)
            if stop.get("analysis"):
                b.say("commander", f"研判：{stop['analysis']}")
            b.decision_trace("commander", "结束调研" if not go else "追加精读", stop.get("reason", ""),
                             {"stop": not go, "extra": {k2: {"n": n, "focus": f} for k2, (n, f) in extra.items()},
                              "analysis": stop.get("analysis", "")})
            if not go:
                break
            if rounds >= fuse:
                A.record_fuse(b, "run", "commander", "cap", f"追加精读已达 {rounds} 轮上限，停止追加")
                b.say("commander", f"已追加 {rounds} 轮，达到上限，结束调研。")
                stop["reason"] = (stop.get("reason") or "") + f"（已追加 {rounds} 轮，达到上限后结束）"
                break
            rounds += 1
            b.say("commander", f"继续：{stop.get('reason', '')}。追加精读 " + "，".join(f"{k2} {n} 篇（{EXTRA_FOCUS[f]}）" for k2, (n, f) in extra.items()))
            await _run_tasks_with_deadline([S.more[k2](n, rounds, f) for k2, (n, f) in extra.items()],
                                           S.run_deadline, S.fuse_grace_s, S.mark_run_fused)
        coverage["已追加深读轮数"] = rounds
        b.say("commander", f"结束调研：{stop.get('reason', '')}")

        b.spawn("reporter", "reporter", "报告撰写", parent="commander", info={"desc": "严格按已收录的有效引用生成中文调研报告，不新增事实"})
        b.msg("commander", "reporter", "dispatch", f"撰写报告：{len(S.issued)} 篇有效引用")
        b.status("reporter", "working", "撰写中文报告")
        try:
            txt = await write_report_text(S.llm, {"title": "；".join(p.get("title") or p["short"] for p in S.papers if not p.get("error")),
                                                   "short": "、".join(p["short"] for p in S.papers if not p.get("error"))}, S.issued) \
                if S.issued else {"items": {}, "summary": "本次核查范围内未收录有效引用。"}
        except RuntimeError as e:
            A.llm_failed(b, "reporter", e, scope="run")
            txt = {"items": {}, "summary": "报告撰写调用失败，以下仅列出引用明细表。"}
        if isinstance(txt, dict) and txt.get("_style"):
            b.notes["style_check"] = txt["_style"]
        for e in S.issued:
            e["text_zh"] = txt.get("items", {}).get(e["eid"], "")
        rd = S.run_dir
        (rd / "evidence.json").write_text(json.dumps(S.issued, ensure_ascii=False, indent=1), encoding="utf-8")
        with open(rd / "evidence.csv", "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["条目编号", "代表作", "引用类型", "引用论文", "年份", "期刊/会议", "章节", "段落序号", "原文摘录", "知名学者头衔", "独立性", "所读版本", "链接", "判定理由"])
            for e in S.issued:
                w.writerow([e["eid"], e["target"], e["label_zh"], e["title"], e["year"], e["venue"], e["section"], e["para"], e["quote"],
                            "；".join(f"{p['name']}：{'、'.join(t['title'] + str(t['year'] or '') for t in p['titles'])}（{p['role']}）" for p in e["prestige"]),
                            e["non_independent"] or "独立", e["version"], e["url"], e["rationale"]])
        filt = [{"target": d.get("target"), "title": d["title"], "label": d.get("final_label") or d["finding"]["label"],
                 "year": d.get("year"), "venue": d.get("venue"), "quote": d["finding"].get("quote"),
                 "rationale": d["finding"].get("rationale"), "section": (d.get("location") or {}).get("section"),
                 "no_fulltext": d["finding"].get("no_fulltext", False), "authors_detail": d.get("authors_detail") or []} for d in S.filtered]
        (rd / "coverage.json").write_text(json.dumps({"coverage": coverage, "papers": S.papers, "stop": stop, "notes": b.notes,
                                                      "filtered": filt, "uncertain": [u["title"] for u in S.uncertain],
                                                      "human": S.human.log, "ledger": S.ledger.total, "ledger_by_role": S.ledger.by_role,
                                                      "teacher": teacher, "instruction": S.instruction, "search": bool(S.search_key),
                                                      "uncertain_detail": [{"title": u["title"], "target": u.get("target")} for u in S.uncertain]},
                                                     ensure_ascii=False, indent=1), encoding="utf-8")
        await asyncio.to_thread(render_report, rd)
        b.status("reporter", "done", "report.html 已生成")
        b.write("reporter", "report", "中文报告与引用明细表已生成")
        S.gw.finish()
        if S.verifier and S.verifier.cache:
            b.status("verifier", "done", f"核查 {len(S.verifier.cache)} 人")
        else:
            b.status("verifier", "idle", "")
        n_red_cases = sum(1 for a in b.agents.values() if a.get("role") == "auditor_case")
        if n_red_cases:
            b.status("redteam", "done", f"已复核 {n_red_cases} 篇")
        n_eco_cases = sum(1 for a in b.agents.values() if a.get("role") == "eco_auditor_case")
        if n_eco_cases:
            b.status("eco_redteam", "done", f"已复核 {n_eco_cases} 项")
        b.status("commander", "done", "完成")
        b.emit("run_end", "commander", {"coverage": coverage, "ledger": S.ledger.total})
        _index_update({"run_id": run_id, "status": "done", "time": time.strftime("%Y-%m-%d %H:%M"),
                       "instruction": instruction or teacher["name"], "evidence": len(S.issued)})
        return {"run_id": run_id, "coverage": coverage, "cost_usd_list": round(S.ledger.total["list_cost"], 4)}
    except asyncio.CancelledError:  # 用户在对话里让总控停止
        rd = S.run_dir
        (rd / "evidence.json").write_text(json.dumps(S.issued, ensure_ascii=False, indent=1), encoding="utf-8")
        (rd / "coverage.json").write_text(json.dumps({"stopped_by_user": True, "papers": S.papers, "issued": len(S.issued),
                                                      "uncertain": [u["title"] for u in S.uncertain],
                                                      "filtered": len(S.filtered), "notes": b.notes, "human": S.human.log,
                                                      "ledger": S.ledger.total, "ledger_by_role": S.ledger.by_role},
                                                     ensure_ascii=False, indent=1), encoding="utf-8")
        for aid, a in list(b.agents.items()):
            if a["status"] in ("working", "thinking", "waiting"):
                b.status(aid, "idle", "已停止")
        b.decision_trace("commander", "停止", "用户要求停止", {"stop": True, "by": "user"})
        b.say("commander", f"已停止。截至停止时共收录有效引用 {len(S.issued)} 篇（已存 evidence.json），未生成报告。")
        b.emit("run_end", "commander", {"stopped": True, "coverage": {"签发证据": len(S.issued), "存疑": len(S.uncertain)},
                                        "ledger": S.ledger.total})
        _index_update({"run_id": run_id, "status": "stopped", "time": time.strftime("%Y-%m-%d %H:%M"),
                       "instruction": instruction or cfg.get("teacher", {}).get("name"), "evidence": len(S.issued)})
        raise
    except Exception as e:
        b.say("commander", f"运行出错，已停止：{e!r}"[:300])
        b.emit("run_end", "commander", {"error": repr(e)[:500]})
        _index_update({"run_id": run_id, "status": "failed", "time": time.strftime("%Y-%m-%d %H:%M"), "instruction": instruction})
        raise
    finally:
        await S.close()
        b.close()


def new_run_id(tag: str) -> str:
    return f"{tag}-{time.strftime('%m%d-%H%M%S')}"


if __name__ == "__main__":
    args = sys.argv[1:]
    resume_arg = None
    if "--resume" in args:
        i = args.index("--resume")
        resume_arg = args[i + 1]
        args = args[:i] + args[i + 2:]
    arg = args[0]
    if arg.endswith(".json"):
        cfg = DEFAULTS | json.loads(Path(arg).read_text(encoding="utf-8"))
        out = asyncio.run(run_session(cfg, None, new_run_id(cfg["run_name"]), interactive=False, resume_from=resume_arg))
    else:  # 命令行直接给一句指令：没有前端，拿不准时按默认值继续并记录
        out = asyncio.run(run_session(dict(DEFAULTS), arg, new_run_id("ask"), interactive=False, resume_from=resume_arg))
    print(json.dumps(out, ensure_ascii=False))
