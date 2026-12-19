"""中文调研报告（HTML）。

只读运行目录里已保存的数据（coverage.json、evidence.json、blackboard.json、config.json），不新增事实。
正文的叙述句全部由代码按数据生成；模型只写每条证据一句“施引论文做了什么”（见 writer.write_report_text，带文风检查）。
旧运行也能重新生成：python3 -m swarm.report runs/<run_id>（写到 report_v2.html，不覆盖原始 report.html）

结构：主要发现 → 知名学者的引用 → 各代表作的证据 → 未签发的深读结果 → 方法与范围 → 局限与未知 → 附录。
"""
from __future__ import annotations

import html
import json
import re
import sys
import unicodedata
from pathlib import Path

try:  # 文风复查用；writer 导入失败时附录不显示复查结果
    from .writer import style_hits, bad_numbers
except Exception:  # noqa
    style_hits = bad_numbers = None

_PLAIN_MEMBER_RE = re.compile(r"^(?:ieee|acm|ccf)\s+(?:senior\s+)?member\b|非\s*fellow|非\s*会士", re.I)
_CLEAN_TITLE_RE = re.compile(r"^(.+?): (.+?): (.+)$")
_SAFE_URL_RE = re.compile(r"^https?://", re.I)
_SLUG_RE = re.compile(r"\s+")
_NORM_PERSON_RE = re.compile(r"[^a-z\s]")
_VERSION_PDF_RE = re.compile(r"^PDF：(https?://\S+)$")

try:
    from .agents import is_plain_membership_title as _is_plain_member
except Exception:  # noqa
    def _is_plain_member(title: str) -> bool:
        return bool(_PLAIN_MEMBER_RE.search((title or "").strip()))

try:
    from .prestige import zh_pinyin_aliases as _zh_pinyin_aliases
except Exception:  # noqa
    def _zh_pinyin_aliases(name: str) -> list[str]:
        return []

LABELS = {"adoption": "直接采用", "extension": "扩展改进", "positive_eval": "正面评价", "data_reuse": "复用数据或资源",
          "baseline": "作为对比基准", "background": "背景提及", "negative": "指出局限", "unclear": "无法判断", "uncertain": "有分歧"}
ZH2KEY = {"直接采用其方法": "adoption", "在其基础上扩展改进": "extension", "明确正面评价": "positive_eval", "仅复用其数据/资源": "data_reuse",
          "作为对比基线": "baseline", "作为对比基准": "baseline", "背景性或并列提及": "background", "负面评价或指出局限": "negative",
          "证据不足、无法判断": "unclear", "信息不足，无法判断": "unclear"}
ORDER = ["adoption", "extension", "positive_eval", "data_reuse", "baseline", "background", "negative", "unclear", "uncertain"]
POSITIVE = {"adoption", "extension", "positive_eval", "data_reuse"}
CREDIT_KEYS = POSITIVE | {"baseline"}
OK_VERDICTS = {"confirmed", "likely", "web"}
COLORS = {"adoption": "#0066cc", "extension": "#4a90d9", "positive_eval": "#7fb2e5", "data_reuse": "#8e7cc3",
          "baseline": "#2a9d8f", "background": "#c7c7cc", "negative": "#d98a6a", "unclear": "#e5e5ea", "uncertain": "#e3b341"}
AUDIT_ZH = {"pass": "通过", "downgrade": "下调级别", "reject": "未通过", "need_more": "需补充原文"}
FUSE_KIND = {"steps": "轮数上限", "wallclock": "运行时间上限", "repeat": "防重复保护", "cap": "次数上限", "timeout": "超时"}
ROLE_ZH = {"analyst": "论文精读", "auditor": "独立复核", "triage": "快速初筛", "verifier": "头衔核查",
           "commander": "总控", "commander-chat": "对话助手", "disambiguator": "身份核对",
           "reporter": "报告撰写", "eco_analyst": "开源核查", "eco_auditor": "开源复核"}


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


_SYS_PLAIN = (
    ("分诊初判为正向（必读）", "初筛看好（直接精读）"),
    ("分诊优先级", "初筛评分"),
    ("；分诊=", "；初筛="),
    ("大牛保底", "知名学者优先"),
    ("Commander 追加深读", "总控追加精读"),
    ("墙钟保险", "时长上限"),
    ("（红队提出上调，按规则不予上调）", "（复核员提出上调，按规则不予上调）"),
    ("（生态红队提出上调，按规则不予上调）", "（开源复核员提出上调，按规则不予上调）"),
    ("（审计给的原文依据未能逐字核对）", "（复核附上的原文依据未能逐字对上）"),
    ("（审计未给原文依据）", "（复核未附原文依据）"),
    ("（生态审计依据未能逐字核对）", "（开源复核依据未能逐字对上）"),
    ("（生态审计未给原文依据）", "（开源复核未附原文依据）"),
    ("核验 ", "核查 "),
    ("消歧不确定", "存在多位同名学者"),
    ("消歧模型调用失败", "核对同名学者时模型调用失败"),
    ("规则兜底", "备选规则"),
)


def _plain_sys(s) -> str:
    t = str(s or "")
    for a, b in _SYS_PLAIN:
        t = t.replace(a, b)
    return t


def _key(x: str | None) -> str:
    """标签统一成英文键：接受英文键或系统原来的中文全称。"""
    x = x or "unclear"
    return x if x in LABELS else ZH2KEY.get(x, x)


def _lab(x: str | None) -> str:
    return LABELS.get(_key(x), x or "")


def _num(n) -> str:
    return "—" if n is None else (f"{n:,}" if isinstance(n, int) else str(n))


def _clean_title(t: str | None) -> str:
    """修正元数据里偶见的标题重复（如“G3R: A … Text-to-: A … Text-to-SQL Generation”），只改显示。"""
    t = (t or "").strip()
    if ":" in t:
        m = _CLEAN_TITLE_RE.match(t)
        if m and m.group(3).startswith(m.group(2).rstrip("- ").strip()):
            return f"{m.group(1)}: {m.group(3)}"
    return t


def _short_title(t: str | None) -> str:
    t = _clean_title(t)
    head = t.split(":")[0].strip()
    if ":" in t and 1 <= len(head) <= 28 and len(head.split()) <= 4:
        return head
    words = t.split()
    return " ".join(words[:4]) + ("…" if len(words) > 4 else "")


def _safe_url(u: str | None) -> str:
    s = str(u or "").strip()
    return s if _SAFE_URL_RE.match(s) else ""


def _slug(s: str | None) -> str:
    return _SLUG_RE.sub("-", str(s or "").strip())


def _pct(a, b) -> str:
    return f"{100 * a / b:.1f}%" if b else "—"


CSS = """
:root{--fg:#1d1d1f;--fg2:#424245;--mute:#6e6e73;--line:#e5e5ea;--line2:#d2d2d7;--bg:#fbfbfd;--card:#fff;--blue:#0066cc;--soft:#f5f5f7;--gold:#9a6b00;--goldbg:#fdf9ee;--goldline:#ecd9a8}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.7 -apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Helvetica Neue",sans-serif;-webkit-font-smoothing:antialiased}
main{max-width:920px;margin:0 auto;padding:56px 28px 120px}
nav{position:sticky;top:0;z-index:5;background:rgba(251,251,253,.86);backdrop-filter:saturate(180%) blur(18px);-webkit-backdrop-filter:saturate(180%) blur(18px);border-bottom:1px solid var(--line)}
nav div{max-width:920px;margin:0 auto;padding:10px 28px;display:flex;gap:18px;flex-wrap:wrap;font-size:13px}
nav a{color:var(--fg2)}nav a:hover{color:var(--blue)}
.eyebrow{font-size:13px;color:var(--mute);margin:0 0 6px}
h1{font:600 40px/1.15 -apple-system,"SF Pro Display","PingFang SC",sans-serif;letter-spacing:-.02em;margin:0 0 8px}
h2{font:600 26px/1.3 -apple-system,"SF Pro Display","PingFang SC",sans-serif;letter-spacing:-.01em;margin:72px 0 14px;scroll-margin-top:60px}
h3{font:600 19px/1.35 -apple-system,"SF Pro Display","PingFang SC",sans-serif;margin:40px 0 6px;scroll-margin-top:60px}
h4{font-size:15px;font-weight:600;margin:24px 0 6px}
p{margin:8px 0}.lede{color:var(--mute);font-size:17px;margin:0 0 6px}.meta{color:var(--mute);font-size:13px;margin:0 0 28px}
a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}
.small{font-size:13px;color:var(--mute)}.mono{font-family:"SF Mono",Menlo,monospace}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:1px;background:var(--line);border:1px solid var(--line);border-radius:14px;overflow:hidden;margin:18px 0}
.stats div{background:var(--card);padding:14px 16px}.stats b{display:block;font-size:24px;font-weight:600;letter-spacing:-.01em}.stats span{color:var(--mute);font-size:12px}
.find{list-style:none;padding:0;margin:14px 0}.find li{padding:12px 0;border-bottom:1px solid var(--line)}.find li:last-child{border-bottom:0}
.find b{font-weight:600}
.pill{display:inline-block;font-size:12px;line-height:20px;padding:0 9px;border-radius:999px;border:1px solid var(--line2);color:var(--fg2);white-space:nowrap}
.pill.k-adoption,.pill.k-extension,.pill.k-positive_eval{border-color:#b7d3f2;color:var(--blue);background:#f2f7fd}
.pill.k-data_reuse{border-color:#d8d0ee;color:#5a4a9c;background:#f7f5fc}
.pill.k-baseline{border-color:#b2dfd9;color:#1f7a6f;background:#f0faf8}
.pill.star{border-color:var(--goldline);color:var(--gold);background:var(--goldbg)}
table{width:100%;border-collapse:collapse;font-size:14px;margin:10px 0}
th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}
td:not(.num),.ev .t,.ev .what,.ev .au,.ev .st,blockquote,.sch li,.find li,.small{overflow-wrap:anywhere;word-break:break-word}
th{color:var(--mute);font-weight:500;font-size:12px;white-space:nowrap}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.ev{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:20px 22px;margin:14px 0;scroll-margin-top:60px}
.ev .hd{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px}
.ev .eid{font-weight:600;font-size:13px;color:var(--mute)}
.ev .t{font-size:16px;font-weight:600;line-height:1.45;margin:2px 0}
.ev .what{margin:12px 0 0;color:var(--fg);font-size:15.5px}
.ev .au{font-size:13px;color:var(--fg2);margin:4px 0 0}.ev .au b{color:var(--gold);font-weight:600}
.ev .st{font-size:13px;color:var(--fg2);margin:8px 0 0;padding:8px 12px;border-radius:10px;background:var(--goldbg);border:1px solid var(--goldline)}.ev .st b{color:var(--gold);font-weight:600}
.ev .fb{font-size:12.5px;color:var(--mute);margin:2px 0 0}
blockquote{margin:12px 0 10px;padding:10px 14px;border-left:3px solid var(--line2);background:var(--soft);border-radius:0 10px 10px 0;font:13.5px/1.6 "SF Mono",Menlo,monospace;color:var(--fg2)}
.ev .ft{font-size:12.5px;color:var(--mute);display:flex;gap:6px 16px;flex-wrap:wrap}
.ev details{margin:12px 0 0;border-radius:10px}.ev details>summary{padding:8px 12px;font-size:13px;color:var(--fg2)}.ev details>div{font-size:13.5px}
details{border:1px solid var(--line);border-radius:12px;background:var(--card);margin:10px 0}
details>summary{cursor:pointer;padding:12px 16px;font-weight:500;list-style:none}details>summary::-webkit-details-marker{display:none}
details>summary:before{content:"›";display:inline-block;width:14px;color:var(--mute);transition:transform .2s}details[open]>summary:before{transform:rotate(90deg)}
details>div{padding:0 16px 12px;overflow-x:auto}
.bars{display:grid;grid-template-columns:84px 1fr;gap:4px 12px;align-items:center;margin:10px 0 4px;font-size:12px;color:var(--mute)}
.bar{display:flex;height:8px;border-radius:4px;overflow:hidden;background:var(--soft)}
.bar i{display:block;height:100%}
.legend{display:flex;gap:12px;flex-wrap:wrap;font-size:12px;color:var(--mute);margin:4px 0 0}.legend i{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:4px}
ul.plain{padding-left:18px;margin:8px 0}ul.plain li{margin:4px 0}
.sch{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px 20px;margin:12px 0}
.sch.gold{border-color:var(--goldline);background:linear-gradient(180deg,var(--goldbg),var(--card) 60%)}
.sch .nm{font-size:17px;font-weight:600;margin-right:8px}.sch .sub{font-size:13px;color:var(--fg2);margin:4px 0 8px}
.sch ul{margin:6px 0 0;padding-left:18px;font-size:14px}.sch li{margin:3px 0}
.note{font-size:13px;color:var(--mute);border-top:1px solid var(--line);margin-top:28px;padding-top:12px}
.dec-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px;margin:12px 0 8px}
.dec-card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:13px 16px}
.dec-card b{display:block;font-size:13.5px;color:var(--fg);margin-bottom:4px}
.dec-card p{margin:0;font-size:13px;color:var(--fg2);line-height:1.55}
.ev-toolbar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:12px 0 10px;padding:10px 12px;border:1px solid var(--line);border-radius:12px;background:var(--card)}
.ev-fbtn{border:1px solid var(--line2);background:#fff;color:var(--fg2);border-radius:999px;padding:4px 11px;font-size:12px;cursor:pointer}
.ev-fbtn:hover{border-color:#9a9aa4;color:var(--fg)}
.ev-fbtn.on{background:#f2f8ff;border-color:#8cc0f8;color:#0066cc;font-weight:500}
.ev-q{margin-left:auto;min-width:170px;height:28px;padding:0 10px;border:1px solid var(--line2);border-radius:8px;font-size:12.5px}
.ev-hidden{display:none!important}
.ev-empty{color:var(--mute);font-size:13px;padding:10px 4px;display:none}
@media print{nav,.ev-toolbar{display:none}details{border:0}details>div{display:block}}
"""


