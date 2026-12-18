"""全文解析与引用定位：arXiv HTML（LaTeXML）优先，PDF（PyMuPDF）兜底。

输出带位置的引用语境：章节路径、段落序号、所在句、完整段落；另记录表格与正文中对方法名的直接提及。
"""
from __future__ import annotations

import html as htmllib
import re
from dataclasses import dataclass, field

SENT = "⟦CITE⟧"


def strip_tags(s: str) -> str:
    s = re.sub(r"<math.*?</math>", " ", s, flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    return " ".join(htmllib.unescape(s).split())


def split_sentences(text: str) -> list[str]:
    protected = re.sub(r"\b(et al|e\.g|i\.e|cf|Fig|Tab|Eq|vs|resp)\.", lambda m: m.group(0).replace(".", "§"), text)
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z\[(⟦])", protected)
    return [p.replace("§", ".").strip() for p in parts if p.strip()]


@dataclass
class Doc:
    kind: str                       # arxiv_html | pdf
    url: str
    version: str
    paras: list[dict] = field(default_factory=list)   # {i, section, text, raw}
    refs: dict[str, str] = field(default_factory=dict)
    authors_block: str = ""
    full_text: str = ""
    tables: list[dict] = field(default_factory=list)  # {i, caption, text}

    def section_text(self, keyword: str, limit=5000) -> str:
        kw = keyword.lower()
        out = [f"[{p['i']}] {p['text']}" for p in self.paras if kw in p["section"].lower()]
        return ("\n".join(out))[:limit] or f"未找到标题含“{keyword}”的章节。可用章节：" + "；".join(self.sections()[:30])

    def sections(self) -> list[str]:
        return list(dict.fromkeys(p["section"] for p in self.paras if p["section"]))

    def neighbors(self, i: int, k: int = 2, limit=4000) -> str:
        lo, hi = max(0, i - k), min(len(self.paras), i + k + 1)
        return "\n".join(f"[{p['i']}]（{p['section']}）{p['text']}" for p in self.paras[lo:hi])[:limit]

    def search(self, pattern: str, n=8, width=220) -> list[str]:
        out = []
        try:
            rx = re.compile(pattern, re.I)
        except re.error:
            rx = re.compile(re.escape(pattern), re.I)
        for m in rx.finditer(self.full_text):
            out.append(self.full_text[max(0, m.start() - width): m.end() + width])
            if len(out) >= n:
                break
        return out


# ---------------- arXiv HTML ----------------

def parse_arxiv_html(html: str, url: str) -> Doc:
    m = re.search(r"/html/([\w.\-/]+?)(v\d+)?/?$", url)
    version = f"arXiv:{m.group(1)}{m.group(2) or ''}（HTML）" if m else url
    body_start = html.find("ltx_page_content")
    bib_start = html.find('class="ltx_bibliography')
    main = html[body_start: bib_start if bib_start > 0 else len(html)]
    doc = Doc("arxiv_html", url, version)

    heads = [(h.start(), int(h.group(1)), strip_tags(h.group(2)))
             for h in re.finditer(r'<h([1-6])[^>]*class="ltx_title[^"]*"[^>]*>(.*?)</h\1>', main, re.S)]

    def path_at(pos):
        cur: dict[int, str] = {}
        for p, lvl, title in heads:
            if p > pos:
                break
            if lvl <= 1:
                continue
            cur = {k: v for k, v in cur.items() if k < lvl}
            cur[lvl] = title
        return " › ".join(cur[k] for k in sorted(cur))

    for i, pm in enumerate(re.finditer(r'<(p|div)[^>]*class="ltx_p"[^>]*>(.*?)</\1>', main, re.S)):
        raw = pm.group(2)
        doc.paras.append({"i": i, "section": path_at(pm.start()), "raw": raw, "text": strip_tags(raw)})
    for i, tm in enumerate(re.finditer(r'<figure[^>]*class="ltx_table[^"]*"[^>]*>(.*?)</figure>', main, re.S)):
        cap = re.search(r"<figcaption[^>]*>(.*?)</figcaption>", tm.group(1), re.S)
        rows = [strip_tags(r) for r in re.findall(r"<tr[^>]*>(.*?)</tr>", tm.group(1), re.S)]
        doc.tables.append({"i": i, "section": path_at(tm.start()), "caption": strip_tags(cap.group(1)) if cap else "",
                           "rows": rows, "raw": tm.group(1)})
    for bm in re.finditer(r'<li[^>]*id="(bib\.bib\d+)"[^>]*>(.*?)</li>', html, re.S):
        doc.refs[bm.group(1)] = strip_tags(bm.group(2))
    a = html.find('class="ltx_authors')
    if a > 0:
        a = html.find(">", a) + 1
        end = min(x for x in (html.find('class="ltx_abstract', a), html.find('class="ltx_section', a), a + 30000) if x > 0)
        doc.authors_block = strip_tags(html[a:end])[:4000]
    doc.full_text = "\n".join(p["text"] for p in doc.paras) + "\n" + "\n".join(
        t["caption"] + " " + " | ".join(t["rows"]) for t in doc.tables)
    return doc


# ---------------- PDF ----------------

KNOWN_HEADS = {"abstract", "introduction", "related work", "background", "method", "methods", "methodology",
               "approach", "experiments", "experiment", "experimental setup", "results", "evaluation",
               "discussion", "analysis", "conclusion", "conclusions", "limitations", "appendix"}


def parse_pdf(data: bytes, url: str) -> Doc:
    import fitz  # PyMuPDF
    pdf = fitz.open(stream=data, filetype="pdf")
    blocks = []
    for page in pdf:
        for b in page.get_text("blocks"):
            if b[6] != 0:
                continue
            t = re.sub(r"-\n(?=[a-z])", "", b[4])
            t = " ".join(t.split())
            if t:
                blocks.append(t)
    doc = Doc("pdf", url, f"PDF：{url}")
    doc.authors_block = " ".join(blocks[:15])[:4000]
    section, in_refs, refs_text = "", False, []
    for t in blocks:
        low = t.lower().strip(" .:")
        if re.fullmatch(r"(\d+\.?\s*)?(references|bibliography)", low):
            in_refs = True
            continue
        if in_refs:
            if re.fullmatch(r"(appendix|[a-h]\s+\w.{0,50})", low) and len(t) < 60 and not re.search(r"\d{4}", t):
                in_refs = False
            else:
                refs_text.append(t)
                continue
        head = re.fullmatch(r"(\d{1,2}(?:\.\d{1,2})*\.?)\s+([A-Z][^.]{2,60})", t)
        if (head and len(t) < 70) or (low in KNOWN_HEADS):
            section = t
            continue
        doc.paras.append({"i": len(doc.paras), "section": section, "raw": t, "text": t})
    rt = "\n".join(refs_text)
    # 参考文献切分：编号式 [n] 逐条；否则逐块。一块里常有多条参考文献，不能只留前 600 字（旧版这样截，
    # 列表后半段整段丢失，导致定位不到）；逐条最多留 1500 字，逐块最多留 8000 字。
    numbered = bool(re.search(r"\[\d{1,3}\]\s", rt))
    parts = re.split(r"(?=\[\d{1,3}\]\s)", rt) if numbered else refs_text
    for k, ptxt in enumerate(parts):
        if ptxt.strip():
            doc.refs[f"ref{k}"] = ptxt.strip()[:1500 if numbered else 8000]
    doc.full_text = "\n".join(p["text"] for p in doc.paras)
    return doc


# ---------------- 定位 ----------------

def _expand_nums(s: str) -> set[int]:
    out = set()
    for part in re.split(r"[,;]", s):
        part = part.strip()
        m = re.fullmatch(r"(\d+)\s*[–\-]\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if 0 < b - a < 50:
                out.update(range(a, b + 1))
        elif part.isdigit():
            out.add(int(part))
    return out


_NUM_BRACKET = re.compile(r"\[(\d{1,3})\]")
_NUM_DOT = re.compile(r"(?<![\d.\w])(\d{1,3})\.\s+(?=[A-Z])")
_ENTRY_START = re.compile(r"(?:\[\d{1,3}\]\s*|(?<![\d.\w])\d{1,3}\.\s+(?=[A-Z]))")
_YEAR_RE = re.compile(r"\b(?:19\d{2}|20\d{2})\b")
_STOP_SHORT = {"the", "for", "and", "with", "from", "this", "that", "his", "her", "our", "its", "are", "was", "has", "can", "use", "via"}


def _is_short_upper(pat: str) -> bool:
    """短全大写英文缩写（如 HIS、GMN）：需要词边界且区分大小写，防止误配英文普通词（如 his/this）。"""
    p = pat.strip()
    return 2 <= len(p) <= 4 and p.isalpha() and p.isupper()


def _pat_to_regex(pat: str) -> re.Pattern:
    """把一条匹配模式编译为带合理词边界的正则（兼容已转义正则或纯文本模式）。"""
    p = (pat or "").strip()
    raw = re.sub(r"\\([^A-Za-z0-9_])", r"\1", p)
    if _is_short_upper(raw):
        return re.compile(rf"(?<![A-Za-z0-9]){re.escape(raw)}(?![A-Za-z0-9])")
    # 对纯字母数字短词加词边界，避免短词嵌在长词中间
    if len(raw) <= 6 and re.fullmatch(r"[A-Za-z0-9\-]+", raw):
        return re.compile(rf"(?<![A-Za-z0-9]){p}(?![A-Za-z0-9])", re.I)
    return re.compile(p, re.I)


def _is_strong_pattern(pat: str, short_name: str) -> bool:
    """区分强模式（专属简称或较长标题主干）与宽模式（如仅有 3-4 个普通领域词的短语）。"""
    raw = re.sub(r"\\([^A-Za-z0-9_])", r"\1", (pat or "").strip())
    if short_name and raw.lower() == short_name.strip().lower():
        return len(raw) >= 4 or ("-" in raw) or any(ch.isdigit() for ch in raw)
    words = re.findall(r"[A-Za-z0-9\-]+", raw)
    if len(words) >= 5:
        return True
    if any(("-" in w and len(w) >= 5) or any(ch.isdigit() for ch in w) for w in words):
        return True
    return False


def _filter_mention_patterns(patterns: list[str], short_name: str) -> list[str]:
    """正文“方法名或标题直接提及”检索词：保留简称与标题短语，但剔除属于更长标题尾部子串的宽泛主题词。"""
    cleaned = []
    raws = [re.sub(r"\\([^A-Za-z0-9_])", r"\1", (p or "").strip()) for p in (patterns or []) if (p or "").strip()]
    for p, raw in zip((p for p in (patterns or []) if (p or "").strip()), raws):
        low = raw.lower()
        if low in _STOP_SHORT:
            continue
        # 若 p 是某更长模式的非开头真子串且词数 <= 4（如 "... for Chinese Short Text Matching" 的后半段），不拿去做无引用的正文提及
        is_tail_sub = any(
            len(other) > len(raw) + 4 and low in other.lower() and not other.lower().startswith(low)
            for other in raws
        )
        if is_tail_sub and len(re.findall(r"[A-Za-z0-9\-]+", raw)) <= 4 and not _is_strong_pattern(p, short_name):
            continue
        cleaned.append(p)
    out = []
    if short_name and short_name.strip():
        sn = short_name.strip()
        if sn.lower() not in _STOP_SHORT or _is_short_upper(sn):
            out.append(re.escape(sn))
    for p in cleaned:
        if p not in out:
            out.append(p)
    return out


def _entry_num(text: str, pos: int) -> int | None:
    """参考文献条目的编号：从标题位置往前 500 字内找最近的 “[n]” 或行首式 “n. ”。"""
    win = text[max(0, pos - 500):pos]
    cands = [(m.start(), int(m.group(1))) for m in _NUM_BRACKET.finditer(win)]
    cands += [(m.start(), int(m.group(1))) for m in _NUM_DOT.finditer(win)]
    return max(cands)[1] if cands else None


def _bib_like(text: str, pos: int, surnames: list[str]) -> bool:
    """标题前 300 字内出现代表作的至少两位作者姓氏（单作者时一位），说明这里是参考文献条目，不是正文引用。"""
    if not surnames:
        return False
    win = text[max(0, pos - 300):pos]
    hit = sum(1 for s in surnames if re.search(rf"\b{re.escape(s)}\b", win, re.I))
    return hit >= min(2, len(surnames))


def _extract_entry_window(text: str, start: int, end: int) -> tuple[str, str]:
    """从参考文献文本中截取包含 [start:end] 的单条条目，返回 (作者前缀段, 完整条目窗口)。"""
    pre = text[max(0, start - 380):start]
    # 找最近的条目起始标记（编号或换行）
    starts = [m.end() for m in _ENTRY_START.finditer(pre)]
    if starts:
        seg_pre = pre[max(starts):]
    else:
        nl = pre.rfind("\n")
        seg_pre = pre[nl + 1:] if nl >= 0 else pre
    post = text[end:min(len(text), end + 280)]
    m_next = _ENTRY_START.search(post)
    seg_post = post[:m_next.start()] if m_next else post
    return seg_pre, seg_pre + text[start:end] + seg_post


def _first_author_chunk(seg_pre: str) -> str:
    """从单条参考文献作者前缀里切出“第一位作者”片段（如 'Lyu, B.; Chen, L.' -> 'Lyu, B.'）。"""
    s = seg_pre.strip()
    if not s:
        return ""
    # 按分号、and、& 先切首位作者
    s1 = re.split(r"\s*;\s*|\s+and\s+|\s*&\s*", s, maxsplit=1, flags=re.I)[0]
    # 处理逗号：兼容 'Chen, L., Zhao, Y.'（第一个逗号后是缩写首字母）与 'Lu Chen, Yanbin Zhao'
    parts = [x.strip() for x in s1.split(",")]
    if len(parts) >= 2 and re.fullmatch(r"(?:[A-Z]\.?\s*){1,3}", parts[1]):
        return (parts[0] + ", " + parts[1]).strip()
    return parts[0].strip()


def _ref_entry_score(text: str, m: re.Match, pat: str, first_author: str, year: int | None,
                     surnames: list[str], short_name: str) -> int:
    """评估某条参考文献匹配的可信度；<=0 表示不满足“标题 + 作者姓氏或年份”收紧条件或命中同组他文。"""
    seg_pre, entry = _extract_entry_window(text, m.start(), m.end())
    fa_ok = bool(first_author and re.search(rf"\b{re.escape(first_author)}\b", entry, re.I))
    any_au = fa_ok or any(re.search(rf"\b{re.escape(s)}\b", entry, re.I) for s in surnames)
    yrs = [int(y) for y in _YEAR_RE.findall(entry)]
    yr_exact = bool(year and year in yrs)
    yr_near = bool(year and any(abs(y - year) <= 1 for y in yrs))
    # 必须同时对上标题以及作者姓氏或年份之一
    if not (any_au or yr_exact):
        return 0
    strong = _is_strong_pattern(pat, short_name)
    # 编号清晰的条目：如果首位作者明显不是目标论文第一作者，拦截同课题组的另一篇论文（如 GMN 误配 LET [22]）
    if first_author and seg_pre.strip():
        lead = _first_author_chunk(seg_pre)
        # 仅当 seg_pre 看起来确实以作者名开头（短且像姓名，不含上一条的期刊/arXiv 残留）时执行首位作者约束
        looks_like_author_start = bool(lead) and len(lead) <= 40 and not re.search(r"https?://|arxiv|proceedings|conference|journal|pp\.|\d{4}", lead, re.I)
        if looks_like_author_start and not re.search(rf"\b{re.escape(first_author)}\b", lead, re.I):
            # 首位作者对不上：只有命中极强标题（>=5 词或带连字符/数字的专属简称）且年份不冲突才允许放行
            if not strong or (yrs and not yr_exact):
                return 0
    # 宽模式且条目里出现明确冲突年份（不含目标年）→ 拒绝
    if not strong and yrs and not yr_exact:
        return 0
    score = 1
    if strong:
        score += 4
    if fa_ok:
        score += 3
    elif any_au:
        score += 1
    if yr_exact:
        score += 3
    elif yr_near:
        score += 1
    return score


def _best_ref_match(text: str, pat_list: list[tuple[str, re.Pattern]], first_author: str,
                    year: int | None, surnames: list[str], short_name: str) -> re.Match | None:
    """在参考文献文本中挑选同时对上标题与作者/年份的最高分匹配。"""
    best_score, best_m = 0, None
    for pat, rx in pat_list:
        for m in rx.finditer(text):
            sc = _ref_entry_score(text, m, pat, first_author, year, surnames, short_name)
            if sc > best_score:
                best_score, best_m = sc, m
    return best_m


def _find_all_matches(text: str, rxs: list[re.Pattern]) -> list[re.Match]:
    hits = []
    for rx in rxs:
        hits.extend(rx.finditer(text))
    hits.sort(key=lambda m: m.start())
    return hits


def locate(doc: Doc, patterns: list[str], first_author: str, year: int, short_name: str,
           authors: list[str] | None = None) -> dict:
    """返回 {ref_id, ref_text, marker, occurrences: [...], bib_paras: [...] }。
    authors：代表作全部作者姓名，用来认出混进正文的参考文献条目并收紧参考文献匹配。"""
    raw_pats = [p for p in (patterns or []) if (p or "").strip()]
    if not raw_pats and short_name:
        raw_pats = [re.escape(short_name)]
    pat_list = [(p, _pat_to_regex(p)) for p in raw_pats]
    surnames = list(dict.fromkeys(a.split()[-1] for a in (authors or []) if a and a.split()))
    if first_author and first_author not in surnames:
        surnames.insert(0, first_author)

    # 在 doc.refs 中收紧匹配：必须同时对上标题与作者姓氏或年份之一，取最高分条目
    best_ref_id, best_ref_sc = None, 0
    for k, v in doc.refs.items():
        for pat, rx in pat_list:
            for m in rx.finditer(v):
                sc = _ref_entry_score(v, m, pat, first_author, year, surnames, short_name)
                if sc > best_ref_sc:
                    best_ref_sc, best_ref_id = sc, k
    ref_id = best_ref_id
    info = {"ref_id": ref_id, "ref_text": doc.refs.get(ref_id, ""), "marker": None, "occurrences": [], "bib_paras": []}
    occ = info["occurrences"]
    mention_pats = _filter_mention_patterns(raw_pats, short_name)
    mention_rxs = [_pat_to_regex(p) for p in mention_pats]
    short_rx = _pat_to_regex(re.escape(short_name)) if (short_name and (short_name.strip().lower() not in _STOP_SHORT or _is_short_upper(short_name))) else None

    def add(kind, p, sentence, extra=None):
        occ.append({"occ": f"o{len(occ) + 1}", "kind": kind, "para": p["i"], "section": p["section"] or "（未识别章节）",
                    "sentence": sentence[:4000], "paragraph": p["text"][:12000]} | (extra or {}))

    if doc.kind == "arxiv_html":
        if ref_id:
            info["marker"] = f"#{ref_id}"
            cite_rx = re.compile(r'<cite[^>]*>(?:(?!</cite>).)*?href="#' + re.escape(ref_id) + r'"(?:(?!</cite>).)*?</cite>', re.S)
            for p in doc.paras:
                if f'#{ref_id}"' not in p["raw"]:
                    continue
                marked = strip_tags(cite_rx.sub(lambda m: SENT + strip_tags(m.group(0)), p["raw"]))
                sents = [s for s in split_sentences(marked) if SENT in s]
                add("cite", p, " … ".join(s.replace(SENT, "") for s in sents) or p["text"])
            for t in doc.tables:
                if f'#{ref_id}"' in t["raw"] or (mention_rxs and any(any(rx.search(r) for rx in mention_rxs) for r in t["rows"])):
                    rows = [r for r in t["rows"] if (mention_rxs and any(rx.search(r) for rx in mention_rxs))] or t["rows"][:3]
                    occ.append({"occ": f"o{len(occ) + 1}", "kind": "table", "para": None, "section": t["section"],
                                "sentence": "表格行：" + " / ".join(rows[:8])[:2000],
                                "paragraph": ("表题：" + t["caption"])[:2000]})
    else:
        # 1) 参考文献编号：先在参考文献区用收紧规则找代表作条目；参考文献标题没识别时，条目会混进正文段落，
        #    用“标题前 300 字内出现代表作至少两位作者姓氏（单作者一位）”认出并排除（不当作引用处），有编号则借该编号定位正文。
        n, n_via = None, ""
        refs_all = "\n".join(doc.refs.values())
        m = _best_ref_match(refs_all, pat_list, first_author, year, surnames, short_name)
        if m and (len(_NUM_BRACKET.findall(refs_all)) >= 3 or len(_NUM_DOT.findall(refs_all)) >= 3):
            n = _entry_num(refs_all, m.start())
            n_via = "参考文献编号" if n is not None else ""
        bib_paras = set()
        bib_rxs = [rx for _, rx in pat_list] + ([short_rx] if short_rx else [])
        for p in doc.paras:
            for mm in _find_all_matches(p["text"], bib_rxs):
                if _bib_like(p["text"], mm.start(), surnames):
                    bib_paras.add(p["i"])
                    if n is None:
                        bm = _best_ref_match(p["text"], pat_list, first_author, year, surnames, short_name)
                        if bm and _bib_like(p["text"], bm.start(), surnames):
                            cand_n = _entry_num(p["text"], bm.start())
                            if cand_n is not None:
                                n = cand_n
                                n_via = "参考文献编号（条目混在正文里）"
                    break
        # 若参考文献条目被 PyMuPDF 拆成相邻两个文本块（如第二行是小写续行或书目信息），将紧随 bib_paras 的续行块一并排除
        if bib_paras:
            by_i = {p["i"]: p["text"] for p in doc.paras}
            for bi in list(bib_paras):
                nxt = by_i.get(bi + 1, "").strip()
                if nxt and len(nxt) < 350 and (nxt[0].islower() or re.search(r"\b(?:arXiv|Proceedings|EMNLP|ACL|AAAI|NeurIPS|ICLR|ICML|IEEE|doi:|pp\.|vol\.)\b", nxt, re.I)):
                    bib_paras.add(bi + 1)
        info["bib_paras"] = sorted(bib_paras)

        def numbered(k: int, via: str) -> int:
            got = 0
            for p in doc.paras:
                if p["i"] in bib_paras:
                    continue
                hits = [h for h in re.finditer(r"\[([0-9,;\s–\-]+)\]", p["text"]) if k in _expand_nums(h.group(1))]
                if hits:
                    sents = [s for s in split_sentences(p["text"]) if any(h.group(0) in s for h in hits)]
                    add("cite", p, " … ".join(sents) or p["text"], {"via": via})
                    got += 1
            return got

        if n is not None and numbered(n, n_via):
            info["marker"] = f"[{n}]"
        elif first_author:
            # 2) 作者 + 年份（支持多年份并列如 “Zhang et al., 2024b, 2023”，支持 “X and Y” / “X & Y”；
            #    不采用“作者 et al. [编号]”兜底，避免常见姓氏误配他人论文）
            # 同一篇代表作各家写的年份可能不同（如 arXiv 2024 / 会议 2025、期刊在线 2009 / 刊出 2010）。
            # 以本文参考文献条目里写的年份为准（含 a/b 后缀：2024a 与 2024b 是同一作者的两篇不同论文，必须对上）；
            # 没找到参考文献条目时退回代表作年份（后缀不限，与旧行为一致）
            ref_years = sorted({(y, suf) for y, suf in re.findall(r"\b((?:19|20)\d{2})([a-z]?)\b", info.get("ref_text") or "")
                                if year and abs(int(y) - int(year)) <= 2})
            # 条目里同一年既有带后缀的（2025b，作者年份制的消歧写法）又有不带的（多半是会议名里的年份，如 ACL 2025）：只认带后缀的
            ref_years = [(y, suf) for y, suf in ref_years if suf or not any(y2 == y and s2 for y2, s2 in ref_years)]
            if ref_years:
                yr = "(?:" + "|".join(f"{y}{suf}" if suf else f"{y}(?![a-z])" for y, suf in ref_years) + ")"
                ylabel = "/".join(f"{y}{suf}" for y, suf in ref_years)
            else:
                yr = f"{year}[a-z]?" if year else ""
                ylabel = str(year) if year else ""
            info["marker"] = f"{first_author} et al., {ylabel}" if ylabel else f"{first_author} et al."
            fa = re.escape(first_author)
            if year:
                if len(surnames) == 1:
                    ay = re.compile(rf"\b{fa}(?:\s+(?:et\s+al\.?|and\s+[A-Z][\w'’\-]+|&\s*[A-Z][\w'’\-]+))?\s*,?\s*\(?\s*"
                                    rf"(?:\d{{4}}[a-z]?\s*[,;]\s*){{0,4}}{yr}\b", re.I)
                else:
                    ay = re.compile(rf"\b{fa}\s+(?:et\s+al\.?|and\s+[A-Z][\w'’\-]+|&\s*[A-Z][\w'’\-]+)\s*,?\s*\(?\s*"
                                    rf"(?:\d{{4}}[a-z]?\s*[,;]\s*){{0,4}}{yr}\b", re.I)
                for p in doc.paras:
                    if p["i"] not in bib_paras and ay.search(p["text"]):
                        sents = [s for s in split_sentences(p["text"]) if ay.search(s)]
                        add("cite", p, " … ".join(sents) or p["text"], {"via": "按作者与年份匹配"})
    # 方法名或标题短语的直接提及（不带引用标记的段落；跳过参考文献条目）
    if mention_rxs:
        cited = {o["para"] for o in occ}
        skip = set(info.get("bib_paras") or [])
        for p in doc.paras:
            if p["i"] in cited or p["i"] in skip:
                continue
            ms = [mm for mm in _find_all_matches(p["text"], mention_rxs) if not _bib_like(p["text"], mm.start(), surnames)]
            if ms:
                sents = [s for s in split_sentences(p["text"]) if any(rx.search(s) for rx in mention_rxs)]
                add("mention", p, " … ".join(sents) or p["text"])
    return info


def _snorm(s: str) -> str:
    import unicodedata
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", s or "").lower())


def relocate_by_sentences(doc: Doc, info: dict, sentences: list[str]) -> int:
    """定位器没找到引用处时，用 S2 给的引用原句在全文里反查所在段落与章节（纯文本匹配，不调模型）。
    取原句规范化后中段 40 字符作探针，命中且不是参考文献条目的段落记为一处引用（via=按 S2 原句反查定位）。
    返回新增处数。"""
    occ = info.setdefault("occurrences", [])
    skip = set(info.get("bib_paras") or [])
    have = {o.get("para") for o in occ}
    paras = [(p, _snorm(p.get("text", ""))) for p in doc.paras if p.get("i") not in skip]
    added = 0
    for s in sentences or []:
        n = _snorm(s)
        if len(n) < 30:
            continue
        mid = len(n) // 2
        probes = [n[max(0, mid - 20):mid + 20], n[:40]]
        for p, pn in paras:
            if p["i"] in have or not any(pr and pr in pn for pr in probes):
                continue
            sent = next((x for x in split_sentences(p["text"]) if any(pr[:24] in _snorm(x) for pr in probes)), s)
            occ.append({"occ": f"o{len(occ) + 1}", "kind": "cite", "para": p["i"], "section": p.get("section") or "（未识别章节）",
                        "sentence": sent[:4000], "paragraph": p["text"][:12000], "via": "按 S2 原句反查定位"})
            have.add(p["i"])
            added += 1
            break
    if added and not info.get("marker"):
        info["marker"] = "S2 原句"
    return added

