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
    # 参考文献切分：编号式 [n] 或逐块
    parts = re.split(r"(?=\[\d{1,3}\]\s)", rt) if re.search(r"\[\d{1,3}\]\s", rt) else refs_text
    for k, ptxt in enumerate(parts):
        if ptxt.strip():
            doc.refs[f"ref{k}"] = ptxt.strip()[:600]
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


def locate(doc: Doc, patterns: list[str], first_author: str, year: int, short_name: str) -> dict:
    """返回 {ref, marker, occurrences: [...] }。"""
    rx = re.compile("|".join(patterns), re.I)
    ref_id = next((k for k, v in doc.refs.items() if rx.search(v)), None)
    info = {"ref_id": ref_id, "ref_text": doc.refs.get(ref_id, ""), "marker": None, "occurrences": []}
    occ = info["occurrences"]
    name_rx = re.compile(re.escape(short_name), re.I) if short_name else None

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
                if f'#{ref_id}"' in t["raw"] or (name_rx and any(name_rx.search(r) for r in t["rows"])):
                    rows = [r for r in t["rows"] if (name_rx and name_rx.search(r))] or t["rows"][:3]
                    occ.append({"occ": f"o{len(occ) + 1}", "kind": "table", "para": None, "section": t["section"],
                                "sentence": "表格行：" + " / ".join(rows[:8])[:2000],
                                "paragraph": ("表题：" + t["caption"])[:2000]})
    else:
        ref_txt = info["ref_text"]
        num = re.match(r"\[(\d{1,3})\]", ref_txt or "")
        if num:
            n = int(num.group(1))
            info["marker"] = f"[{n}]"
            for p in doc.paras:
                hits = [m for m in re.finditer(r"\[([0-9,;\s–\-]+)\]", p["text"]) if n in _expand_nums(m.group(1))]
                if hits:
                    sents = [s for s in split_sentences(p["text"]) if any(h.group(0) in s for h in hits)]
                    add("cite", p, " … ".join(sents) or p["text"])
        elif first_author:
            info["marker"] = f"{first_author} et al., {year}"
            ay = re.compile(rf"{re.escape(first_author)}\s+(?:et\s+al\.?|and\s+\w+)[,\s]*\(?\s*{year}[a-z]?", re.I)
            for p in doc.paras:
                if ay.search(p["text"]):
                    sents = [s for s in split_sentences(p["text"]) if ay.search(s)]
                    add("cite", p, " … ".join(sents) or p["text"])
    # 方法名的直接提及（不带引用标记的段落）
    if name_rx:
        cited = {o["para"] for o in occ}
        for p in doc.paras:
            if p["i"] not in cited and name_rx.search(p["text"]):
                sents = [s for s in split_sentences(p["text"]) if name_rx.search(s)]
                add("mention", p, " … ".join(sents) or p["text"])
    return info