# ------------------------------------------------------------------ 数据

def _read(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _role(i: int, n: int) -> str:
    return "唯一作者" if n == 1 else ("第一作者" if i == 0 else ("末位作者" if i == n - 1 else f"第 {i + 1} 作者"))


def _detail_from_cache(names: list[str], by_name: dict, star: dict) -> list[dict]:
    """旧运行没有 authors_detail：用黑板里的核验记录补出 h 指数、被引与头衔（按姓名匹配，只取核验通过的头衔）。"""
    det = []
    for i, n in enumerate(names):
        r = by_name.get(n) or {}
        pre = r.get("pre") or {}
        pr = star.get(n)
        titles = (pr or {}).get("titles") or (r.get("titles") if r.get("verdict") in OK_VERDICTS else []) or []
        det.append({"name": n, "role": _role(i, len(names)), "h": pre.get("h"), "cites": pre.get("cites"),
                    "affiliation": "；".join((pre.get("affiliations") or [])[:2]) or None, "titles": titles,
                    "verdict": (pr or {}).get("verdict") or (r.get("verdict") if titles else None), "checked": bool(r)})
    return det


def load(run_dir: Path) -> dict:
    cov = _read(run_dir / "coverage.json", {})
    ev = _read(run_dir / "evidence.json", [])
    bb = _read(run_dir / "blackboard.json", {})
    cfg = _read(run_dir / "config.json", {})
    notes = {**(bb.get("notes") or {}), **(cov.get("notes") or {})}
    persons = bb.get("persons") or {}
    by_name: dict = {}
    for p in persons.values():
        if p.get("name") not in by_name or (p.get("titles") and not by_name[p["name"]].get("titles")):
            by_name[p.get("name")] = p
    drafts = bb.get("drafts") or {}
    drafts = list(drafts.values()) if isinstance(drafts, dict) else list(drafts)
    draft_by_title = {d.get("title"): d for d in drafts}
    for e in ev:
        if not e.get("authors_detail"):
            e["authors_detail"] = _detail_from_cache(e.get("authors") or [], by_name, {p["name"]: p for p in e.get("prestige") or []})
    filtered = cov.get("filtered") or []
    for f in filtered:
        if not f.get("authors_detail"):
            names = (draft_by_title.get(f.get("title")) or {}).get("authors") or []
            f["authors_detail"] = _detail_from_cache(names, by_name, {})
        f.setdefault("year", (draft_by_title.get(f.get("title")) or {}).get("year"))
    started = None
    try:
        with open(run_dir / "events.jsonl", encoding="utf-8") as fh:
            started = (json.loads(fh.readline()) or {}).get("ts")
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        pass
    agents = bb.get("agents") or {}
    agents = list(agents.values()) if isinstance(agents, dict) else list(agents)
    style_info = (cov.get("_style") or cov.get("style") or notes.get("style_check")
                  or notes.get("_style") or notes.get("style") or notes.get("writer_style"))
    n_eco_from_papers = sum(int(((p.get("ecosystem") or {}).get("eco_auditors") or 0)) for p in (cov.get("papers") or []))
    ev_by_target: dict[str, list] = {}
    for e in ev:
        ev_by_target.setdefault(e.get("target"), []).append(e)
    filtered_by_target: dict[str, list] = {}
    for f in filtered:
        filtered_by_target.setdefault(f.get("target"), []).append(f)
    return {"run_dir": run_dir, "run_id": run_dir.name, "cov": cov, "ev": ev, "bb": bb, "cfg": cfg, "notes": notes,
            "ev_by_target": ev_by_target, "filtered_by_target": filtered_by_target,
            "persons": persons, "papers": cov.get("papers") or [], "filtered": filtered, "stop": cov.get("stop") or {},
            "human": cov.get("human") or [], "ledger": cov.get("ledger") or {}, "by_role": cov.get("ledger_by_role") or {},
            "teacher": cov.get("teacher") or cfg.get("teacher") or {}, "instruction": cov.get("instruction"),
            "uncertain": cov.get("uncertain") or [], "uncertain_detail": cov.get("uncertain_detail"),
            "search_on": cov.get("search"), "fuses": notes.get("fuses") or [], "web": notes.get("web_search") or [],
            "web_fetch_stats": notes.get("web_fetch_stats") or {}, "eco_web": notes.get("eco_web_search") or [],
            "style": style_info if isinstance(style_info, dict) else None,
            "started": started, "n_auditors": sum(1 for a in agents if a.get("role") == "auditor_case"),
            "n_eco_auditors": max(sum(1 for a in agents if a.get("role") == "eco_auditor_case"), n_eco_from_papers)}


def _norm_person_en(name: str) -> str:
    if not name:
        return ""
    s = name if name.isascii() else unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return " ".join(_NORM_PERSON_RE.sub(" ", s.lower()).split())


def _person_merge_key(name: str) -> str:
    toks = _norm_person_en(name).split()
    if len(toks) < 2:
        return _norm_person_en(name) or (name or "").strip().lower()
    return f"{toks[0][0]}|{toks[-1]}"


def _clean_titles(titles: list) -> list[dict]:
    out = []
    for t in titles or []:
        if not isinstance(t, dict):
            continue
        tn = (t.get("title") or "").strip()
        if not tn or _is_plain_member(tn):
            continue
        out.append(t)
    return out


def _scholars(D) -> list[dict]:
    """核实头衔的学者，按人合并姓名变体（如 Helen Meng / Helen M. Meng、O. Pietquin / Olivier Pietquin），排除目标老师本人与普通学会会员。"""
    cached = D.get("_scholars")
    if cached is not None:
        return cached
    people: list[dict] = []
    by_mk: dict[str, list[dict]] = {}
    rank = {"confirmed": 0, "likely": 1, "web": 2}
    t_obj = D.get("teacher") or {}
    t_raw = [t_obj.get("name"), *(t_obj.get("aliases") or [])]
    if t_obj.get("name"):
        t_raw.extend(_zh_pinyin_aliases(t_obj["name"]))
    teacher_norms = {_norm_person_en(x) for x in t_raw if x} - {""}
    for kind, rows in (("ev", D["ev"]), ("filtered", D["filtered"])):
        for x in rows:
            pkey = (kind, x.get("eid") if kind == "ev" else (x.get("target"), x.get("title")))
            for a in x.get("authors_detail") or []:
                nm = (a.get("name") or "").strip()
                if not nm:
                    continue
                anorm = _norm_person_en(nm)
                if anorm and anorm in teacher_norms:
                    continue
                valid_ts = _clean_titles(a.get("titles") or [])
                if not valid_ts:
                    continue
                mk = _person_merge_key(nm)
                cur_tset = {(t.get("title") or "").lower() for t in valid_ts}
                cur_toks = anorm.split()
                p = None
                for cand in by_mk.get(mk, []):
                    prev_tset = {(t.get("title") or "").lower() for t in cand["titles"]}
                    p_toks = _norm_person_en(cand["name"]).split()
                    same_full = anorm == _norm_person_en(cand["name"])
                    share_t = bool(cur_tset & prev_tset)
                    name_compat = bool(cur_toks and p_toks and (len(cur_toks[0]) == 1 or len(p_toks[0]) == 1 or cur_toks[0] == p_toks[0]))
                    if same_full or (name_compat and (share_t or len(cur_toks[0]) == 1 or len(p_toks[0]) == 1)):
                        p = cand
                        break
                if p is None:
                    p = {"name": nm, "titles": [], "verdict": a.get("verdict"),
                         "h": a.get("h"), "cites": a.get("cites"), "affiliation": a.get("affiliation"),
                         "papers": [], "_seen_papers": set(), "_seen_titles": set()}
                    people.append(p)
                    by_mk.setdefault(mk, []).append(p)
                elif len(nm) > len(p["name"]):
                    p["name"] = nm
                for t in valid_ts:
                    tk = ((t.get("title") or "").lower(), t.get("year"))
                    if tk not in p["_seen_titles"]:
                        p["_seen_titles"].add(tk)
                        p["titles"].append(t)
                if rank.get(a.get("verdict"), 3) < rank.get(p.get("verdict"), 3):
                    p["verdict"] = a.get("verdict")
                if (a.get("h") or 0) > (p.get("h") or 0):
                    p["h"] = a.get("h")
                if (a.get("cites") or 0) > (p.get("cites") or 0):
                    p["cites"] = a.get("cites")
                p["affiliation"] = p["affiliation"] or a.get("affiliation")
                if pkey not in p["_seen_papers"]:
                    p["_seen_papers"].add(pkey)
                    p["papers"].append({"kind": kind, "role": a.get("role"), "x": x})
    out = [p for p in people if p["titles"]]
    out.sort(key=lambda p: (all(q["kind"] != "ev" for q in p["papers"]), rank.get(p.get("verdict"), 3), -(p.get("h") or 0)))
    D["_scholars"] = out
    return out


def _final_dist(D, short: str, single: bool) -> dict:
    """红队审计后的结论分布：签发证据 + 未签发的深读结果 + 存疑。"""
    d: dict[str, int] = {}
    for e in D["ev_by_target"].get(short, ()):
        k = _key(e["label"])
        d[k] = d.get(k, 0) + 1
    for f in D["filtered_by_target"].get(short, ()):
        k = _key(f.get("label"))
        d[k] = d.get(k, 0) + 1
    if D["uncertain_detail"] is not None:
        n_unc = sum(1 for u in D["uncertain_detail"] if u.get("target") == short)
    else:
        n_unc = len(D["uncertain"]) if single else 0
    if n_unc:
        d["uncertain"] = n_unc
    return d


# ------------------------------------------------------------------ 小部件

def _titles_txt(titles: list[dict], link: bool = True) -> str:
    out = []
    for t in titles or []:
        if not isinstance(t, dict):
            continue
        raw = f"{t.get('title') or ''} {t.get('year') or ''}".strip()
        if not raw:
            continue
        s = esc(raw)
        src = _safe_url(t.get("source")) if link else ""
        if src:
            s = f'<a href="{esc(src)}" target="_blank">{s}</a>'
        out.append(s)
    return "、".join(out)


def _verdict_txt(v: str | None) -> str:
    return {"confirmed": "官方名单核实", "likely": "官方名单同名，结合论文署名与方向判断大概率是同一人",
            "web": "网页搜索与主页核实（不在内置名单内）"}.get(v or "", "")


def _aff_txt(p: dict) -> str:
    if p.get("affiliation"):
        return esc(p["affiliation"])
    lst = next((t.get("affiliation") for t in p.get("titles") or [] if isinstance(t, dict) and t.get("affiliation")), None)
    return f"{esc(lst)}（名单所列）" if lst else "档案未列单位"


def _dist_bar(dist: dict) -> str:
    total = sum(dist.values()) or 1
    return '<div class="bar">' + "".join(
        f'<i style="width:{100 * dist[k] / total:.2f}%;background:{COLORS.get(k, "#ddd")}" title="{esc(LABELS.get(k, k))} {dist[k]}"></i>'
        for k in ORDER if dist.get(k)) + "</div>"


def _legend(*dists: dict) -> str:
    keys = [k for k in ORDER if any(d.get(k) for d in dists)]
    return '<div class="legend">' + "".join(f'<span><i style="background:{COLORS[k]}"></i>{LABELS[k]}</span>' for k in keys) + "</div>"


def _dist_txt(dist: dict) -> str:
    return "、".join(f"{LABELS.get(k, k)} {dist[k]}" for k in ORDER if dist.get(k))


def _version_txt(v: str | None) -> str:
    """“PDF：https://…” 显示成带链接的“PDF”，其余原样。"""
    v = str(v or "")
    m = _VERSION_PDF_RE.match(v)
    if m and _safe_url(m.group(1)):
        return f'<a href="{esc(m.group(1))}" target="_blank">PDF</a>'
    return esc(v) or "—"


# ------------------------------------------------------------------ 各部分

def _scope_new(p) -> bool:
    """2026-12-17 起的运行：拿不到全文（及后续定位不到引用）的施引论文不在分析范围（只计数）。旧运行没有这个字段，沿用旧写法。"""
    return p.get("out_of_scope_no_fulltext") is not None


def _has_baseline_credit(D) -> bool:
    """2026-12-17 D3 起的运行：对比基线计入 credit 且单独归类为“作为对比基准”。"""
    return any(p.get("baseline_as_credit") for p in D["papers"]) or any(_key(e.get("label")) == "baseline" for e in D["ev"])


def _issuable_keys(D) -> set[str]:
    return CREDIT_KEYS if _has_baseline_credit(D) else POSITIVE


def _scope_line(p) -> str:
    pool, ft, oos = p.get("pool") or 0, p.get("readable") or 0, p.get("out_of_scope_no_fulltext") or 0
    ns = p.get("out_of_scope_no_source") or 0
    df = p.get("out_of_scope_download_failed") or 0
    if p.get("out_of_scope_not_located") is not None:
        nl = p.get("out_of_scope_not_located") or 0
        return (f"排除自引后的 {_num(pool)} 篇引用论文里，进入初筛 {_num(ft)} 篇（{_pct(ft, pool)}）；"
                f"不在分析范围共 {_num(oos)} 篇（没有全文来源 {_num(ns)} 篇、下载失败 {_num(df)} 篇、"
                f"取到全文但正文中定位不到引用 {_num(nl)} 篇），没有进行初筛和精读。")
    return (f"排除自引后的 {_num(pool)} 篇引用论文里，取到全文 {_num(ft)} 篇（{_pct(ft, pool)}）；"
            f"拿不到全文的 {_num(oos)} 篇（没有全文来源 {_num(ns)} 篇、下载失败 "
            f"{_num(df)} 篇）不在分析范围，没有进行初筛和精读。")


def _findings(D) -> str:
    """开头的“主要发现”：逐篇代表作一句，再一句知名学者，全部由代码按数据生成。"""
    items = []
    single = len(D["papers"]) == 1
    base_credit = _has_baseline_credit(D)
    iss_keys = _issuable_keys(D)
    for p in D["papers"]:
        if p.get("error"):
            items.append(f"<li><b>{esc(p.get('short'))}</b>　没有完成：{esc(p['error'])}</li>")
            continue
        evs = D["ev_by_target"].get(p["short"], [])
        pos_evs = [e for e in evs if _key(e.get("label")) in POSITIVE]
        base_evs = [e for e in evs if _key(e.get("label")) == "baseline"]
        groups: dict[str, list] = {}
        for e in pos_evs:
            groups.setdefault(_key(e.get("label")), []).append(e)
        def _sample_links(rows, limit=4):
            ordered = sorted(rows, key=lambda e: (0 if any(_clean_titles(a.get("titles") or []) for a in (e.get("authors_detail") or [])) else 1, 1 if e.get("non_independent") else 0))
            links = "、".join(f'<a href="#{esc(e["eid"])}">{esc(_short_title(e.get("title")))}</a>' for e in ordered[:limit])
            return f"{links} 等" if len(ordered) > limit else links

        parts = [f"{LABELS.get(k, k)} {len(groups[k])} 篇（{_sample_links(groups[k])}）"
                 for k in ORDER if k in groups]
        base_part = (f"作为对比基准 {len(base_evs)} 篇（{_sample_links(base_evs)}）"
                     if base_evs else "")
        fd = _final_dist(D, p["short"], single)
        head = (f"取到全文可分析的 {_num(p.get('readable'))} 篇引用论文（共 {_num(p.get('pool'))} 篇）中，" if _scope_new(p) else "")
        if evs:
            rate = (f"（占可分析的 {_pct(len(evs), p.get('readable') or 0)}，占全部引用的 {_pct(len(evs), p.get('pool') or 0)}）"
                    if _scope_new(p) else "")
            if base_evs and pos_evs:
                line = (head + f"精读 {_num(p.get('deep_read'))} 篇，收录 {len(evs)} 篇有效引用{rate}："
                        + f"实质性正向引用 {len(pos_evs)} 篇（" + "，".join(parts) + f"）；另{base_part}。")
            elif base_evs:
                line = head + f"精读 {_num(p.get('deep_read'))} 篇，无实质性正向引用，另收录{base_part}{rate}。"
            else:
                line = head + f"精读 {_num(p.get('deep_read'))} 篇，收录 {len(evs)} 篇有效引用{rate}：" + "，".join(parts) + "。"
        else:
            line = head + f"精读 {_num(p.get('deep_read'))} 篇，未收录有效引用。"
            other = max(((k, v) for k, v in fd.items() if k not in iss_keys), key=lambda x: x[1], default=None)
            if other:
                line += f"精读结论最多的是{LABELS.get(other[0], other[0])}（{other[1]} 篇）。"
        star = [e for e in evs if not e.get("non_independent") and any(_clean_titles(a.get("titles") or []) for a in e.get("authors_detail") or [])]
        if star:
            line += f"其中 {len(star)} 篇的作者里有核实头衔的学者。"
        items.append(f"<li><b>{esc(p['short'])}</b>　{line}</li>")
    sch = _scholars(D)
    s_ev = [p for p in sch if any(q["kind"] == "ev" for q in p["papers"])]
    s_ft = [p for p in sch if p not in s_ev]

    def names(ps):
        out = []
        for p in ps:
            ts = list(dict.fromkeys(str(t.get("title")) for t in p.get("titles") or [] if isinstance(t, dict) and t.get("title")))
            t_txt = f"（{esc('、'.join(ts[:2]))}）" if ts else ""
            out.append(f"{esc(p['name'])}{t_txt}")
        return "、".join(out)
    if sch:
        t = f"已收录的引用论文里有 {len(s_ev)} 位：{names(s_ev)}。" if s_ev else "已收录的引用论文作者里没有核实头衔的学者。"
        if s_ft:
            t += f"已精读但未收录的论文里有 {len(s_ft)} 位：{names(s_ft)}。"
        items.append(f'<li><b>知名学者</b>　{t}<a href="#people">详情</a></li>')
    else:
        items.append("<li><b>知名学者</b>　精读论文的作者里没有核实到头衔的学者。</li>")
    return '<ul class="find">' + "".join(items) + "</ul>"


def _paper_line(x: dict, kind: str, role: str | None) -> str:
    yr = f"（{esc(x.get('year'))}）" if x.get("year") else ""
    rl = f"，{esc(role)}" if role else ""
    if kind == "ev":
        what = x.get("text_zh") or ""
        eid = esc(x.get("eid"))
        return (f'<li><a href="#{eid}">{eid}</a> {esc(_short_title(x.get("title")))}{yr}{rl}。'
                f'引用 {esc(x.get("target"))}：<b>{esc(_lab(x.get("label")))}</b>。{esc(what)}</li>')
    return (f'<li>{esc(_short_title(x.get("title")))}{yr}{rl}。'
            f'引用 {esc(x.get("target"))}：{esc(_lab(x.get("label")))}，未收录。</li>')


def _sch_card(p: dict, gold: bool) -> str:
    tl = "".join(f'<span class="pill star">{_titles_txt([t])}</span> ' for t in p["titles"] if isinstance(t, dict) and t.get("title"))
    sub = "　·　".join(x for x in (_aff_txt(p), f"h 指数 {_num(p.get('h'))}", f"被引 {_num(p.get('cites'))}", esc(_verdict_txt(p.get("verdict")))) if x)
    papers = "".join(_paper_line(q["x"], q["kind"], q["role"]) for q in sorted(p["papers"], key=lambda q: q["kind"] != "ev"))
    return f"""<div class="sch{' gold' if gold else ''}"><span class="nm">{esc(p['name'])}</span>{tl}
<div class="sub">{sub}</div><ul>{papers}</ul></div>"""


def _people(D) -> str:
    """展示引用论文里的知名学者：核实头衔的学者在前，其次是已收录引用论文里的高被引作者。"""
    sch = _scholars(D)
    s_ev = [p for p in sch if any(q["kind"] == "ev" for q in p["papers"])]
    s_ft = [p for p in sch if p not in s_ev]
    th = (D["cfg"].get("prestige_thresholds") or {})
    h_th, c_th = th.get("h_index", 50), th.get("citations", 10000)
    hi, seen = [], set()
    for e in D["ev"]:
        for a in e.get("authors_detail") or []:
            if not a.get("titles") and a.get("name") and ((a.get("h") or 0) >= h_th or (a.get("cites") or 0) >= c_th) and (a["name"], e["eid"]) not in seen:
                seen.add((a["name"], e["eid"]))
                hi.append((a, e))
    if not sch and not hi:
        return "<p>本次精读论文的作者里没有核实到头衔的学者。</p>"
    out = []
    if sch:
        out.append('<p class="small">头衔属于引用论文作者团队里的对应学者。下面只说明其署名的论文怎样引用了代表作，不代表学者本人对代表作的评价。'
                   '头衔来源可点开核对；标注“名单所列”的单位取自头衔名单，不一定是现单位。</p>')
    if s_ev:
        out.append("<h4>已收录引用论文里的头衔学者</h4>" + "".join(_sch_card(p, True) for p in s_ev))
    else:
        out.append("<p>已收录的引用论文作者里没有核实头衔的学者。</p>")
    if s_ft:
        ft_desc = ("这些论文精读后判为背景提及、指出局限或无法判断，未收录。"
                   if _has_baseline_credit(D) else "这些论文精读后判为基线、背景、指出局限或无法判断，未收录。")
        out.append(f"<h4>已精读但未收录论文里的头衔学者</h4><p class=\"small\">{ft_desc}</p>"
                   + "".join(_sch_card(p, False) for p in s_ft))
    if hi:
        rows = []
        for a, e in sorted(hi, key=lambda x: -(x[0].get("h") or 0)):
            eid = esc(e.get("eid"))
            meta = "；".join(x for x in (esc(a.get("role")), esc(_lab(e.get("label")))) if x)
            rows.append(f"""<tr><td>{esc(a['name'])}<div class="small">{esc(a.get('affiliation') or '档案未列单位')}</div></td>
<td class="num">{_num(a.get('h'))}</td><td class="num">{_num(a.get('cites'))}</td>
<td><a href="#{eid}">{eid}</a> {esc(_short_title(e.get('title')))}<div class="small">{meta}</div></td></tr>""")
        out.append(f"""<h4>已收录引用论文里的高被引作者</h4><p class="small">h 指数 ≥ {h_th} 或被引 ≥ {_num(c_th)}、但没有核实到头衔的作者（与知名学者优先精读的门槛相同）。
数字取自 Semantic Scholar 或 OpenAlex 作者档案，档案可能合并了同名者。</p>
<table><tr><th>作者</th><th class="num">h 指数</th><th class="num">被引</th><th>引用论文与用法</th></tr>{"".join(rows)}</table>""")
    return "".join(out)


def _ev_card(e) -> str:
    det = e.get("authors_detail") or [{"name": n} for n in (e.get("authors") or [])]
    names = []
    for a in det[:12]:
        if a.get("titles"):
            rl = f"（{esc(a['role'])}）" if a.get("role") else ""
            names.append(f"<b>{esc(a['name'])}</b>{rl}")
        else:
            names.append(esc(a.get("name")))
    more = f" 等 {len(det)} 人" if len(det) > 12 else ""
    stars = [(a, ct) for a in det if (ct := _clean_titles(a.get("titles") or []))]
    star_pills = "".join(
        f'<span class="pill star">{esc(a["name"])} · {esc((ct[0] or {}).get("title"))}</span>'
        for a, ct in stars)
    star_lines = []
    for a, ct in stars:
        info = [x for x in (esc(a.get("role")) if a.get("role") else "", _aff_txt(a),
                            f"h 指数 {_num(a.get('h'))}" if a.get("h") is not None else "") if x]
        t_html = _titles_txt(ct)
        star_lines.append(f"<b>{esc(a['name'])}</b>" + (f"（{'，'.join(info)}）" if info else "") + (f"：{t_html}" if t_html else ""))
    star_box = (f'<div class="st">作者团队中的头衔学者：{"；".join(star_lines)}。'
                '<span class="small">（头衔属于作者团队成员，不代表本人评价）</span></div>') if star_lines else ""
    sec_note = "（PDF 推断）" if "PDF" in str(e.get("version") or "") else ""
    link = _safe_url(e.get("url") or (f"https://arxiv.org/abs/{e['arxiv']}" if e.get("arxiv") else ""))
    audit = e.get("audit") or []
    audit_txt = "，".join(AUDIT_ZH.get(h.get("verdict"), h.get("verdict") or "") for h in audit) or "—"
    what = e.get("text_zh") or ""
    chk = e.get("text_check") or {}
    fb = ""
    if not what:
        what, fb = e.get("rationale") or "", "这一句取自分析员理由（报告撰写没有给出描述）。"
    elif chk.get("status") == "template":
        fb = "模型写的描述没有通过文风检查，这一句取自分析员理由。"
    indep = f'<span class="pill">非独立：{esc(e["non_independent"])}</span>' if e.get("non_independent") else ""
    occ = e.get("occ_sections") or []
    n_occ = e.get("n_occurrences")
    occ_txt = (f"全文引用 {esc(n_occ)} 处" if n_occ is not None else "全文引用") + (f"，分布在 {len(occ)} 个章节" if len(occ) > 1 else "")
    rounds = "".join(f"<li>第 {esc(h.get('round', i + 1))} 轮{esc(AUDIT_ZH.get(h.get('verdict'), h.get('verdict') or ''))}：{esc(_plain_sys(h.get('reason')))}"
                     + (f"<div class='small mono'>{esc(h.get('evidence_quote'))}</div>" if h.get("evidence_quote") else "") + "</li>"
                     for i, h in enumerate(audit))
    acase = f"（{esc(e.get('auditor_case'))}）" if e.get("auditor_case") else ""
    basis = f"""<details><summary>判断依据</summary><div>
<p><b>判定理由</b>　{esc(e.get('rationale'))}</p>
{f'<p><b>独立复核</b>{acase}</p><ul class="plain">{rounds}</ul>' if rounds else ''}
{f'<p class="small">入选精读原因：{esc(_plain_sys(e.get("pick_reason")))}</p>' if e.get('pick_reason') else ''}
{f'<p class="small">引用所在章节：{esc("；".join(occ))}</p>' if len(occ) > 1 else ''}</div></details>"""
    eid = esc(e.get("eid"))
    lkey = _key(e.get("label"))
    pub_meta = "　".join(x for x in (esc(e.get("year")) if e.get("year") else "", esc(e.get("venue")) if e.get("venue") else "") if x)
    has_vip_attr = "1" if stars else "0"
    indep_attr = "0" if e.get("non_independent") else "1"
    search_attr = esc(f"{e.get('eid') or ''} {e.get('title') or ''} {e.get('venue') or ''} {' '.join(a.get('name') or '' for a in det[:10])}".lower())
    return f"""<div class="ev" id="{eid}" data-cat="{esc(lkey)}" data-vip="{has_vip_attr}" data-indep="{indep_attr}" data-q="{search_attr}"><div class="hd"><span class="eid">{eid}</span>
<span class="pill k-{esc(lkey)}">{esc(_lab(e.get('label')))}</span>{star_pills}{indep}</div>
<div class="t">{esc(_clean_title(e.get('title')))}</div>
{f'<div class="small">{pub_meta}</div>' if pub_meta else ''}
<div class="au">{'、'.join(names)}{more}</div>{star_box}
<p class="what">{esc(what)}</p>{f'<p class="fb">{fb}</p>' if fb else ''}
<blockquote>{esc(e.get('quote'))}</blockquote>
<div class="ft"><span>位置：{esc(e.get('section') or '未识别')}{sec_note}</span><span>{occ_txt}</span>
<span>所读版本：{_version_txt(e.get('version'))}</span><span>独立复核：{esc(audit_txt)}</span>{f'<a href="{esc(link)}" target="_blank">原文</a>' if link else ''}</div>
{basis}</div>"""


def _paper(D, p) -> str:
    if p.get("error"):
        return f"<h3>{esc(p.get('short'))}</h3><p>没有完成：{esc(p['error'])}</p>"
    single = len(D["papers"]) == 1
    evs = D["ev_by_target"].get(p["short"], [])
    dd: dict[str, int] = {}
    for k, v in (p.get("deep_dist") or {}).items():
        dd[_key(k)] = dd.get(_key(k), 0) + v
    fd = _final_dist(D, p["short"], single)
    s = p.get("sources") or {}
    src = (f"Semantic Scholar {_num(s.get('s2_rows'))} 条、OpenAlex {_num(s.get('oa_rows'))} 条，按标题合并后 {_num(s.get('merged'))} 篇"
           if s else f"Semantic Scholar {_num(p.get('raw'))} 条，去重后 {_num(p.get('merged'))} 篇")
    extra = p.get("extra_rounds") or []
    n_extra = sum(x.get("n") or 0 for x in extra)
    deep, ins, rnd = p.get("deep_read") or 0, p.get("insurance") or 0, p.get("random") or 0
    pos_mr = p.get("positive_guess_must_read") or 0
    prio = max(deep - pos_mr - ins - rnd - n_extra, 0)
    comp = []
    if p.get("positive_guess_must_read") is not None:
        comp.append(f"初筛看好必读 {pos_mr} 篇")
    comp += [f"按初筛评分 {prio} 篇", f"知名学者优先 {ins} 篇", f"随机抽查 {rnd} 篇"]
    if extra:
        comp.append("总控追加 " + "、".join(f"第 {esc(x.get('round'))} 轮 {esc(x.get('n'))} 篇" for x in extra))
    quota_label = "总控初定名额" if extra else "总控定的名额"
    tcap = D["cfg"].get("triage_cap")
    non_self = max((p.get("merged") or 0) - (p.get("self_excluded") or 0), 0)
    if _scope_new(p):
        tcap_txt = (f"有全文来源的 {_num(p.get('triage_sampled_from'))} 篇超出初筛上限 {_num(tcap)} 篇，随机抽样 {_num(tcap)} 篇。"
                    if p.get("triage_sampled_from") else "")
    else:
        tcap_txt = (f"超出初筛上限 {_num(tcap)} 篇，随机抽样 {_num(p.get('triaged'))} 篇进入初筛。"
                    if tcap and p.get("triaged") is not None and non_self > p.get("triaged") else "")
    base_credit = _has_baseline_credit(D)
    iss_keys = _issuable_keys(D)
    pos_before = sum(v for k, v in dd.items() if k in iss_keys)
    pos_after = sum(v for k, v in fd.items() if k in iss_keys)
    audit_line = ((f"分析员初判可收录（含对比基准）的 {pos_before} 篇，经独立复核后收录 {pos_after} 篇。" if base_credit
                   else f"分析员初判为正向的 {pos_before} 篇，经独立复核后收录 {pos_after} 篇。") if dd else "")
    bars = ""
    if dd or fd:
        bars = '<div class="bars">' + (f"<span>分析员初判</span>{_dist_bar(dd)}" if dd else "") + (f"<span>复核后</span>{_dist_bar(fd)}" if fd else "") + "</div>"
        bars += _legend(dd, fd)
        bars += f'<p class="small">分析员初判：{_dist_txt(dd) or "—"}。复核后：{_dist_txt(fd) or "—"}。{audit_line}</p>'
    eco = p.get("ecosystem") or {}
    _cap100 = lambda v: ("100 以上（接口单次最多返回 100）" if v == 100 else _num(v))
    repos = eco.get("repos") or []
    eco_verified = eco.get("verified") or []
    eco_rejected = eco.get("rejected") or []
    eco_has_audit = ("verified" in eco) or ("rejected" in eco)
    eco_rows = ""
    for r in repos[:6]:
        u = _safe_url(r.get("url"))
        nm = f"<a href='{esc(u)}' target='_blank'>{esc(r.get('name'))}</a>" if u else esc(r.get("name"))
        eco_rows += f"<tr><td>{nm}</td><td class='num'>{_num(r.get('stars'))}</td><td class='num'>{_num(r.get('forks'))}</td><td class='small'>{esc(r.get('desc'))}</td></tr>"
    eco_block = ""
    if eco_has_audit:
        ind_items = [x for x in eco_verified if x.get("kind") == "industry"]
        eco_verified_os = [x for x in eco_verified if x.get("kind") != "industry"]
        ind_rows = ""
        for item in ind_items:
            u = _safe_url(item.get("url"))
            nm = f"<a href='{esc(u)}' target='_blank'>{esc(item.get('repo'))}</a>" if u else esc(item.get("repo"))
            qt = f"<div class='small mono'>“{esc(item.get('quote'))}”</div>" if item.get("quote") else ""
            au = f"<div class='small'>独立复核：{esc(item.get('auditor_case'))}</div>" if item.get("auditor_case") else ""
            ind_rows += (f"<tr><td>{nm}<div class='small'><span class='pill k-extension'>{esc(item.get('label_zh') or item.get('label'))}</span></div></td>"
                         f"<td class='small'>{esc(item.get('rationale'))}{qt}{au}</td></tr>")
        hx = eco.get("hf_extra") or {}
        hx_note = "；".join(x for x in [
            (f"Hugging Face 上以 {esc(hx.get('base_model'))} 为基础模型派生的模型 {_cap100(hx.get('derived_n'))} 个" if hx.get("base_model") else ""),
            (f"名称含“{esc(eco.get('query') or p['short'])}”的 Spaces {_cap100(hx.get('spaces_n'))} 个" if hx.get("spaces_n") is not None else "")] if x)
        ind_html = ((f"<h4>经独立复核确认的产业落地（{len(ind_items)} 项）</h4>"
                     f"<table><tr><th>公司 / 平台 · 类型</th><th>核实说明与原页原句（只认公司或平台自有页面）</th></tr>{ind_rows}</table>")
                    if ind_rows else ("<p class='small'>本次产业生态核查未确认可核实的产业落地（新闻或第三方转述不计入）。</p>"
                                      if eco.get("industry_analysts") else ""))
        if hx_note:
            ind_html += f"<p class='small'>参考数据（只作线索，不单独构成结论）：{hx_note}。</p>"
        v_rows = ""
        for item in eco_verified_os:
            u = _safe_url(item.get("url"))
            nm = f"<a href='{esc(u)}' target='_blank'>{esc(item.get('repo'))}</a>" if u else esc(item.get("repo"))
            st = _num(item.get("stars")) if item.get("stars") is not None else "—"
            qt = f"<div class='small mono'>“{esc(item.get('quote'))}”</div>" if item.get("quote") else ""
            au = f"<div class='small'>独立开源复核：{esc(item.get('auditor_case'))}</div>" if item.get("auditor_case") else ""
            v_rows += (f"<tr><td>{nm}<div class='small'><span class='pill k-adoption'>{esc(item.get('label_zh') or item.get('label'))}</span></div></td>"
                       f"<td class='num'>{st}</td><td class='small'>{esc(item.get('rationale'))}{qt}{au}</td></tr>")
        rej_rows = ""
        for item in eco_rejected:
            u = _safe_url(item.get("url"))
            nm = f"<a href='{esc(u)}' target='_blank'>{esc(item.get('repo'))}</a>" if u else esc(item.get("repo"))
            st = _num(item.get("stars")) if item.get("stars") is not None else "—"
            rej_rows += (f"<tr><td>{nm}</td><td class='num'>{st}</td>"
                         f"<td class='small'>{esc(item.get('label_zh') or item.get('label'))}：{esc(item.get('rationale'))}</td></tr>")
        v_html = (f"<h4>经独立复核确认的开源项目（{len(eco_verified_os)} 项）</h4>"
                  f"<table><tr><th>项目 / 类型</th><th class='num'>星标</th><th>核实说明与 README/网页原句</th></tr>{v_rows}</table>"
                  if v_rows else "<p class='small'>本次开源生态核查未确认与该代表作直接相关的开源项目。</p>")
        rej_html = (f"<h4>已排除的同名无关项目（{len(eco_rejected)} 项）</h4>"
                    f"<table><tr><th>候选项目</th><th class='num'>星标</th><th>排除理由</th></tr>{rej_rows}</table>"
                    if rej_rows else "")
        raw_html = (f"<details><summary>原始 GitHub 检索候选（前 {min(len(repos), 6)} 个）</summary><div>"
                    f"<table><tr><th>仓库</th><th class='num'>星标</th><th class='num'>Fork</th><th>说明</th></tr>{eco_rows}</table></div></details>"
                    if eco_rows else "")
        eco_block = (f"""<details open><summary>开源与产业生态核查（开源核实 {len(eco_verified_os)} 项、产业核实 {len(ind_items)} 项，排除同名无关 {len(eco_rejected)} 项；GitHub 搜索“{esc(eco.get("query") or p["short"])}”共 {_num(eco.get("github_total"))} 个候选）</summary><div>
{v_html}{ind_html}{rej_html}{raw_html}
<p class="small">获取时间 {esc(eco.get("fetched") or "未记录")}。高星仓库逐一读取 README 核查，并经独立开源复核确认。</p></div></details>""")
    elif repos:
        eco_block = (f"""<details><summary>开源生态（GitHub 搜索“{esc(eco.get("query") or p["short"])}”，共 {_num(eco.get("github_total"))} 个仓库）</summary><div>
<table><tr><th>仓库</th><th class="num">星标</th><th class="num">Fork</th><th>说明</th></tr>{eco_rows}</table>
<p class="small">获取时间 {esc(eco.get("fetched") or "未记录")}。仓库与代表作的对应关系没有逐一核实。</p></div></details>""")
    def _ev_sort_key(e):
        has_vip = any(_clean_titles(a.get("titles") or []) for a in (e.get("authors_detail") or []))
        is_indep = not bool(e.get("non_independent"))
        lbl_rank = {"extension": 0, "adoption": 1, "positive_eval": 2, "data_reuse": 3, "baseline": 4}.get(_key(e.get("label")), 5)
        v = (e.get("venue") or "").strip().lower()
        has_formal_v = bool(v) and ("arxiv" not in v)
        return (0 if (is_indep and has_vip) else (1 if has_vip else (2 if is_indep else 3)), lbl_rank, 0 if has_formal_v else 1, -(int(e.get("year") or 0)))

    if evs:
        core_evs = sorted([e for e in evs if _key(e.get("label")) in ("adoption", "extension", "positive_eval")], key=_ev_sort_key)
        reuse_evs = sorted([e for e in evs if _key(e.get("label")) == "data_reuse"], key=_ev_sort_key)
        base_evs = sorted([e for e in evs if _key(e.get("label")) == "baseline"], key=_ev_sort_key)
        sec_parts = []
        # 当单篇有效引用超过 10 条时提供前端快捷筛选栏（纯静态内联脚本，零外部依赖）
        scope_id = f"ev-sec-{esc(_slug(p.get('short')))}"
        if len(evs) > 10:
            cat_btns = ['<button type="button" class="ev-fbtn on" data-fcat="all">全部 (' + str(len(evs)) + ')</button>']
            for ck, clbl in (("adoption", "直接采用"), ("extension", "扩展改进"), ("positive_eval", "正面评价"), ("data_reuse", "复用数据"), ("baseline", "对比基准")):
                cn = sum(1 for e in evs if _key(e.get("label")) == ck)
                if cn:
                    cat_btns.append(f'<button type="button" class="ev-fbtn" data-fcat="{ck}">{clbl} ({cn})</button>')
            cat_btns.append('<button type="button" class="ev-fbtn" data-fvip="1">仅看知名学者</button>')
            cat_btns.append('<button type="button" class="ev-fbtn" data-findep="1">仅看独立引用</button>')
            sec_parts.append(
                f'<div class="ev-toolbar" data-scope="{scope_id}">{"".join(cat_btns)}'
                '<input type="search" class="ev-q" placeholder="搜索编号、论文标题、学者或会议…"></div>'
            )
        if core_evs:
            indep_core = sum(1 for e in core_evs if not e.get("non_independent"))
            sec_parts.append(f"<h4>核心实质性引用：直接采用 / 扩展改进 / 正面评价（{len(core_evs)} 篇，其中独立引用 {indep_core} 篇）</h4>")
            if len(core_evs) > 15:
                top_n = 15
                sec_parts.append("".join(_ev_card(e) for e in core_evs[:top_n]))
                sec_parts.append(
                    f'<details class="ev-fold"><summary>展开其余 {len(core_evs) - top_n} 篇核心实质引用（优先按知名学者与发表渠道排序）</summary>'
                    f'<div>{"".join(_ev_card(e) for e in core_evs[top_n:])}</div></details>'
                )
            else:
                sec_parts.append("".join(_ev_card(e) for e in core_evs))
        if reuse_evs:
            if len(evs) > 15:
                sec_parts.append(
                    f'<details class="ev-fold"><summary>仅复用数据或资源（{len(reuse_evs)} 篇，单独归类，默认折叠）</summary>'
                    f'<div><p class="small">以下论文复用了代表作配套数据、代码或预训练资源，未直接采用核心算法，按规则单列说明。</p>'
                    f'{"".join(_ev_card(e) for e in reuse_evs)}</div></details>'
                )
            else:
                sec_parts.append(f"<h4>仅复用数据或资源（{len(reuse_evs)} 篇）</h4>" + "".join(_ev_card(e) for e in reuse_evs))
        if base_evs:
            if len(evs) > 15:
                sec_parts.append(
                    f'<details class="ev-fold"><summary>作为对比基准（{len(base_evs)} 篇，单独归类，默认折叠）</summary>'
                    f'<div><p class="small">以下论文在实验中将代表作作为对比基线，计入影响力统计，单独归类，不混作正面评价。</p>'
                    f'{"".join(_ev_card(e) for e in base_evs)}</div></details>'
                )
            else:
                sec_parts.append(
                    f"<h4>作为对比基准（{len(base_evs)} 篇）</h4>"
                    '<p class="small">以下论文在实验中将代表作作为对比基线，计入影响力统计，单独归类，不混作正面评价。</p>'
                    + "".join(_ev_card(e) for e in base_evs)
                )
        body = f'<div class="ev-scope" id="{scope_id}">{"".join(sec_parts)}<div class="ev-empty">当前筛选条件下没有匹配的引用论文。</div></div>'
    else:
        other = max(((k, v) for k, v in fd.items() if k not in iss_keys), key=lambda x: x[1], default=None)
        body = f"<p>这篇代表作在本次精读范围内未收录有效引用。" + (
            f"精读结论最多的是{LABELS.get(other[0], other[0])}（{other[1]} 篇），见<a href=\"#filtered\">未收录的精读论文</a>。" if other else "") + "</p>"
    yr = f"（{esc(p.get('year'))}）" if p.get("year") else ""
    return f"""<h3 id="p-{esc(_slug(p.get('short')))}">{esc(p['short'])}</h3>
<p class="small">{esc(p.get('title'))}{yr}{('　选择理由：' + esc(p.get('selection_note'))) if p.get('selection_note') else ''}</p>
<div class="stats"><div><b>{_num(p.get('merged'))}</b><span>引用论文</span></div><div><b>{_num(p.get('triaged'))}</b><span>初筛</span></div>
<div><b>{_num(p.get('readable'))}</b><span>{'取到全文' if _scope_new(p) else '有全文'}</span></div><div><b>{_num(p.get('deep_read'))}</b><span>精读</span></div><div><b>{_num(len(evs))}</b><span>有效引用</span></div></div>
<p class="small">引用论文来源：{src}。排除自引 {_num(p.get('self_excluded'))} 篇；与代表作作者重合的 {_num(p.get('non_independent'))} 篇保留，标为非独立。{tcap_txt}
精读 {_num(deep)} 篇：{"、".join(comp)}（{quota_label} {_num(p.get('quota'))} 篇）。{_scope_line(p) if _scope_new(p) else f"初筛评分 ≥ 60 但拿不到全文的 {_num(p.get('high_priority_unreadable'))} 篇没有精读。"}</p>
{bars}
{body}
{eco_block}"""


def _filtered(D) -> str:
    rows = D["filtered"]
    if not rows:
        return "<p>没有。</p>"
    by: dict[str, list] = {}
    for f in rows:
        by.setdefault(_key(f.get("label")), []).append(f)
    out = []
    multi = len(D["papers"]) > 1
    for k in sorted(by, key=lambda k: -len(by[k])):
        fs = by[k]
        tr_list = []
        for f in fs:
            stars = [a for a in f.get("authors_detail") or [] if a.get("titles")]
            st_parts = []
            for a in stars:
                tl = _titles_txt(a.get("titles") or [])
                detail = "，".join(x for x in (tl, esc(a.get("role")) if a.get("role") else "") if x)
                st_parts.append(f'<div class="small" style="color:var(--gold)">{esc(a["name"])}' + (f"（{detail}）" if detail else "") + "</div>")
            st = "".join(st_parts)
            rat = str(f.get("rationale") or "")
            nf = "（没有取得全文）" if f.get("no_fulltext") and "缺原文" not in rat and "无全文" not in rat else ""
            tr_list.append(f"<tr>{('<td>' + esc(f.get('target')) + '</td>') if multi else ''}<td>{esc(_clean_title(f.get('title')))}{st}</td>"
                           f"<td class='small'>{esc(rat)}{nf}</td></tr>")
        out.append(f"<details><summary>{esc(LABELS.get(k, k))}（{len(fs)} 篇）</summary><div><table><tr>{'<th>代表作</th>' if multi else ''}"
                   f"<th>引用论文</th><th>判定理由（分析员原文）</th></tr>{''.join(tr_list)}</table></div></details>")
    return "".join(out)


def _web_counts(D) -> dict:
    """网页搜索统计：兼容新运行（status: ok / empty / failed / skipped）与旧运行（无 status）。
    同一作者失败重试最多 2 次，人数统计按作者归并最终状态（采用头衔 > 完成无头衔 > 失败/跳过未核验）。"""
    cached = D.get("_web_counts")
    if cached is not None:
        return cached
    ws = D["web"]
    has_status = any("status" in r for r in ws)
    failed_persons = {p.get("name") for p in D["persons"].values() if p.get("verdict") == "search_failed" and p.get("name")}

    def rec_kind(r: dict) -> str:
        if r.get("kept"):
            return "kept"
        if has_status:
            st = r.get("status")
            if st == "skipped":
                return "skipped"
            if st == "failed":
                return "failed"
            if st == "empty":
                return "empty"
            return "none"
        return "failed" if not r.get("n") else "none"

    rank = {"kept": 0, "none": 1, "empty": 1, "failed": 2, "skipped": 2}
    by_person: dict[str, str] = {}
    has_skipped = False
    for i, r in enumerate(ws):
        k = rec_kind(r)
        if k == "skipped":
            has_skipped = True
        nm = r.get("name") or f"#{i}"
        if nm not in by_person or rank[k] < rank[by_person[nm]]:
            by_person[nm] = k
    for nm in failed_persons:
        if nm not in by_person:
            by_person[nm] = "failed"
    kept_people = [nm for nm, k in by_person.items() if k == "kept"]
    none_people = [nm for nm, k in by_person.items() if k in ("none", "empty")]
    unresolved = [nm for nm, k in by_person.items() if k in ("failed", "skipped")]
    res = {"all": ws, "has_status": has_status, "has_skipped": has_skipped, "rec_kind": rec_kind,
           "people": len(by_person), "kept": kept_people, "none": none_people, "unresolved": unresolved}
    D["_web_counts"] = res
    return res


def _has_style_section(D) -> bool:
    if not D["ev"]:
        return False
    return bool(any(e.get("text_check") for e in D["ev"]) or D["style"] or style_hits)


def _method(D) -> str:
    cfg, notes = D["cfg"], D["notes"]
    te = notes.get("triage_evidence") or {}
    tri_rows = "".join(
        f"<tr><td>{esc(k)}</td><td class='num'>{_num(t.get('papers'))}</td><td class='num'>{_num(t.get('source_both', 0))}</td><td class='num'>{_num(t.get('source_s2'))}</td>"
        f"<td class='num'>{_num(t.get('source_located'))}</td><td class='num'>{_num(t.get('title_only'))}</td><td class='num'>{_num(t.get('with_fulltext'))}</td></tr>"
        for k, t in te.items())
    th = cfg.get("prestige_thresholds") or {}
    W = _web_counts(D)
    cap = cfg.get("web_search_cap")
    if W["people"]:
        if W["has_status"]:
            fail_word = "搜索失败或达到上限跳过、未能核查" if W["has_skipped"] else "搜索失败、未能核查"
            none_word = "搜到但无核实头衔或无结果"
        else:
            fail_word = "搜索无结果或失败"
            none_word = "搜到但无核实头衔"
        calls_note = f"（共 {len(W['all'])} 次搜索）" if len(W["all"]) > W["people"] else ""
        cap_note = f"（上限 {cap} 次）" if cap else ""
        wf = D.get("web_fetch_stats") or {}
        wf_note = f"，网页正文抓取成功 {wf.get('ok', 0)} 次（失败 {wf.get('failed', 0)} 次）" if (wf.get("ok") or wf.get("failed")) else ""
        web = (f"名单没有命中、但 h 指数或被引达到门槛（h ≥ {th.get('h_index', 50)} 或被引 ≥ {_num(th.get('citations', 10000))}）的候选作者（及名单同名缺单位者），再做多轮网页搜索与主页正文核实。"
               f"本次涉及 {W['people']} 人{calls_note}{cap_note}{wf_note}：确认头衔 {len(W['kept'])} 人，"
               f"{none_word} {len(W['none'])} 人，{fail_word} {len(W['unresolved'])} 人。"
               "只采用搜索结果摘要或抓取到的网页正文里逐字写明、单位和方向对得上的头衔，并附来源链接。")
    elif D["search_on"] is False:
        web = "本次没有配置网页搜索。"
    else:
        web = "本次没有做网页搜索。"
    cases = sorted({e.get("auditor_case") for e in D["ev"] if e.get("auditor_case")})
    base_credit = _has_baseline_credit(D)
    iss_keys = _issuable_keys(D)
    n_pos = sum(v for p in D["papers"] for k, v in ((_key(a), b) for a, b in (p.get("deep_dist") or {}).items()) if k in iss_keys)
    if D["n_auditors"]:
        red = (f"本次独立复核派出 {D['n_auditors']} 位复核员（分析员初判可收录的共 {n_pos} 篇），最终收录的 {len(D['ev'])} 篇有效引用分别由 {len(cases)} 位复核员审过。"
               if base_credit else f"本次独立复核派出 {D['n_auditors']} 位复核员（分析员初判为正向的共 {n_pos} 篇），最终收录的 {len(D['ev'])} 篇有效引用分别由 {len(cases)} 位复核员审过。")
    elif cases:
        red = f"收录的 {len(D['ev'])} 篇有效引用分别由 {len(cases)} 位复核员审过。"
    else:
        red = "本次没有需要复核的候选初判。" if (not D["ev"] and base_credit) else ("本次没有需要复核的正向初判。" if not D["ev"] else "")
    eco_red = f"开源项目复核另派出 {D['n_eco_auditors']} 位独立复核员核对开源项目归属。" if D.get("n_eco_auditors") else ""
    ins_cap = cfg.get("insurance_cap")
    ins_min = cfg.get("insurance_min_priority")
    ins_txt = (f"（每篇上限 {int(ins_cap)} 篇" + (f"且初筛评分 ≥ {int(ins_min)}" if ins_min else "") + "）"
               if ins_cap is not None else "（不设上限）")
    tri_r = D["by_role"].get("triage") or {}
    tri_mode = "快速单轮筛选（不开启深度推理）" if (tri_r and not (tri_r.get("reasoning") or 0) and cfg.get("verifier_fuse_steps")) else "单轮模型筛选"
    turns = []
    if cfg.get("analyst_max_turns"):
        turns.append(f"分析员最多 {cfg['analyst_max_turns']} 步工具调用")
    if cfg.get("auditor_max_turns"):
        turns.append(f"复核员最多 {cfg['auditor_max_turns']} 步")
    turns_txt = ("；" + "，".join(turns)) if turns else ""
    by_role = D["by_role"]
    role_rows = "".join(f"<tr><td>{esc(ROLE_ZH.get(r, r))}</td><td class='num'>{_num(v.get('calls'))}</td><td class='num'>{_num(v.get('input'))}</td><td class='num'>{_num(v.get('output'))}</td><td class='num'>${(v.get('list_cost') or 0):.4f}</td></tr>"
                        for r, v in sorted(by_role.items(), key=lambda kv: -(kv[1].get("list_cost") or 0)))
    style_ref = "（见附录）" if _has_style_section(D) else ""
    has_not_loc = any(p.get("out_of_scope_not_located") is not None for p in D["papers"])
    has_must_read = any(p.get("positive_guess_must_read") is not None for p in D["papers"])
    triage_scope_txt = (
        "只对取到全文且在正文中定位到引用（或有 Semantic Scholar 引用摘录）的引用论文做初筛；没有全文来源、下载失败或正文中定位不到引用（且无引用摘录）的不在分析范围，只计数；每篇"
        if has_not_loc else
        ("只对取到全文的引用论文做初筛（拿不到全文的不在分析范围，只计数）；每篇" if any(_scope_new(p) for p in D["papers"]) else "每篇引用论文")
    )
    deep_must_txt = ("初筛判为采用、扩展、正面评价、复用数据或对比基准的一律精读且不占名额；其余" if has_must_read else "")
    base_method_li = (
        "\n<li><b>对比基准说明</b>：在实验中把目标论文作为对比基线计入影响力统计，在报告中单独归类为「作为对比基准」，不混作正面评价；若引用的主旨是明确指出目标论文的缺陷或局限（而不只是报告实验指标更低），判为指出局限且不收录。</li>"
        if base_credit else ""
    )
    return f"""<ul class="plain">
<li><b>时间范围</b>：{esc(cfg.get('time_window', '代表作发表至今'))}。</li>
<li><b>引用论文来源</b>：Semantic Scholar 引用接口与 OpenAlex（只用元数据），按规范化标题合并。</li>
<li><b>自引</b>：目标学者署名的引用论文不计入；与代表作作者重合的保留，标为非独立。</li>
<li><b>初筛</b>：{triage_scope_txt}做一次{tri_mode}，依据 Semantic Scholar 引用摘录和全文里定位到的引用段落（定位时排除混入正文的参考文献条目）；两者都没有的{'已按规则排除' if has_not_loc else '只凭标题'}。</li>
<li><b>精读</b>：每篇安排一个 Analyst，可以翻阅原文、全文搜索、查证作者头衔。{deep_must_txt}按初筛评分取总控定的名额，另加知名学者优先精读{ins_txt}和随机抽查。总控看完结果可决定追加精读{turns_txt}。</li>{base_method_li}
<li><b>独立复核</b>：每条待收录的初判结论由一位独立复核员重新检查。复核员看不到分析员的推理过程，可以自己查原文，只能维持、下调级别或不予通过；双方意见不一致时，由总控采纳较保守的结论或标为有分歧（暂不收录）。{red}{eco_red}</li>
<li><b>头衔</b>：与 ACL / AAAI / ACM / ISCA Fellow、图灵奖、CCF 会士、两院信息学部院士、美国 NAE/NAS（CS）、IJCAI 卓越研究奖、SIGIR Academy 等官方/公开名单比对，同名者由模型对照单位和研究方向判断是否同一人。{web}</li>
<li><b>全文</b>：arXiv 论文取公开镜像（GCS）的 PDF 或 arXiv 的 HTML，其余取公开 PDF。PDF 推断的章节名可能不准。</li>
<li><b>报告文字</b>：每条有效引用下的一句描述由模型撰写，经代码做文风检查和数字核对{style_ref}；其余文字由代码按数据生成。</li></ul>
{f'<details><summary>初筛材料来源统计</summary><div><table><tr><th>代表作</th><th class="num">初筛</th><th class="num">摘录与定位</th><th class="num">仅摘录</th><th class="num">仅定位</th><th class="num">仅标题</th><th class="num">有全文</th></tr>{tri_rows}</table></div></details>' if tri_rows else ''}
{f'<details><summary>模型调用与费用（按环节）</summary><div><table><tr><th>环节</th><th class="num">调用</th><th class="num">输入 tokens</th><th class="num">输出 tokens</th><th class="num">估算费用</th></tr>{role_rows}</table></div></details>' if role_rows else ''}"""


def _who(scope: str | None, who: str | None) -> str:
    if scope in ("paper", "run", "web_search"):
        return {"paper": "代表作", "run": "整次运行", "web_search": "网页搜索"}[scope]
    w = str(who or "")
    for pre, zh in (("analyst", "分析员"), ("eco-auditor", "开源复核员"), ("eco-", "开源核查员"), ("eco_redteam", "开源复核"),
                    ("auditor", "复核员"), ("verifier", "头衔核查"), ("commander", "总控"),
                    ("reporter", "报告撰写"), ("triage", "初筛"), ("redteam", "引用复核")):
        if w.startswith(pre):
            return zh
    return "Agent"


def _fuse_lines(D) -> list[str]:
    groups: dict[tuple, list] = {}
    for f in D["fuses"]:
        groups.setdefault((_who(f.get("scope"), f.get("who")), f.get("kind")), []).append(f.get("who") or f.get("scope") or "")
    out = []
    for (who, kind), raw_ids in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        k = FUSE_KIND.get(kind, kind or "保护限制")
        uniq = sorted({str(i) for i in raw_ids if i})
        cnt = len(raw_ids)
        if who in ("分析员", "复核员"):
            n_u = len(uniq) or cnt
            extra = f"（共 {cnt} 次）" if cnt > n_u else ""
            out.append(f"{n_u} 个{who}达到{k}后提前收尾{extra}。")
        elif who == "代表作":
            target = "、".join(uniq) or "代表作"
            out.append(f"{target} 的处理达到{k}" + (f"（{cnt} 次）" if cnt > len(uniq) else "") + "。")
        else:
            out.append(f"{who}达到{k}（{cnt} 次）。")
    return out


def _limits(D) -> str:
    li = []
    tcap = D["cfg"].get("triage_cap")
    for p in D["papers"]:
        if p.get("error"):
            continue
        non_self = max((p.get("merged") or 0) - (p.get("self_excluded") or 0), 0)
        if _scope_new(p):
            cap_part = (f"有全文来源的 {_num(p.get('triage_sampled_from'))} 篇受初筛上限（{_num(tcap)} 篇）限制随机抽样；"
                        if p.get("triage_sampled_from") else "")
        else:
            cap_part = (f"排除自引后剩余 {_num(non_self)} 篇，受初筛上限（{_num(tcap)} 篇）限制随机抽样 {_num(p.get('triaged'))} 篇进入初筛；"
                        if tcap and p.get("triaged") is not None and non_self > p.get("triaged") else "")
        if _scope_new(p):
            li.append(f"{esc(p['short'])}：{cap_part}{_scope_line(p)}取到全文的 {_num(p.get('readable'))} 篇里精读了 {_num(p.get('deep_read'))} 篇"
                      f"（{_pct(p.get('deep_read') or 0, p.get('readable') or 0)}）。没有精读的论文不代表没有有效引用；"
                      "拿不到全文的论文是否有有效引用，本报告不作判断。")
        else:
            li.append(f"{esc(p['short'])}：{cap_part}有全文的 {_num(p.get('readable'))} 篇里精读了 {_num(p.get('deep_read'))} 篇"
                      f"（{_pct(p.get('deep_read') or 0, p.get('readable') or 0)}）；初筛评分 ≥ 60 但拿不到全文的 {_num(p.get('high_priority_unreadable'))} 篇没有精读。"
                      "没有精读的论文不代表没有有效引用。")
    for line in _fuse_lines(D):
        li.append(esc(line) + ' 明细见<a href="#fuses">附录</a>。')
    W = _web_counts(D)
    nf = len(W["unresolved"])
    if nf:
        if W["has_status"]:
            reason_word = "失败或达到上限跳过" if W["has_skipped"] else "失败"
        else:
            reason_word = "无结果或失败"
        li.append(f"网页搜索{reason_word}的 {nf} 位作者没有完成名单外头衔核查，他们即使有头衔也不会出现在报告里。")
    if D["uncertain_detail"] is not None:
        multi = len(D["papers"]) > 1
        for u in D["uncertain_detail"]:
            tgt = f"{esc(u.get('target'))} · " if (multi and u.get("target")) else ""
            li.append(f"{tgt}{esc(u.get('title'))}：分析员与复核员意见不一致，总控标为有分歧，暂不收录。")
    else:
        for u in D["uncertain"]:
            li.append(f"{esc(u)}：分析员与复核员意见不一致，总控标为有分歧，暂不收录。")
    li.append("头衔只认名单和网页搜索结果里逐字写明的；名单之外、搜索也没找到的头衔会漏掉。")
    li.append("PDF 推断的章节名可能不准，以原文链接为准。")
    unk = "".join(f"<li>{esc(u)}</li>" for u in (D["stop"].get("unknowns") or []))
    return ('<ul class="plain">' + "".join(f"<li>{x}</li>" for x in li) + "</ul>"
            + (f'<h4>调研结束时列出的未知项</h4><p class="small">模型原文，未改写。</p><ul class="plain">{unk}</ul>' if unk else ""))


def _style_section(D) -> str:
    """附录“文风检查”：新运行用撰写时的检查记录（text_check 或 _style）；旧运行按现行清单复查已有句子。"""
    ev = D["ev"]
    if not ev:
        return ""
    checked = [e for e in ev if e.get("text_check")]
    S = D["style"] or {}
    if checked or S:
        rows = ""
        soft_n = 0
        if checked:
            st: dict[str, list] = {"ok": [], "rewritten": [], "template": []}
            for e in checked:
                st.setdefault(e["text_check"].get("status") or "ok", []).append(e)
            soft_items = [e for e in checked if e["text_check"].get("status") != "template" and e["text_check"].get("final_hits")]
            soft_n = len(soft_items)
            table_ev = st["rewritten"] + st["template"] + [e for e in soft_items if e not in st["rewritten"]]
            for e in table_ev:
                eid = esc(e.get("eid"))
                status = e["text_check"].get("status")
                act = {"rewritten": "重写后通过", "template": "退回分析员理由", "ok": "保留首写（仅软性提示）"}.get(status, str(status or ""))
                rows += (f"<tr><td><a href='#{eid}'>{eid}</a></td><td>{esc(act)}</td>"
                         f"<td class='small'>{esc('、'.join(e['text_check'].get('first_hits') or []) or '—')}</td>"
                         f"<td class='small'>{esc('、'.join(e['text_check'].get('final_hits') or []) or '—')}</td></tr>")
            n_total, n_ok, n_rw, n_tpl = len(checked), len(st["ok"]), len(st["rewritten"]), len(st["template"])
        else:
            ok_list = S.get("ok") or []
            rw_map = S.get("rewritten") or {}
            tpl_map = S.get("template") or {}
            soft_map = S.get("soft_kept") or {}
            n_ok, n_rw, n_tpl = len(ok_list), len(rw_map), len(tpl_map)
            n_total = S.get("checked") if S.get("checked") is not None else (n_ok + n_rw + n_tpl)
            soft_n = len(soft_map)
            for eid, h1 in rw_map.items():
                e_id = esc(eid)
                fh = soft_map.get(eid) or []
                rows += (f"<tr><td><a href='#{e_id}'>{e_id}</a></td><td>重写后通过</td>"
                         f"<td class='small'>{esc('、'.join(h1) if isinstance(h1, list) else str(h1))}</td>"
                         f"<td class='small'>{esc('、'.join(fh) if isinstance(fh, list) else str(fh)) or '—'}</td></tr>")
            for eid, fh in tpl_map.items():
                e_id = esc(eid)
                rows += (f"<tr><td><a href='#{e_id}'>{e_id}</a></td><td>退回分析员理由</td>"
                         f"<td class='small'>—</td>"
                         f"<td class='small'>{esc('、'.join(fh) if isinstance(fh, list) else str(fh))}</td></tr>")
        soft_note = f"（其中 {soft_n} 条保留软性提示）" if soft_n else ""
        errs = S.get("errors") or []
        err_note = f" 撰写调用异常 {len(errs)} 次：{'；'.join(str(x) for x in errs[:3])}。" if errs else ""
        head = f"{n_total} 条描述：首写通过 {n_ok} 条，重写后通过 {n_rw} 条，退回分析员理由 {n_tpl} 条{soft_note}。{err_note}"
        table = (f"<table><tr><th>条目</th><th>处理</th><th>首写命中</th><th>最终命中</th></tr>{rows}</table>" if rows else "")
    elif style_hits:
        cnt: dict[str, int] = {}
        bad = 0
        for e in ev:
            hits = style_hits(e.get("text_zh") or "") + (["原始记录里没有的数字"] if bad_numbers and bad_numbers(e.get("text_zh") or "", e) else [])
            hits = [h.split("（")[0] for h in hits]
            bad += bool(hits)
            for h in hits:
                cnt[h] = cnt.get(h, 0) + 1
        head = (f"这次运行生成时还没有文风检查。按现行清单复查已有的 {len(ev)} 条描述：{bad} 条有命中"
                + ("（" + "、".join(f"{k} {v} 条" for k, v in sorted(cnt.items(), key=lambda kv: -kv[1])) + "）" if cnt else "") + "。")
        table = ""
    else:
        return ""
    rule = ("检查项：假对比句式（不仅…还、不是…而是）、意义拔高（彰显、标志着、里程碑）、AI 高频词（至关重要、深入探讨、赋能）、"
            "影响力断言、评价套话（充分体现、有力证明、高度认可）、句尾拔高（体现了、彰显了）、夸饰形容词、过渡或收尾套话（值得注意的是、综上所述）、"
            "以偏概全（广泛、普遍、常被）、借权威、作者或头衔、复述类型标签、“进行”加动词、破折号、感叹号、长度，以及数字核对"
            "（句中数字必须能在章节、原文摘录或分析员理由里找到）。清单参考 humanizer-zh（整理自 Wikipedia “Signs of AI writing”）。")
    return f"<details><summary>文风检查</summary><div><p>{esc(head)}</p>{table}<p class='small'>{esc(rule)}</p></div></details>"


def _appendix(D) -> str:
    bb, notes = D["bb"], D["notes"]
    dec = "".join(f"<tr><td>{esc(d.get('action'))}</td><td>{esc(d.get('why'))}</td></tr>" for d in (bb.get("decisions") or []) if d.get("agent") == "commander")
    human = "".join(f"<li>{esc(h.get('ts'))}　{esc(h.get('question'))} → <b>{esc(h.get('answer'))}</b>"
                    + (f"（{esc(h.get('how'))}）" if h.get("how") else "") + "</li>" for h in D["human"])
    sel = notes.get("selection_rule") or {}
    pool = "".join(f"<tr><td>{esc(c.get('title'))}</td><td>{esc(c.get('year'))}</td><td class='num'>{_num(c.get('cites'))}</td><td>{esc(c.get('role'))}</td></tr>" for c in (sel.get("pool") or [])[:30])
    person = notes.get("person") or {}
    fuses = ""
    for f in D["fuses"]:
        who_id = f"<div class='small mono'>{esc(f.get('who'))}</div>" if f.get("who") else ""
        fuses += (f"<tr><td class='small'>{esc(f.get('time'))}</td>"
                  f"<td>{esc(_who(f.get('scope'), f.get('who')))}{who_id}</td>"
                  f"<td>{esc(FUSE_KIND.get(f.get('kind'), f.get('kind')))}</td>"
                  f"<td class='small'>{esc(_plain_sys(f.get('detail')))}</td></tr>")
    W = _web_counts(D)
    web_rows = ""
    for r in W["all"]:
        rk = W["rec_kind"](r)
        kept = [str(x) for x in (r.get("kept") or []) if x]
        if rk == "kept":
            state = "确认头衔：" + "、".join(kept)
        elif rk == "skipped":
            state = "达到上限跳过（未能核查）"
        elif rk == "failed":
            state = "搜索失败（未能核查）" if W["has_status"] else "无结果或失败"
        elif rk == "empty":
            state = "无结果"
        else:
            state = "没有可核实头衔"
        why = r.get("error") or r.get("fail_reason") or (r.get("reason") if rk in ("failed", "skipped") else "") or ""
        web_rows += (f"<tr><td>{esc(r.get('name'))}</td><td class='small mono'>{esc(r.get('query'))}</td><td class='num'>{_num(r.get('n'))}</td>"
                     f"<td>{esc(state)}{('<div class=\"small\">' + esc(why) + '</div>') if why else ''}</td><td class='small'>{esc(r.get('fetched'))}</td></tr>")
    person_block = ""
    if person or sel:
        pb = []
        if person.get("reason"):
            pb.append(f"<p>{esc(person.get('reason'))}</p>")
        if sel.get("rule"):
            pb.append(f"<p class='small'>筛选规则：{esc(sel.get('rule'))}</p>")
        if pool:
            pb.append(f"<table><tr><th>候选</th><th>年份</th><th class='num'>被引</th><th>作者序位</th></tr>{pool}</table>")
        if pb:
            person_block = f"<details><summary>学者定位与代表作候选</summary><div>{''.join(pb)}</div></details>"
    L = D["ledger"]
    mdl_raw = (D["notes"].get("llm_model") or "").strip()
    mdl_label = ("DeepSeek V4.1 Flash 1214（OpenCode Go）"
                 if (not mdl_raw or mdl_raw == "deepseek-v4.1-flash") else mdl_raw)
    return f"""{_style_section(D)}
{f'<details id="fuses"><summary>超时与保护记录（{len(D["fuses"])} 条）</summary><div><table><tr><th>时间</th><th>对象</th><th>类型</th><th>说明</th></tr>{fuses}</table></div></details>' if fuses else ''}
{f'<details><summary>网页搜索明细（{len(W["all"])} 次）</summary><div><table><tr><th>作者</th><th>查询</th><th class="num">结果数</th><th>结论</th><th>时间</th></tr>{web_rows}</table></div></details>' if web_rows else ''}
{f'<details><summary>总控关键决策记录</summary><div><p class="small">模型原文，未改写。</p><table><tr><th>决策</th><th>依据</th></tr>{dec}</table></div></details>' if dec else ''}
<details><summary>人工确认记录</summary><div>{('<ul class="plain">' + human + '</ul>') if human else '<p>本次调研无需人工确认。</p>'}</div></details>
{person_block}
<p class="note">模型 {esc(mdl_label)}。调用 {_num(L.get('calls'))} 次，输入 {_num(L.get('input'))} tokens（缓存命中 {_num(L.get('cached'))}），
输出 {_num(L.get('output'))}（思考 {_num(L.get('reasoning'))}），估算费用 ${(L.get('list_cost') or 0):.3f}。运行编号 {esc(D['run_id'])}；引用明细表 evidence.csv、evidence.json，过程记录 events.jsonl。本报告由系统生成，未经人工修改。</p>"""


def _decision_highlights(D) -> str:
    """提炼由中间证据触发的自主决策摘要（对应课堂汇报四项核心问题）。"""
    cards: list[str] = []
    # 1. 身份确认 / 人工消歧
    if D["human"]:
        h0 = D["human"][0]
        q_txt = (h0.get("question") or "").strip()
        q_short = (q_txt[:48] + "…") if len(q_txt) > 48 else q_txt
        cards.append(f"<div class='dec-card'><b>同名学者身份确认（{len(D['human'])} 次）</b>"
                     f"<p>{esc(q_short)} → 采用「{esc(h0.get('answer'))}」"
                     f"{('（' + esc(h0.get('how')) + '）') if h0.get('how') else ''}。</p></div>")
    # 2. 独立复核拦截或下调级别
    rej_n = sum(1 for f in D["filtered"] if f.get("audit"))
    dg_evs = [e for e in D["ev"] if any((h.get("verdict") == "downgrade") for h in (e.get("audit") or []))]
    if rej_n or dg_evs:
        sample = ""
        if dg_evs:
            sample = f"代表例：{esc(dg_evs[0].get('eid'))}《{esc(_short_title(dg_evs[0].get('title')))}》经复核下调级别后收录。"
        elif rej_n:
            rf = next((f for f in D["filtered"] if f.get("audit")), None)
            if rf:
                sample = f"代表例：《{esc(_short_title(rf.get('title')))}》经核查原文后未予收录。"
        cards.append(f"<div class='dec-card'><b>独立复核纠偏（拦截 {rej_n} 篇 · 下调级别 {len(dg_evs)} 篇）</b>"
                     f"<p>对所有初判可收录的论文派独立复核员核对原文，拦截拔高表述。{sample}</p></div>")
    # 3. 学者头衔多轮网页核实
    W = _web_counts(D)
    kept_recs = [r for r in W["all"] if W["rec_kind"](r) == "kept"]
    if kept_recs:
        names = list(dict.fromkeys(r.get("name") for r in kept_recs if r.get("name")))
        cards.append(f"<div class='dec-card'><b>学者头衔主动网页核实（核实 {len(names)} 位）</b>"
                     f"<p>对本地名单未命中但高被引的作者发起多轮检索与网页正文读取，确认如 {esc('、'.join(names[:4]))} 等学者的头衔与出处。</p></div>")
    # 4. 开源生态核实与同名撞车拦截
    eco_v = sum(len(((p.get("ecosystem") or {}).get("verified") or [])) for p in D["papers"])
    eco_r = sum(len(((p.get("ecosystem") or {}).get("rejected") or [])) for p in D["papers"])
    if eco_v or eco_r:
        cards.append(f"<div class='dec-card'><b>开源生态核查与同名排除（确认 {eco_v} 项 · 排除 {eco_r} 项）</b>"
                     f"<p>逐一读取高星仓库 README 并经独立开源复核，确认真实生态仓库并剔除高星同名无关项目。</p></div>")
    # 5. 跨版本论文去重
    dedup_n = sum(int(p.get("dedup_removed") or 0) for p in D["papers"])
    if dedup_n:
        cards.append(f"<div class='dec-card'><b>跨版本论文去重（归并 {dedup_n} 篇重复记录）</b>"
                     f"<p>对 Semantic Scholar 与 OpenAlex 检索结果按 arXiv 号、正式 DOI、规范化标题及跨版本近重复归并，避免同一论文重复计条。</p></div>")
    if not cards:
        return ""
    return f"<h3 style='margin-top:18px'>关键自主决策摘要</h3><div class='dec-grid'>{''.join(cards)}</div>"


def render(run_dir, out_name: str = "report.html") -> Path:
    D = load(Path(run_dir))
    t, papers, ev = D["teacher"], D["papers"], D["ev"]
    sch = _scholars(D)
    deep = sum(p.get("deep_read") or 0 for p in papers)
    core_n = sum(1 for e in ev if _key(e.get("label")) in ("adoption", "extension", "positive_eval"))
    indep_core_n = sum(1 for e in ev if _key(e.get("label")) in ("adoption", "extension", "positive_eval") and not e.get("non_independent"))
    when = (D["started"] or "").replace("T", " ")[:16]
    meta = "　·　".join(x for x in (f"运行时间 {esc(when)}" if when else "", f"时间范围 {esc(D['cfg'].get('time_window'))}" if D["cfg"].get("time_window") else "",
                                   f"运行编号 {esc(D['run_id'])}") if x)
    base_credit = _has_baseline_credit(D)
    ev_stat_label = "有效引用"
    find_note = (f"有效引用共 {len(ev)} 篇，其中核心实质性引用（直接采用、扩展改进、明确正面评价）{core_n} 篇（独立引用 {indep_core_n} 篇），"
                 "复用数据/资源与作为对比基准均单独归类，不混作正面评价，全部经独立复核通过。只统计精读过的论文。"
                 if base_credit else "有效引用指引用论文直接采用、扩展改进、明确正面评价或复用了代表作，并经独立复核通过。只统计精读过的论文。")
    filt_note = ("精读后判为背景提及、指出局限或无法判断的论文，按结论分组。理由是分析员原文。"
                 if base_credit else "精读后判为基线、背景、指出局限或无法判断的论文，按结论分组。理由是分析员原文。")
    filter_js = """<script>
document.querySelectorAll('.ev-toolbar').forEach(tb => {
  const scope = document.getElementById(tb.dataset.scope);
  if (!scope) return;
  let fcat = 'all', fvip = false, findep = false, fq = '';
  const apply = () => {
    const active = (fcat !== 'all' || fvip || findep || fq !== '');
    let shown = 0;
    scope.querySelectorAll('.ev').forEach(card => {
      const ok = (fcat === 'all' || card.dataset.cat === fcat)
        && (!fvip || card.dataset.vip === '1')
        && (!findep || card.dataset.indep === '1')
        && (!fq || (card.dataset.q || '').includes(fq));
      card.classList.toggle('ev-hidden', !ok);
      if (ok) shown++;
    });
    scope.querySelectorAll('details.ev-fold').forEach(det => {
      if (active) {
        const hasVis = !!det.querySelector('.ev:not(.ev-hidden)');
        det.open = hasVis;
        det.style.display = hasVis ? '' : 'none';
      } else {
        det.style.display = '';
        det.open = false;
      }
    });
    const emp = scope.querySelector('.ev-empty');
    if (emp) emp.style.display = shown === 0 ? 'block' : 'none';
  };
  tb.addEventListener('click', e => {
    const b = e.target.closest('.ev-fbtn');
    if (!b) return;
    if (b.dataset.fcat) {
      fcat = b.dataset.fcat;
      tb.querySelectorAll('[data-fcat]').forEach(x => x.classList.toggle('on', x === b));
    } else if (b.dataset.fvip) {
      fvip = !fvip; b.classList.toggle('on', fvip);
    } else if (b.dataset.findep) {
      findep = !findep; b.classList.toggle('on', findep);
    }
    apply();
  });
  const inp = tb.querySelector('.ev-q');
  if (inp) inp.addEventListener('input', () => { fq = (inp.value || '').trim().toLowerCase(); apply(); });
});
</script>"""
    page = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(t.get('name'))} · 代表作引用调研</title><style>{CSS}</style></head><body>
<nav><div><a href="#find">主要发现</a><a href="#people">知名学者的引用</a><a href="#papers">有效引用</a><a href="#filtered">未收录的精读论文</a><a href="#method">方法与范围</a><a href="#limits">局限与未知</a><a href="#appendix">附录</a></div></nav>
<main>
<p class="eyebrow">代表作引用调研</p>
<h1>{esc(t.get('name'))}</h1>
<p class="lede">{esc(t.get('label') or t.get('affiliation') or '')}{('　指令：' + esc(D['instruction'])) if D['instruction'] else ''}</p>
<p class="meta">{meta}</p>
<div class="stats"><div><b>{len(papers)}</b><span>代表作</span></div><div><b>{_num(sum(p.get('merged') or 0 for p in papers))}</b><span>引用论文</span></div>{f"<div><b>{_num(sum(p.get('readable') or 0 for p in papers))}</b><span>{'可分析' if any(p.get('out_of_scope_not_located') is not None for p in papers) else '取到全文'}</span></div>" if any(_scope_new(p) for p in papers) else ""}
<div><b>{deep}</b><span>精读</span></div><div><b>{len(ev)}</b><span>{ev_stat_label}</span></div><div><b>{indep_core_n}</b><span>独立核心引用</span></div><div><b>{len(sch)}</b><span>头衔学者</span></div></div>
<h2 id="find">主要发现</h2>
{_findings(D)}
<p class="small">{find_note}</p>
{_decision_highlights(D)}
<h2 id="people">知名学者的引用</h2>
{_people(D)}
<h2 id="papers">有效引用</h2>
{''.join(_paper(D, p) for p in papers) or '<p>没有代表作数据。</p>'}
<h2 id="filtered">未收录的精读论文</h2>
<p class="small">{filt_note}</p>
{_filtered(D)}
<h2 id="method">方法与范围</h2>
{_method(D)}
<h2 id="limits">局限与未知</h2>
{_limits(D)}
<h2 id="appendix">附录</h2>
{_appendix(D)}
</main>{filter_js}</body></html>"""
    out = Path(run_dir) / out_name
    out.write_text(page, encoding="utf-8")
    return out


if __name__ == "__main__":
    # 重新生成旧运行的报告：写到 report_v2.html，绝不覆盖运行时生成的原始 report.html（原始输出要保留）
    for d in sys.argv[1:]:
        print(render(d, "report_v2.html"))
