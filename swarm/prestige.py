"""头衔名单：从官方或公开页面抓取并本地缓存，按姓名（含中文/拼音双键）比对作者；被引/h 指数只用于打“疑似”标记。"""
from __future__ import annotations

import html as htmllib
import json
import logging
import os
import pickle
import re
import time

log = logging.getLogger(__name__)
import unicodedata
from functools import lru_cache
from pathlib import Path

from .net import Net

ROOT = Path(__file__).resolve().parent.parent
LIST_DIR = ROOT / "data" / "lists"
MANUAL_DIR = ROOT / "data" / "lists_manual"  # 用户手动下载的官方名录原始文件（本地保留，不进仓库）
EXTRA_DIR = ROOT / "data" / "lists_extra"  # 由 scripts/lists/ 生成的补充名单（官网全量、Wikidata、维基列表页）
CACHE_PKL = ROOT / "cache" / "prestige_index.pkl"
_PKL_VER = 2

_CJK_RX = re.compile(r"[\u4e00-\u9fff·]{2,6}")
_PAREN_RX = re.compile(r"\(.*?\)")
_NON_NAME_RX = re.compile(r"[^a-z\s\-]")
_HYPHEN_GIVEN_RX = re.compile(r"^[A-Za-z]{1,6}-[A-Za-z]{1,6}\s+")
_NON_ALPHA_RX = re.compile(r"[^a-z]")
_NON_WORD_RX = re.compile(r"\W+")

# 每个来源：(抓取 URL, 报告中给人点击核对的页面 URL, 抓取类型 text/json)
SOURCES: dict[str, tuple[str, str, str]] = {
    "ACL Fellow": (
        "https://aclweb.org/aclwiki/ACL_Fellows",
        "https://aclweb.org/aclwiki/ACL_Fellows",
        "text",
    ),
    "AAAI Fellow": (
        "https://aaai.org/about-aaai/aaai-awards/the-aaai-fellows-program/elected-aaai-fellows/",
        "https://aaai.org/about-aaai/aaai-awards/the-aaai-fellows-program/elected-aaai-fellows/",
        "text",
    ),
    "图灵奖": (
        "https://en.wikipedia.org/w/api.php?action=parse&page=Turing_Award&prop=wikitext&format=json&formatversion=2",
        "https://en.wikipedia.org/wiki/Turing_Award",
        "json",
    ),
    "ACM Fellow": (
        "https://en.wikipedia.org/w/api.php?action=parse&page=List_of_fellows_of_the_Association_for_Computing_Machinery&prop=wikitext&format=json&formatversion=2",
        "https://en.wikipedia.org/wiki/List_of_fellows_of_the_Association_for_Computing_Machinery",
        "json",
    ),
    "ISCA Fellow": (
        "https://www.isca-speech.org/ISCA-Fellow-Program",
        "https://www.isca-speech.org/ISCA-Fellow-Program",
        "text",
    ),
    "CCF 会士": (
        "https://zh.wikipedia.org/w/api.php?action=parse&page=%E4%B8%AD%E5%9B%BD%E8%AE%A1%E7%AE%97%E6%9C%BA%E5%AD%A6%E4%BC%9A%E4%BC%9A%E5%A3%AB%E5%88%97%E8%A1%A8&prop=wikitext&format=json&formatversion=2",
        "https://zh.wikipedia.org/wiki/%E4%B8%AD%E5%9B%BD%E8%AE%A1%E7%AE%97%E6%9C%BA%E5%AD%A6%E4%BC%9A%E4%BC%9A%E5%A3%AB%E5%88%97%E8%A1%A8",
        "json",
    ),
    "中科院信息学部院士": (
        "https://casad.cas.cn/ysxx2022/ysmd/xxjs/",
        "https://casad.cas.cn/ysxx2022/ysmd/xxjs/",
        "text",
    ),
    "工程院信息学部院士": (
        "https://www.cae.cn/cae/html/main/col53/column_53_xb2.html",
        "https://www.cae.cn/cae/html/main/col53/column_53_xb2.html",
        "text",
    ),
    "美国 NAE 院士（CS）": (
        "https://en.wikipedia.org/w/api.php?action=parse&page=List_of_members_of_the_National_Academy_of_Engineering_(computer_science)&prop=wikitext&format=json&formatversion=2",
        "https://en.wikipedia.org/wiki/List_of_members_of_the_National_Academy_of_Engineering_(computer_science)",
        "json",
    ),
    "美国 NAS 院士（CS）": (
        "https://en.wikipedia.org/w/api.php?action=parse&page=List_of_members_of_the_National_Academy_of_Sciences_(computer_and_information_sciences)&prop=wikitext&format=json&formatversion=2",
        "https://en.wikipedia.org/wiki/List_of_members_of_the_National_Academy_of_Sciences_(computer_and_information_sciences)",
        "json",
    ),
    "IJCAI 卓越研究奖": (
        "https://ijcai.org/awards/",
        "https://ijcai.org/awards/",
        "text",
    ),
    "SIGIR Academy": (
        "https://sigir.org/awards/sigir-academy/",
        "https://sigir.org/awards/sigir-academy/",
        "text",
    ),
    "IEEE Fellow": (
        "https://en.wikipedia.org/wiki/Category:Fellows_of_the_IEEE",
        "https://en.wikipedia.org/wiki/Category:Fellows_of_the_IEEE",
        "ieee_combo",
    ),
    "IAPR Fellow": (
        "https://iapr.org/fellows/chronological-list-of-iapr-fellows/",
        "https://iapr.org/fellows/chronological-list-of-iapr-fellows/",
        "text",
    ),
    "英国皇家工程院院士": (
        "Category:Fellows_of_the_Royal_Academy_of_Engineering",
        "https://en.wikipedia.org/wiki/Category:Fellows_of_the_Royal_Academy_of_Engineering",
        "wiki_cat",
    ),
    "哥德尔奖": (
        "https://en.wikipedia.org/w/api.php?action=parse&page=G%C3%B6del_Prize&prop=wikitext&format=json&formatversion=2",
        "https://en.wikipedia.org/wiki/G%C3%B6del_Prize",
        "json",
    ),
    "IEEE 冯·诺依曼奖": (
        "https://en.wikipedia.org/w/api.php?action=parse&page=IEEE_John_von_Neumann_Medal&prop=wikitext&format=json&formatversion=2",
        "https://en.wikipedia.org/wiki/IEEE_John_von_Neumann_Medal",
        "json",
    ),
    "IMU 算盘奖": (
        "https://en.wikipedia.org/w/api.php?action=parse&page=IMU_Abacus_Medal&prop=wikitext&format=json&formatversion=2",
        "https://en.wikipedia.org/wiki/IMU_Abacus_Medal",
        "json",
    ),
    # 以下来自 data/lists_manual/（用户手动下载的官方名录，2026-12-19；kind=manual 时第一项是本地文件名）
    "美国 NAE 院士": ("NAE_MemberDirectory.csv", "https://www.nae.edu/MemberDirectory.aspx", "manual"),
    "美国 NAS 院士": ("NAS_MemberDirectory.csv", "https://www.nasonline.org/membership/member-directory/", "manual"),
    "SPIE Fellow": ("SPIE_Fellows.csv", "https://spie.org/membership/member-recognition/spie-fellows/complete-list-of-spie-fellows", "manual"),
    "SIAM Fellow": ("SIAM_Fellows.csv", "https://www.siam.org/programs-initiatives/prizes-awards/fellows-program/fellows-directory/", "manual"),
    "AMS Fellow": ("AMS_Fellows.csv", "https://www.ams.org/cgi-bin/fellows/fellows.cgi", "manual"),
    "印度科学院院士": ("IAS_Fellows.csv", "https://fellows.ias.ac.in/", "manual"),
    "ACL 终身成就奖": ("ACL_LifetimeAchievementAward.html", "https://www.aclweb.org/adminwiki/index.php?title=ACL_Lifetime_Achievement_Award_Recipients", "manual"),
}

# 全量名录覆盖旧的分学科子名单：同一人只保留全量名录那条，避免一个人显示两个“NAE 院士”
SUPERSEDES = {"美国 NAE 院士": "美国 NAE 院士（CS）", "美国 NAS 院士": "美国 NAS 院士（CS）",
              "中国科学院院士": "中科院信息学部院士", "中国工程院院士": "工程院信息学部院士"}
# 手动接入的全学科大名录只按全名比对：“C. Wu / Y. Lee”这类缩写对到几千人的名录上几乎全是撞名（2026-12-19 用户决定）
NO_ABBREV_LISTS = {t for t, (_f, _u, kind) in SOURCES.items() if kind == "manual"}

# 常见复姓与多音姓氏校正（仅用于把中文院士/会士姓名转论文常见英文拼音键）
_COMPOUND_SURNAMES = {
    "欧阳": "ouyang", "司马": "sima", "上官": "shangguan", "诸葛": "zhuge",
    "东方": "dongfang", "夏侯": "xiahou", "尉迟": "yuchi", "皇甫": "huangfu",
    "公孙": "gongsun", "慕容": "murong", "长孙": "zhangsun", "宇文": "yuwen",
    "司徒": "situ", "端木": "duanmu", "令狐": "linghu", "申屠": "shentu",
}
_POLY_SURNAMES = {
    "单": "shan", "解": "xie", "查": "zha", "仇": "qiu", "曾": "zeng",
    "区": "ou", "沈": "shen", "俞": "yu", "任": "ren", "翟": "zhai",
    "乐": "yue", "华": "hua", "纪": "ji", "盖": "ge", "褚": "chu",
    "缪": "miao", "朴": "piao", "柏": "bai", "秘": "bi", "繁": "po",
    "折": "she", "隽": "juan", "覃": "qin", "贾": "jia", "宿": "su",
    "尉": "yu", "万": "wan", "宁": "ning", "盛": "sheng", "种": "chong",
    "都": "du", "曲": "qu", "应": "ying", "陆": "lu", "吕": "lv",
}

try:
    from pypinyin import Style as _PPStyle, lazy_pinyin as _lazy_pinyin
except ImportError:  # pragma: no cover
    _lazy_pinyin = None
    _PPStyle = None


def _is_cjk_name(s: str) -> bool:
    if not s:
        return False
    s = s.strip()
    return bool(s) and bool(_CJK_RX.fullmatch(s))


@lru_cache(maxsize=16384)
def _zh_pinyin_aliases_cached(s: str) -> tuple[str, ...]:
    if not s or not _CJK_RX.fullmatch(s) or _lazy_pinyin is None:
        return ()
    if len(s) >= 3 and s[:2] in _COMPOUND_SURNAMES:
        fam = _COMPOUND_SURNAMES[s[:2]]
        given_chars = s[2:]
    else:
        fam = _POLY_SURNAMES.get(s[0]) or _lazy_pinyin(s[0], style=_PPStyle.NORMAL)[0]
        given_chars = s[1:]
    if not given_chars:
        return ()
    gp = [_NON_ALPHA_RX.sub("", p.lower()) for p in _lazy_pinyin(given_chars, style=_PPStyle.NORMAL)]
    gp = [p for p in gp if p]
    if not gp:
        return ()
    fam_cands = [fam]
    if fam == "lv":
        fam_cands.append("lu")
    elif fam == "lu":
        fam_cands.append("lv")
    out: list[str] = []
    for f in dict.fromkeys(fam_cands):
        given_joined = "".join(gp)
        given_split = " ".join(gp)
        for cand in (f"{given_joined} {f}", f"{given_split} {f}", f"{f} {given_joined}"):
            c = " ".join(cand.split())
            if c and c not in out:
                out.append(c)
        # 处理 "lü/lyu" 等常见转写
        if any(p == "lv" for p in gp):
            gp2 = ["lu" if p == "lv" else p for p in gp]
            for cand in (f"{''.join(gp2)} {f}", f"{' '.join(gp2)} {f}"):
                if cand not in out:
                    out.append(cand)
    return tuple(out)


def zh_pinyin_aliases(zh_name: str) -> list[str]:
    """中文姓名 → 英文论文常见署名形式（Given Family / G1 G2 Family / Family Given）。"""
    s = (zh_name or "").strip().replace("·", "")
    return list(_zh_pinyin_aliases_cached(s))


@lru_cache(maxsize=65536)
def norm_name(n: str) -> str:
    if not n:
        return ""
    s = n.strip()
    if not s:
        return ""
    if s.isascii():
        low = s.lower()
    else:
        if _CJK_RX.fullmatch(s):
            return s
        low = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    if "(" in low:
        low = _PAREN_RX.sub(" ", low)
    return " ".join(_NON_NAME_RX.sub(" ", low).replace("-", " ").split())


def name_keys(n: str, aliases: list[str] | None = None) -> set[str]:
    """全名 + 忽略中间名缩写键；中文名与连字符双字拼音名禁止丢弃中间音节（防 Zhi-Hua Zhou 误撞 周志鑫）。"""
    keys: set[str] = set()
    if _is_cjk_name(n):
        keys.add(n.strip())
        for al in _zh_pinyin_aliases_cached(n.strip().replace("·", "")):
            keys.add(norm_name(al))
    else:
        raw = (n or "").strip()
        has_hyphen_given = ("-" in raw) and bool(_HYPHEN_GIVEN_RX.match(raw))
        t = norm_name(raw).split()
        if t:
            keys.add(" ".join(t))
            if len(t) == 3 and len(t[0]) <= 6 and len(t[1]) <= 6 and (has_hyphen_given or (len(t[0]) <= 5 and len(t[1]) <= 5)):
                keys.add(f"{t[0]}{t[1]} {t[2]}")
            # 仅在非连字符中文双字名时，允许省略真正的英文中间名/中间名缩写（如 Christopher D. Manning）
            if len(t) >= 3 and not has_hyphen_given and (len(t[1]) == 1 or len(t[0]) >= 5):
                keys.add(f"{t[0]} {t[-1]}")
    if aliases:
        for al in aliases:
            if not al:
                continue
            if _is_cjk_name(al):
                keys.add(al.strip())
            else:
                k = norm_name(al)
                if k:
                    keys.add(k)
    keys.discard("")
    return keys


def is_abbrev_name(n: str) -> bool:
    """判断姓名是否为首字母缩写形式，如 'M. Gales'、'S. J. Young'、'D. Cohen-Or'。"""
    raw = (n or "").strip()
    if not raw or _is_cjk_name(raw):
        return False
    toks = norm_name(raw).split()
    return len(toks) >= 2 and len(toks[0]) == 1 and len(toks[-1]) >= 2


def abbrev_keys(n: str, aliases: list[str] | None = None) -> set[str]:
    """为任意全名或缩写生成 (首字母, 姓氏) 二级检索键，支持连字符复姓（如 Cohen-Or -> 'd cohen or' 与 'd or'）。"""
    out: set[str] = set()
    cands = [n] + list(aliases or [])
    if _is_cjk_name(n):
        cands.extend(_zh_pinyin_aliases_cached(n.strip().replace("·", "")))
    for s in cands:
        if not s or _is_cjk_name(s):
            continue
        raw = _PAREN_RX.sub(" ", s).strip() if "(" in s else s.strip()
        raw_parts = raw.split()
        toks = norm_name(raw).split()
        if len(toks) < 2:
            continue
        ini = toks[0][0]
        fam = toks[-1]
        if len(fam) >= 3:
            out.add(f"{ini} {fam}")
        # 处理连字符复姓（如 Daniel Cohen-Or / D. Cohen-Or）
        if raw_parts and "-" in raw_parts[-1]:
            hf = norm_name(raw_parts[-1])
            if hf and len(hf.replace(" ", "")) >= 4:
                out.add(f"{ini} {hf}")
    return out


def expand_abbrev_from_block(name: str, authors_block: str) -> str | None:
    """当作者名为首字母缩写（如 M. Gales / J. Yamagishi）时，尝试从论文首页作者文本免费还原全名。"""
    if not authors_block or not is_abbrev_name(name):
        return None
    raw = re.sub(r"\(.*?\)", " ", name or "").strip()
    raw_parts = raw.split()
    toks = norm_name(raw).split()
    if len(toks) < 2:
        return None
    ini = toks[0][0]
    last_raw = raw_parts[-1].strip(".,;:")
    if len(re.sub(r"[^A-Za-z]", "", last_raw)) < 3:
        return None
    # 在 authors_block 中查找「同首字母开头的完整名（>=2 字母）+ 可选中间名 + 相同姓氏」
    last_pat = re.escape(last_raw).replace(r"\-", r"[\-\s]")
    pat = re.compile(
        rf"\b({ini.upper()}[a-zA-Z\u00C0-\u024F\-]{{1,20}}(?:\s+[A-Z]\.?(?:[a-zA-Z\-]{{1,15}})?){{0,2}}\s+{last_pat})\b"
    )
    # 先对 authors_block 做 NFKD 去重音备用匹配，同时保留原始大小写文本
    m = pat.search(authors_block)
    if not m:
        asc = unicodedata.normalize("NFKD", authors_block).encode("ascii", "ignore").decode()
        m = pat.search(asc)
    if not m:
        return None
    cand = " ".join(m.group(1).split())
    # 确保首词长度 >= 2（真的还原出了完整名字而非又配到缩写）
    first_alpha = re.sub(r"[^A-Za-z]", "", cand.split()[0])
    return cand if len(first_alpha) >= 2 else None


def _lines(html: str) -> list[str]:
    t = re.sub(r"<script.*?</script>|<style.*?</style>", "", html, flags=re.S)
    t = htmllib.unescape(re.sub(r"<[^>]+>", "\n", t))
    return [l.strip() for l in t.split("\n") if l.strip()]


def _strip_tags(s: str) -> str:
    return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", s or "")).split())


def _clean_wiki_text(s: str) -> str:
    s = re.sub(r"<ref[^>]*>.*?</ref>", "", s or "", flags=re.S)
    s = re.sub(r"<ref[^/>]*/>", "", s)
    s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
    s = re.sub(r"\[\[(?:[^|\]]+\|)?([^\]]+)\]\]", r"\1", s)
    s = re.sub(r"\{\{sortname\|([^|}]+)\|([^|}]+)(?:\|[^}]*)?\}\}", r"\1 \2", s, flags=re.I)
    s = re.sub(r"\{\{[^}]+\}\}", "", s)
    s = re.sub(r"''+", "", s)
    return " ".join(htmllib.unescape(s).split()).strip()


ORG_WORDS = re.compile(
    r"Universit|Institut|College|School|Lab(?:oratory|s)?\b|Research|Inc\b|Corp|Tech(?:nolog(?:y|ies)|nical)?\b|"
    r"Polytechnic|Google|Microsoft|IBM|Amazon|Meta|DeepMind|OpenAI|Anthropic|Apple|Intel|Nvidia|Adobe|Xerox|"
    r"Bosch|Siemens|NEC|Fujitsu|Samsung|Salesforce|Uber|Yahoo|Baidu|Alibaba|Tencent|Huawei|ByteDance|"
    r"Academy|Center|Centre|Department|Hospital|Foundation|Committee|Fellows|Elected|selected|"
    r"Systems|Solutions|Services|Association|Society|Council|Ministry|National|Federal|Agency|"
    r"\b(?:MIT|CMU|ETH|EPFL|INRIA|CNRS|CSIRO|NICTA|DFKI|PARC|BBN|SRI|UCLA|UCSD|NYU|USC|KAIST|NTU|NUS)\b",
    re.I,
)


def _is_name(s: str) -> bool:
    s = s.strip()
    toks = s.split()
    return (2 <= len(toks) <= 5 and len(s) < 48 and not ORG_WORDS.search(s)
            and all(t[0].isupper() for t in toks if t[0].isalpha()) and not re.search(r"\d", s))


def _split_paren_aff(nm: str, aff: str) -> tuple[str, str]:
    """将 'Ralph Weischedel (Raytheon BBN Technologies)' 拆干净。"""
    m = re.match(r"^(.+?)\s*\(([^()]{2,120})\)\s*$", nm.strip())
    if m and not re.fullmatch(r"\d{4}", m.group(2).strip()):
        nm2 = m.group(1).strip()
        extra = m.group(2).strip()
        if not aff:
            aff = extra
        elif extra.lower() not in aff.lower():
            aff = f"{extra}; {aff}"
        return nm2, aff
    return nm.strip(), aff.strip()


def _parse_aaai_html(html: str) -> list[dict]:
    """优先按 AAAI 官方页面段落结构 <p>Name <em>Affiliation</em><br>For ...</p> 解析，避免把 Virginia Tech 等机构误认成人名。"""
    out: list[dict] = []
    seen: set[tuple[str, int | None]] = set()
    year: int | None = None
    # 按标题与段落顺序扫描
    tokens = re.findall(r"<h[1-6][^>]*>.*?</h[1-6]>|<p[^>]*>.*?</p>|<li[^>]*>.*?</li>", html, flags=re.S | re.I)
    for tok in tokens:
        plain = _strip_tags(tok)
        ym = re.fullmatch(r"(?:Elected (?:AAAI Fellows )?in |Elected AAAI Fellows )?(\d{4})", plain)
        if ym:
            year = int(ym.group(1))
            continue
        if "For " not in plain and "for " not in plain[:20]:
            continue
        # 结构 1: Name <em>Affiliation</em><br>For ... 或 Name, Affiliation<br>For ...
        m_br = re.split(r"<br\s*/?>", tok, maxsplit=1, flags=re.I)
        if len(m_br) == 2:
            head_html, cit_html = m_br
            cit = _strip_tags(cit_html)
            if not cit.startswith("For "):
                continue
            em = re.search(r"<(?:em|i)[^>]*>(.*?)</(?:em|i)>", head_html, flags=re.S | re.I)
            if em:
                nm = _strip_tags(head_html[:em.start()]).rstrip(",;:- ").strip()
                aff = _strip_tags(em.group(1)).strip()
            else:
                head = _strip_tags(head_html)
                if "," in head:
                    nm, aff = [x.strip() for x in head.split(",", 1)]
                else:
                    nm, aff = head, ""
            nm, aff = _split_paren_aff(nm, aff)
            if _is_name(nm):
                key = (norm_name(nm), year)
                if key not in seen:
                    seen.add(key)
                    out.append({"name": nm, "affiliation": aff[:160], "year": year, "citation": cit[:240]})
    if len(out) >= 200:
        return out
    return _parse_fellow_page(_lines(html), r"(?:Elected (?:AAAI Fellows )?in |Elected AAAI Fellows )?(\d{4})")


def _parse_fellow_page(lines: list[str], year_rx: str) -> list[dict]:
    """条目形态：姓名 / 机构 / “For …” 引文。"""
    out, block, year = [], [], None
    for ln in lines:
        ym = re.fullmatch(year_rx, ln)
        if ym:
            year, block = int(ym.group(1)), []
            continue
        if ln.startswith("For ") and block:
            if len(block) >= 2 and _is_name(block[-2].split(",")[0].split("(")[0]) and not _is_name(block[-1]):
                name_line, rest = block[-2], [block[-1]]
            elif _is_name(block[-1].split(",")[0].split("(")[0]):
                name_line, rest = block[-1], []
            else:
                block = []
                continue
            if "," in name_line:
                nm, aff0 = name_line.split(",", 1)
                aff0 = aff0.strip()
                aff = (aff0 + ("" if len(aff0) == 1 else " ") + " ".join(rest)).strip()
            else:
                nm, aff = name_line, " ".join(rest)
            nm, aff = _split_paren_aff(nm, aff)
            if _is_name(nm):
                out.append({"name": nm, "affiliation": aff[:160], "year": year, "citation": ln[:240]})
            block = []
            continue
        block.append(ln)
        block = block[-3:]
    return out


def _parse_turing(wikitext: str) -> list[dict]:
    i = wikitext.find("wikitable")
    if i < 0:
        return []
    out, year = [], None
    for row in wikitext[i:].split("|-")[1:]:
        ym = re.search(r'!\s*scope="row(?:group)?"[^|]*\|\s*(\d{4})', row)
        if ym:
            year = int(ym.group(1))
        for f, l in re.findall(r"\{\{sortname\|([^|}]+)\|([^|}]+)", row):
            out.append({"name": f"{f.strip()} {l.strip()}", "affiliation": "", "year": year, "citation": ""})
        if "|}" in row:
            break
    return out


def _parse_acm_fellows_wiki(wikitext: str) -> list[dict]:
    """解析 Wikipedia List_of_fellows_of_the_Association_for_Computing_Machinery（按 ===YYYY=== 分节）。"""
    out, seen, year = [], set(), None
    in_fellows = False
    for raw in wikitext.splitlines():
        ln = raw.strip()
        if re.match(r"^==\s*Fellows\s*==", ln, re.I):
            in_fellows = True
            continue
        if in_fellows and re.match(r"^==\s*(?:See also|References|External links|Notes)\s*==", ln, re.I):
            break
        ym = re.match(r"^===\s*(\d{4})\s*===", ln)
        if ym:
            year = int(ym.group(1))
            in_fellows = True
            continue
        if not in_fellows or not ln.startswith("*"):
            continue
        txt = _clean_wiki_text(ln.lstrip("* ").strip())
        if not txt:
            continue
        # 去掉尾部注释如 ", University of ..." 或 "(died ...)"
        aff = ""
        if "," in txt and not re.search(r",\s*(?:Jr\.?|Sr\.?|III|II|IV)\b", txt):
            nm, aff = [x.strip() for x in txt.split(",", 1)]
        else:
            nm = txt
        nm = re.sub(r"\s*\([^)]*\)\s*", " ", nm).strip()
        if 2 <= len(nm.split()) <= 6 and len(nm) < 60 and not ORG_WORDS.search(nm):
            k = (norm_name(nm), year)
            if k not in seen:
                seen.add(k)
                out.append({"name": nm, "affiliation": aff[:160], "year": year, "citation": ""})
    return out


def _parse_isca_html(html: str) -> list[dict]:
    """解析 ISCA 官网表格：<td>LastName</td><td>FirstName</td>...<td>YYYY</td>...<td>Citation</td>。"""
    out, seen = [], set()
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.S | re.I):
        tds = [_strip_tags(td).replace("\xa0", " ").strip() for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S | re.I)]
        non_empty = [x for x in tds if x]
        if len(non_empty) < 3:
            continue
        # 找年份列（1990–2030）
        yi = next((idx for idx, x in enumerate(non_empty) if re.fullmatch(r"(?:19\d\d|20[0-3]\d)", x)), None)
        if yi is None or yi < 2:
            continue
        last, first = non_empty[0], non_empty[1]
        if not last or not first or ORG_WORDS.search(last) or ORG_WORDS.search(first):
            continue
        if last.lower() in ("last name", "surname", "name") or first.lower() in ("first name", "given name"):
            continue
        nm = f"{first} {last}".strip()
        yr = int(non_empty[yi])
        cit = " ".join(non_empty[yi + 1:])[:240]
        k = (norm_name(nm), yr)
        if k not in seen and 2 <= len(nm.split()) <= 6:
            seen.add(k)
            out.append({"name": nm, "affiliation": "", "year": yr, "citation": cit})
    return out


def _parse_wiki_table_3col(wikitext: str, zh_mode: bool = False) -> list[dict]:
    """解析标准三列 wikitable（姓名 / 机构 / 年份）：用于 NAE(CS)、NAS(CS)、CCF 会士。"""
    i = wikitext.find("wikitable")
    if i < 0:
        return []
    out, seen = [], set()
    for row in wikitext[i:].split("|-")[1:]:
        if "|}" in row:
            row = row.split("|}", 1)[0]
            stop = True
        else:
            stop = False
        # 兼容单行 "||" 与多行 "|" 分列
        cells: list[str] = []
        for raw_ln in row.splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith("!"):
                continue
            if ln.startswith("|"):
                ln = ln[1:]
            else:
                continue
            for part in ln.split("||"):
                # 去掉单元格样式属性如 bgcolor="#FFFF99"| 或 data-sort-value="..."|
                p = part.strip()
                if "|" in p and not p.startswith("[[") and not p.startswith("{{"):
                    left, right = p.split("|", 1)
                    if "=" in left or "style" in left.lower() or "scope" in left.lower() or "class" in left.lower():
                        p = right.strip()
                cells.append(_clean_wiki_text(p))
        if len(cells) < 2:
            if stop:
                break
            continue
        nm = re.sub(r"\s*\((?:died|deceased|[^)]*\d{4}[^)]*)\)\s*", "", cells[0], flags=re.I).strip()
        aff = cells[1].strip() if len(cells) >= 2 else ""
        yr_txt = cells[2] if len(cells) >= 3 else ""
        ym = re.search(r"(\d{4})", yr_txt)
        yr = int(ym.group(1)) if ym else None
        if not nm:
            if stop:
                break
            continue
        if zh_mode:
            nm_clean = re.sub(r"\s+", "", nm)
            if not _is_cjk_name(nm_clean):
                if stop:
                    break
                continue
            k = (nm_clean, yr)
            if k not in seen:
                seen.add(k)
                out.append({"name": nm_clean, "aliases": zh_pinyin_aliases(nm_clean),
                            "affiliation": aff[:160], "year": yr, "citation": ""})
        else:
            nm_clean = re.sub(r"\s*\([^)]*\)\s*", " ", nm).strip()
            if 2 <= len(nm_clean.split()) <= 6 and len(nm_clean) < 60 and not ORG_WORDS.search(nm_clean):
                k = (norm_name(nm_clean), yr)
                if k not in seen:
                    seen.add(k)
                    out.append({"name": nm_clean, "affiliation": aff[:160], "year": yr, "citation": ""})
        if stop:
            break
    return out


_CN_NAV_STOP = {
    "学部简介", "学部历史", "学部领导", "院士名单", "全体院士", "外籍院士", "资深院士", "已故院士",
    "首页", "联系我们", "网站地图", "版权声明", "更多", "查看详情", "上一页", "下一页",
}


def _parse_cas_xxjs(html: str) -> list[dict]:
    """解析中科院信息技术科学部官网院士列表页。"""
    out, seen = [], set()
    for nm in re.findall(r'href="[^"]*t\d+_\d+\.html"[^>]*>\s*([\u4e00-\u9fff·]{2,5})\s*</a>', html):
        nm = nm.strip()
        if nm in _CN_NAV_STOP or "学部" in nm or "院士" in nm or nm in seen:
            continue
        seen.add(nm)
        out.append({"name": nm, "aliases": zh_pinyin_aliases(nm), "affiliation": "中国科学院信息技术科学部",
                    "year": None, "citation": ""})
    return out


def _parse_cae_xb2(html: str) -> list[dict]:
    """解析中国工程院信息与电子工程学部官网院士列表页。"""
    out, seen = [], set()
    # 工程院院士链接一般为 /cae/html/main/colys/<id>.html 或含 name_list
    matches = re.findall(r'href="[^"]*colys/\d+\.html"[^>]*>\s*([\u4e00-\u9fff·]{2,5})\s*</a>', html)
    if not matches:
        matches = re.findall(r'<li[^>]*class="name_list"[^>]*>.*?<a[^>]*>\s*([\u4e00-\u9fff·]{2,5})\s*</a>', html, re.S)
    for nm in matches:
        nm = nm.strip()
        if nm in _CN_NAV_STOP or "学部" in nm or "院士" in nm or nm in seen:
            continue
        seen.add(nm)
        out.append({"name": nm, "aliases": zh_pinyin_aliases(nm), "affiliation": "中国工程院信息与电子工程学部",
                    "year": None, "citation": ""})
    return out


def _parse_ijcai_excellence(html: str) -> list[dict]:
    """解析 ijcai.org/awards/ 中的 Award for Research Excellence 历届获奖者。"""
    lines = _lines(html)
    out, seen = [], set()
    # 定位到第二个（正文段）Award for Research Excellence，截止到 Computers and Thought Award
    idxs = [i for i, l in enumerate(lines) if l == "Award for Research Excellence"]
    if not idxs:
        return []
    start = idxs[-1]
    end = next((i for i in range(start + 1, len(lines)) if lines[i] in ("Computers and Thought Award", "John McCarthy Award")), len(lines))
    sec = lines[start:end]
    i = 0
    while i < len(sec):
        ln = sec[i]
        m_cur = re.fullmatch(r"(\d{4})\s+recipient", ln, re.I)
        if m_cur and i + 1 < len(sec):
            yr, nm = int(m_cur.group(1)), sec[i + 1].strip()
            aff = sec[i + 2].strip() if i + 2 < len(sec) and not re.match(r"^(?:Professor|Dr\.|Past)", sec[i + 2]) else ""
            if _is_name(nm) and (norm_name(nm), yr) not in seen:
                seen.add((norm_name(nm), yr))
                out.append({"name": nm, "affiliation": aff[:160], "year": yr, "citation": ""})
            i += 2
            continue
        m_yr = re.fullmatch(r"(\d{4})", ln)
        if m_yr and i + 1 < len(sec):
            yr = int(m_yr.group(1))
            cand = sec[i + 1].strip()
            for part in re.split(r"\s*(?:,| and | & )\s*", cand):
                nm = part.strip()
                if _is_name(nm) and (norm_name(nm), yr) not in seen:
                    seen.add((norm_name(nm), yr))
                    out.append({"name": nm, "affiliation": "", "year": yr, "citation": ""})
            i += 2
            continue
        i += 1
    return out


def _parse_sigir_academy(html: str) -> list[dict]:
    """解析 sigir.org/awards/sigir-academy/ 历届入选者（停在 Selection Committee 前）。"""
    lines = _lines(html)
    out, seen, yr = [], set(), None
    for ln in lines:
        if ln.startswith("Selection Committee"):
            break
        if re.fullmatch(r"20[1-3]\d", ln):
            yr = int(ln)
            continue
        if yr is None or ln.lower().startswith("inaugural") or ln.startswith("The "):
            continue
        if "," in ln:
            parts = [p.strip() for p in ln.split(",")]
            if sum(1 for p in parts if _is_name(p)) >= 2:
                for nm in parts:
                    nm = nm.strip()
                    if _is_name(nm) and (norm_name(nm), yr) not in seen:
                        seen.add((norm_name(nm), yr))
                        out.append({"name": nm, "affiliation": "", "year": yr, "citation": ""})
    return out


def _clean_wiki_person_title(title: str) -> str | None:
    """清理维基词条标题为干净人名（去掉括号消歧后缀、拦截列表/机构/非人名页面）。"""
    t = (title or "").strip()
    if not t or ":" in t:
        return None
    if re.match(r"^(?:List|Lists|Index|Category|Outline|Fellows? of|IEEE |Royal Academy|Members? of)\b", t, re.I):
        return None
    # 去掉维基括号消歧后缀如 "Ali Abdi (engineer)"
    t = re.sub(r"\s*\([^()]{1,60}\)\s*$", "", t).strip()
    # 去掉常见贵族/荣誉前缀或尾缀
    t = re.sub(r"^(?:Sir|Dame|Lord|Lady|Baron|Baroness|Professor|Prof\.|Dr\.)\s+", "", t, flags=re.I).strip()
    t = re.sub(r",\s*(?:Baron|Baroness|Bt|Jr\.?|Sr\.?|CBE|OBE|MBE|KBE|FRS|FREng|FIEEE).*$", "", t, flags=re.I).strip()
    if not _is_name(t):
        return None
    return t


def _parse_wiki_cat_members(titles: list[str]) -> list[dict]:
    out, seen = [], set()
    for raw in titles or []:
        nm = _clean_wiki_person_title(raw)
        if not nm:
            continue
        k = norm_name(nm)
        if k and k not in seen:
            seen.add(k)
            out.append({"name": nm, "affiliation": "", "year": None, "citation": ""})
    return out


def _parse_ieee_society_table(wikitext: str) -> list[dict]:
    """解析 Wikipedia 'List of fellows of IEEE ... Society' 的 {| class="wikitable" 三列表格（Year || Fellow || Citation）。"""
    out, seen = [], set()
    for block in re.split(r"\n\|-[^\n]*\n", wikitext or ""):
        cells = []
        for ln in block.splitlines():
            s = ln.strip()
            if not s or s.startswith("!") or s.startswith("{|") or s.startswith("|}"):
                continue
            if s.startswith("|"):
                s = s[1:]
                for part in s.split("||"):
                    cells.append(part.strip())
        if len(cells) < 2:
            continue
        ym = re.search(r"\b(19\d{2}|20\d{2})\b", _clean_wiki_text(cells[0]))
        yr = int(ym.group(1)) if ym else None
        nm = _clean_wiki_text(cells[1])
        nm = re.sub(r"\s*\([^()]{1,60}\)\s*$", "", nm).strip()
        cit = _clean_wiki_text(cells[2])[:220] if len(cells) >= 3 else ""
        if nm and _is_name(nm) and norm_name(nm) not in seen:
            seen.add(norm_name(nm))
            out.append({"name": nm, "affiliation": "", "year": yr, "citation": cit})
    return out


def _parse_iapr_html(html: str) -> list[dict]:
    """解析 IAPR 官方按年 Fellow 页面：<h3>2026</h3> ... <p><strong>Name</strong> (Country)<br />For ...</p>。"""
    out, seen = [], set()
    year: int | None = None
    tokens = re.findall(r"<h3[^>]*>.*?</h3>|<p[^>]*>.*?</p>", html or "", flags=re.S | re.I)
    for tok in tokens:
        if tok.lower().startswith("<h3"):
            ym = re.search(r"\b(19\d{2}|20\d{2})\b", _strip_tags(tok))
            if ym:
                year = int(ym.group(1))
            continue
        sm = re.search(r"<strong[^>]*>(.*?)</strong>", tok, flags=re.S | re.I)
        if not sm:
            continue
        nm = _strip_tags(sm.group(1)).strip()
        if not nm or not _is_name(nm):
            continue
        plain = _strip_tags(tok)
        aff = ""
        m_aff = re.search(r"</strong>\s*\(([^()]{2,60})\)", tok, flags=re.S | re.I)
        if m_aff:
            aff = _strip_tags(m_aff.group(1))
        cit = ""
        m_br = re.split(r"<br\s*/?>", tok, maxsplit=1, flags=re.I)
        if len(m_br) == 2:
            cit = _strip_tags(m_br[1])[:220]
        elif plain:
            cit = plain[:220]
        k = (norm_name(nm), year)
        if k not in seen:
            seen.add(k)
            out.append({"name": nm, "affiliation": aff, "year": year, "citation": cit})
    return out


def _parse_godel_prize(wikitext: str) -> list[dict]:
    """解析 Gödel Prize 维基获奖表格（支持多年联合获奖拆分）。"""
    out, seen = [], set()
    sec = wikitext[wikitext.find("== Recipients"):] if "== Recipients" in (wikitext or "") else (wikitext or "")
    for block in re.split(r"\n\|-[^\n]*\n", sec):
        cells = []
        for ln in block.splitlines():
            s = ln.strip()
            if not s or s.startswith("!") or s.startswith("{|") or s.startswith("|}"):
                continue
            if s.startswith("|"):
                s = s[1:]
                for part in s.split("||"):
                    cells.append(part.strip())
        if len(cells) < 2:
            continue
        ym = re.search(r"\b(19\d{2}|20\d{2})\b", _clean_wiki_text(cells[0]))
        if not ym:
            continue
        yr = int(ym.group(1))
        names_cell = _clean_wiki_text(cells[1])
        cit = _clean_wiki_text(cells[2])[:220] if len(cells) >= 3 else ""
        # 拆分 "A, B, and C"
        names_cell = re.sub(r"\s+and\s+", ", ", names_cell)
        for raw_nm in re.split(r",|;", names_cell):
            nm = raw_nm.strip()
            if nm and _is_name(nm) and (norm_name(nm), yr) not in seen:
                seen.add((norm_name(nm), yr))
                out.append({"name": nm, "affiliation": "", "year": yr, "citation": cit})
    return out


def _parse_von_neumann(wikitext: str) -> list[dict]:
    """解析 IEEE John von Neumann Medal 获奖清单：'* 2024: [[Christopher D. Manning]]'。"""
    out, seen = [], set()
    for ln in (wikitext or "").splitlines():
        m = re.match(r"^\*\s*(19\d{2}|20\d{2})\s*[:\-–]\s*(.+)$", ln.strip())
        if not m:
            continue
        yr = int(m.group(1))
        rest = _clean_wiki_text(m.group(2))
        rest = re.sub(r"\s+and\s+", ", ", rest)
        for raw_nm in re.split(r",|;", rest):
            nm = re.sub(r"\s*\([^()]{1,60}\)\s*$", "", raw_nm).strip()
            if nm and _is_name(nm) and (norm_name(nm), yr) not in seen:
                seen.add((norm_name(nm), yr))
                out.append({"name": nm, "affiliation": "", "year": yr, "citation": ""})
    return out


def _parse_imu_abacus(wikitext: str) -> list[dict]:
    """解析 IMU Abacus Medal (原 Nevanlinna Prize) 获奖表格。"""
    out, seen = [], set()
    sec = wikitext[wikitext.find("== Laureates"):] if "== Laureates" in (wikitext or "") else (wikitext or "")
    for block in re.split(r"\n\|-[^\n]*\n", sec):
        cells = []
        for ln in block.splitlines():
            s = ln.strip()
            if not s or s.startswith("!") or s.startswith("{|") or s.startswith("|}"):
                continue
            if s.startswith("|"):
                s = s[1:]
                for part in s.split("||"):
                    cells.append(part.strip())
        if len(cells) < 2:
            continue
        ym = re.search(r"\b(19\d{2}|20\d{2})\b", _clean_wiki_text(cells[0]))
        if not ym:
            continue
        yr = int(ym.group(1))
        nm = _clean_wiki_text(cells[1])
        nm = re.sub(r"\s*\([^()]{1,60}\)\s*$", "", nm).strip()
        cit = _clean_wiki_text(cells[2])[:220] if len(cells) >= 3 else ""
        if nm and _is_name(nm) and (norm_name(nm), yr) not in seen:
            seen.add((norm_name(nm), yr))
            out.append({"name": nm, "affiliation": "", "year": yr, "citation": cit})
    return out


async def _fetch_wiki_category(net: Net, cmtitle: str, max_pages: int = 12) -> list[str]:
    """翻页读取 Wikipedia 分类下的全部主命名空间词条标题。"""
    out: list[str] = []
    cmcontinue = None
    for _ in range(max_pages):
        params = {"action": "query", "list": "categorymembers", "cmtitle": cmtitle,
                  "cmnamespace": "0", "cmlimit": "500", "format": "json", "formatversion": "2"}
        if cmcontinue:
            params["cmcontinue"] = cmcontinue
        r = await net.fetch("https://en.wikipedia.org/w/api.php", params=params, kind="json",
                            max_tries=3, per_try_timeout=25.0, total_timeout=90.0)
        d = r.data if isinstance(r.data, dict) else {}
        members = ((d.get("query") or {}).get("categorymembers") or [])
        out.extend(m.get("title", "") for m in members if m.get("title"))
        cmcontinue = ((d.get("continue") or {}).get("cmcontinue"))
        if not cmcontinue:
            break
    return out


async def _fetch_ieee_combo(net: Net) -> list[dict]:
    """合并 Wikipedia IEEE Computer Society / Computational Intelligence Society 表格与 Category:Fellows_of_the_IEEE。"""
    by_norm: dict[str, dict] = {}
    for pg in ("List_of_fellows_of_IEEE_Computer_Society", "List_of_fellows_of_IEEE_Computational_Intelligence_Society"):
        u = f"https://en.wikipedia.org/w/api.php?action=parse&page={pg}&prop=wikitext&format=json&formatversion=2"
        r = await net.fetch(u, kind="json", max_tries=3, per_try_timeout=25.0, total_timeout=90.0)
        wt = (((r.data or {}).get("parse") or {}).get("wikitext")) if isinstance(r.data, dict) else ""
        for e in _parse_ieee_society_table(wt or ""):
            k = norm_name(e["name"])
            if k and k not in by_norm:
                by_norm[k] = e
    cat_titles = await _fetch_wiki_category(net, "Category:Fellows_of_the_IEEE", max_pages=12)
    for e in _parse_wiki_cat_members(cat_titles):
        k = norm_name(e["name"])
        if k and k not in by_norm:
            by_norm[k] = e
    return list(by_norm.values())


def _parse_source(title: str, data) -> list[dict]:
    if title == "图灵奖":
        wt = ((data.get("parse") or {}).get("wikitext") if isinstance(data, dict) else None) or ""
        return _parse_turing(wt) if wt else []
    if title == "ACL Fellow":
        return _parse_fellow_page(_lines(data), r"(\d{4}) Fellows")
    if title == "AAAI Fellow":
        return _parse_aaai_html(data)
    if title == "ACM Fellow":
        wt = ((data.get("parse") or {}).get("wikitext") if isinstance(data, dict) else None) or ""
        return _parse_acm_fellows_wiki(wt) if wt else []
    if title == "ISCA Fellow":
        return _parse_isca_html(data)
    if title == "CCF 会士":
        wt = ((data.get("parse") or {}).get("wikitext") if isinstance(data, dict) else None) or ""
        return _parse_wiki_table_3col(wt, zh_mode=True) if wt else []
    if title == "中科院信息学部院士":
        return _parse_cas_xxjs(data)
    if title == "工程院信息学部院士":
        return _parse_cae_xb2(data)
    if title in ("美国 NAE 院士（CS）", "美国 NAS 院士（CS）"):
        wt = ((data.get("parse") or {}).get("wikitext") if isinstance(data, dict) else None) or ""
        return _parse_wiki_table_3col(wt, zh_mode=False) if wt else []
    if title == "IJCAI 卓越研究奖":
        return _parse_ijcai_excellence(data)
    if title == "SIGIR Academy":
        return _parse_sigir_academy(data)
    if title == "IAPR Fellow":
        return _parse_iapr_html(data)
    if title == "哥德尔奖":
        wt = ((data.get("parse") or {}).get("wikitext") if isinstance(data, dict) else None) or ""
        return _parse_godel_prize(wt) if wt else []
    if title == "IEEE 冯·诺依曼奖":
        wt = ((data.get("parse") or {}).get("wikitext") if isinstance(data, dict) else None) or ""
        return _parse_von_neumann(wt) if wt else []
    if title == "IMU 算盘奖":
        wt = ((data.get("parse") or {}).get("wikitext") if isinstance(data, dict) else None) or ""
        return _parse_imu_abacus(wt) if wt else []
    return []


_HONORIFIC_RX = re.compile(r"^(?:(?:Dr|Prof|Professor|Mr|Ms|Mrs|Sir|Dame|Rev|The Honorable|The Hon|Hon|ADM|VADM|RADM|Gen|LTG|MG|BG|Col|Capt)\.?,?\s+(?:\(Ret\.?\)\s+)?)+", re.I)
_SUFFIX_RX = r"(?:Jr|Sr|II|III|IV)\.?"


def _clean_person(n: str) -> str:
    n = (n or "").replace("*", "").strip()
    n = _HONORIFIC_RX.sub("", n).strip()
    n = re.sub(r",\s*(?:USN|USA|USAF|USMC|Ret\.?)\b\.?", "", n)      # 军衔后缀
    n = re.sub(r",\s*(" + _SUFFIX_RX + r")$", r" \1", n)                 # “X, Jr.” → “X Jr.”
    n = n.strip().rstrip(",").strip()
    if n.count(",") == 1 and not re.search(r",\s*" + _SUFFIX_RX + r"$", n):
        n = _flip_comma(n)                                                   # 仍是“姓, 名”就翻过来
    return re.sub(r"\s+", " ", n)


def _flip_comma(n: str) -> str:
    """“Last, First M.” → “First M. Last”（保留 Jr./III 之类后缀）。"""
    if "," not in n:
        return n
    last, rest = n.split(",", 1)
    rest = rest.strip()
    suf = ""
    m = re.match(r"^(" + _SUFFIX_RX + r"),\s*(.+)$", rest)                 # “Burns, Jr., Daniel M.”
    if m:
        suf, rest = " " + m.group(1), m.group(2)
    else:
        m = re.match(r"^(.*?),?\s+(" + _SUFFIX_RX + r")$", rest)         # “Douglas, Jim, Jr.”
        if m and m.group(1).strip():
            rest, suf = m.group(1).strip().rstrip(","), " " + m.group(2)
    return f"{rest} {last.strip()}{suf}".strip()


def _year(v) -> int | None:
    m = re.search(r"(18|19|20)\d\d", str(v or ""))
    return int(m.group(0)) if m else None


def _parse_manual(title: str, path: Path) -> list[dict]:
    import csv
    out: list[dict] = []

    def add(name, aff="", year=None, citation="", deceased=False):
        name = _clean_person(name)
        if not name or len(name) < 3 or re.search(r"\bQA\b|test", name, re.I):  # 名录里混入的测试条目
            return
        if len(name.split()) < 2:  # 单字名（如 “Rama”）按姓名比对极易误撞，不收
            return
        e = {"name": name, "affiliation": (aff or "").strip(), "year": year, "citation": (citation or "").strip()}
        base = re.sub(r"\s+" + _SUFFIX_RX + r"$", "", name)
        if base != name:
            e["aliases"] = [base]  # 论文署名通常不带 Jr. / III
        if deceased:
            e["deceased"] = True
        out.append(e)

    if path.suffix == ".csv":
        rows = list(csv.DictReader(path.open(encoding="utf-8-sig", errors="replace")))
        for r in rows:
            if title == "美国 NAE 院士":
                add(r.get("name"), r.get("organization"), _year(r.get("election_year")),
                    "; ".join(x for x in (r.get("member_type"), r.get("section")) if x))
            elif title == "美国 NAS 院士":
                if (r.get("membership_type") or "") in ("resigned", "rescinded", "public-welfare-medalist"):
                    continue
                add(r.get("name"), r.get("primary_institution"), _year(r.get("election_year")),
                    "; ".join(x for x in (r.get("membership_type"), r.get("primary_section")) if x),
                    deceased=(r.get("living_deceased") == "deceased"))
            elif title == "SPIE Fellow":
                add(_flip_comma(r.get("name") or ""), r.get("institution"), _year(r.get("year")), "", deceased=(r.get("deceased") == "yes"))
            elif title == "SIAM Fellow":
                add(r.get("title"), "", _year(r.get("year")))
            elif title == "AMS Fellow":
                raw = r.get("name") or ""
                add(_flip_comma(raw.replace("*", "")), r.get("institution"), _year(r.get("year_text")), "", deceased=("*" in raw))
            elif title == "印度科学院院士":
                cat = r.get("category") or ""
                if cat.startswith("Past"):
                    continue
                add(r.get("name"), "", _year(r.get("year_elected")), "; ".join(x for x in (cat, r.get("section")) if x),
                    deceased=("Deceased" in cat))
    elif title == "ACL 终身成就奖":
        txt = path.read_text(encoding="utf-8", errors="ignore")
        txt = htmllib.unescape(re.sub(r"<[^>]+>", "\n", re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", "", txt)))
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in txt.split("\n")]
        start = next((i for i, ln in enumerate(lines) if ln.startswith("Recipients")), 0)
        stop = next((i for i, ln in enumerate(lines) if ln.startswith("Of related interest")), len(lines))
        for ln in lines[start:stop]:
            m = re.fullmatch(r"([A-Z][\w.\-' ]{2,40}?) \(((?:19|20)\d\d)\)\s*-?", ln)
            if m:
                add(m.group(1), "", int(m.group(2)))
    seen, uniq = set(), []
    for e in out:
        k = (norm_name(e["name"]), e.get("year"))
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    return uniq


class _CachedLists(dict):
    """携带已构建索引的名单字典：命中二进制缓存时 PrestigeIndex 零开销复用，避免重复建索引。"""
    __slots__ = ("_prebuilt", "_fp")

    def __init__(self, data: dict, prebuilt=None, fp=None):
        super().__init__(data)
        self._prebuilt = prebuilt
        self._fp = fp


def _sources_fingerprint() -> tuple | None:
    """计算所有已缓存名单 JSON 的 (相对路径, mtime_ns, size) 指纹；若有主名单缺失返回 None。"""
    items: list[tuple[str, int, int]] = []
    for title in SOURCES:
        f = LIST_DIR / (_NON_WORD_RX.sub("_", title).strip("_") + ".json")
        try:
            st = f.stat()
        except OSError:
            return None
        if st.st_size < 16:
            return None
        items.append((f"lists/{f.name}", st.st_mtime_ns, st.st_size))
    if EXTRA_DIR.exists():
        for f in sorted(EXTRA_DIR.glob("*.json")):
            try:
                st = f.stat()
                items.append((f"extra/{f.name}", st.st_mtime_ns, st.st_size))
            except OSError:
                pass
    return (_PKL_VER, _lazy_pinyin is not None, tuple(items))


def _load_pkl_cache(fp: tuple):
    if not CACHE_PKL.exists():
        return None
    try:
        with CACHE_PKL.open("rb") as fh:
            obj = pickle.load(fh)
        if isinstance(obj, dict) and obj.get("fp") == fp:
            return obj
    except Exception:  # noqa
        return None
    return None


def _save_pkl_cache(fp: tuple, lists: dict, idx: dict, abbrev_idx: dict) -> None:
    try:
        CACHE_PKL.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_PKL.with_suffix(f".tmp.{os.getpid()}")
        with tmp.open("wb") as fh:
            pickle.dump({"fp": fp, "lists": dict(lists), "idx": idx, "abbrev_idx": abbrev_idx},
                        fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, CACHE_PKL)
    except Exception as exc:  # noqa
        log.debug("failed to write prestige pickle cache %s: %r", CACHE_PKL, exc)


async def build_lists(net: Net, refresh: bool = False) -> dict:
    LIST_DIR.mkdir(parents=True, exist_ok=True)
    if not refresh:
        fp = _sources_fingerprint()
        if fp is not None:
            cached_pkl = _load_pkl_cache(fp)
            if cached_pkl is not None:
                return _CachedLists(cached_pkl["lists"],
                                    prebuilt=(cached_pkl["idx"], cached_pkl["abbrev_idx"]), fp=fp)
    res = {}
    for title, (fetch_url, display_url, kind) in SOURCES.items():
        f = LIST_DIR / (_NON_WORD_RX.sub("_", title).strip("_") + ".json")
        if f.exists() and not refresh:
            try:
                cached = json.loads(f.read_text(encoding="utf-8"))
                if cached.get("entries"):
                    res[title] = cached
                    continue
            except (json.JSONDecodeError, OSError):
                pass
        if kind == "manual":
            src = MANUAL_DIR / fetch_url
            entries = _parse_manual(title, src) if src.exists() else []
            res[title] = {"title": title, "source": display_url, "fetched": time.strftime("%Y-%m-%d"),
                          "origin": "用户手动下载的官方名录（data/lists_manual/" + fetch_url + "）", "entries": entries}
        elif kind == "ieee_combo":
            entries = await _fetch_ieee_combo(net)
            res[title] = {"title": title, "source": display_url, "fetched": time.strftime("%Y-%m-%d"), "entries": entries}
        elif kind == "wiki_cat":
            titles = await _fetch_wiki_category(net, fetch_url, max_pages=6)
            entries = _parse_wiki_cat_members(titles)
            res[title] = {"title": title, "source": display_url, "fetched": time.strftime("%Y-%m-%d"), "entries": entries}
        else:
            r = await net.fetch(fetch_url, kind=kind, max_tries=3, per_try_timeout=25.0, total_timeout=90.0)
            if not r.data:
                res[title] = {"title": title, "source": display_url, "status": r.status, "entries": []}
                continue
            entries = _parse_source(title, r.data)
            res[title] = {"title": title, "source": display_url, "fetched": time.strftime("%Y-%m-%d"), "entries": entries}
        if res[title].get("entries"):
            f.write_text(json.dumps(res[title], ensure_ascii=False, indent=1), encoding="utf-8")
    _merge_extras(res)
    return _CachedLists(res, prebuilt=None, fp=_sources_fingerprint())


def _merge_extras(res: dict) -> None:
    """并入 data/lists_extra/*.json：按文件名顺序（官网 10_ 在前、Wikidata 50_、维基 60_ 在后）；
    与已有同名头衔合并时只补充按姓名键查不到的人。补充条目一律只按全名比对（不参与缩写比对）。"""
    if not EXTRA_DIR.exists():
        return
    for f in sorted(EXTRA_DIR.glob("*.json")):
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        title, ents = doc.get("title"), doc.get("entries") or []
        if not title or not ents:
            continue
        for e in ents:
            e["full_name_only"] = True
        cur = res.get(title)
        if not cur or not cur.get("entries"):
            res[title] = {"title": title, "source": doc.get("source", ""), "fetched": doc.get("fetched"),
                          "origin": doc.get("origin", ""), "entries": list(ents)}
            continue
        have: dict[str, list[dict]] = {}
        for e in cur["entries"]:
            for k in name_keys(e["name"], e.get("aliases")):
                have.setdefault(k, []).append(e)
        have_keys = have.keys()
        add = []
        for e in ents:
            ks = name_keys(e["name"], e.get("aliases"))
            ov = ks & have_keys
            if not ov:
                add.append(e)
                continue
            # 汉字姓名完全相同、且已有名单里只有一人叫这个名字时，把补充来源的英文名/别名并到那人身上
            # （如官网“姚期智”+ Wikidata “Andrew Chi-Chih Yao”）；靠拼音撞上的不合并，防止把同名不同人连在一起
            zh = [k for k in ov if _is_cjk_name(k)]
            if zh and len(have[zh[0]]) == 1:
                tgt = have[zh[0]][0]
                extra = [x for x in [e["name"]] + list(e.get("aliases") or [])
                         if x and not _is_cjk_name(x) and len(x.split()) >= 2]
                if extra:
                    tgt["aliases"] = list(dict.fromkeys(list(tgt.get("aliases") or []) + extra))
                    for fld in ("wikidata", "orcid", "dblp"):
                        if e.get(fld) and not tgt.get(fld):
                            tgt[fld] = e[fld]
        cur["entries"].extend(add)
        cur.setdefault("supplements", []).append({"source": doc.get("source", ""), "origin": doc.get("origin", ""),
                                                  "added": len(add)})


class PrestigeIndex:
    def __init__(self, lists: dict):
        self.lists = lists
        self._match_cache: dict[tuple[str, bool, int], tuple[dict, ...]] = {}
        prebuilt = getattr(lists, "_prebuilt", None)
        if prebuilt is not None:
            self.idx, self.abbrev_idx = prebuilt
            return
        idx: dict[str, list[dict]] = {}
        abbrev_idx: dict[str, list[dict]] = {}
        covered: dict[str, set[str]] = {}
        for full, sub in SUPERSEDES.items():
            if full in lists and sub in lists:
                covered[sub] = {k for e in lists[full].get("entries", []) for k in name_keys(e["name"], e.get("aliases"))}
        for title, L in lists.items():
            src = L["source"]
            title_no_abbrev = title in NO_ABBREV_LISTS
            cov_set = covered.get(title)
            for e in L.get("entries", []):
                rec = e | {"list": title, "source": src}
                nm = e["name"]
                als = e.get("aliases")
                ks = name_keys(nm, als)
                if cov_set is not None and not ks.isdisjoint(cov_set):
                    # 全量名录已收此人：全名键不重复建，但保留旧子名单的缩写键（全量补充名单只按全名比对）
                    for ak in abbrev_keys(nm, als):
                        abbrev_idx.setdefault(ak, []).append(rec)
                    continue
                full_only = title_no_abbrev or bool(e.get("full_name_only"))
                for k in ks:
                    if full_only and (len(k) < 2 or k[1] == " "):
                        continue  # 名录里本身写成缩写的（如 “C. S. Wu” 生成的 “c wu”）也不参与比对
                    idx.setdefault(k, []).append(rec)
                if full_only:
                    continue
                for ak in abbrev_keys(nm, als):
                    abbrev_idx.setdefault(ak, []).append(rec)
        self.idx = idx
        self.abbrev_idx = abbrev_idx
        fp = getattr(lists, "_fp", None)
        if fp is not None:
            _save_pkl_cache(fp, lists, idx, abbrev_idx)

    def match(self, name: str, *, allow_abbrev: bool = True, max_abbrev_hits: int = 3) -> list[dict]:
        ck = (name, allow_abbrev, max_abbrev_hits)
        cached = self._match_cache.get(ck)
        if cached is not None:
            return list(cached)
        hits: list[dict] = []
        seen: set[tuple] = set()
        idx = self.idx
        for k in name_keys(name):
            ents = idx.get(k)
            if not ents:
                continue
            for e in ents:
                key = (e["list"], e["name"], e.get("year"))
                if key not in seen:
                    seen.add(key)
                    hits.append(e)
        if not hits and allow_abbrev and is_abbrev_name(name):
            # 二级缩写检索（如 M. Gales / S. Young / D. Povey / K. Livescu）：
            # 先按人名去重统计候选人数，候选超过 max_abbrev_hits（如 J. Wang / L. Chen 等大姓缩写）不触发以防误报。
            cand_by_person: dict[str, list[dict]] = {}
            aidx = self.abbrev_idx
            for ak in abbrev_keys(name):
                ents = aidx.get(ak)
                if not ents:
                    continue
                for e in ents:
                    pk = norm_name(e["name"])
                    cand_by_person.setdefault(pk, []).append(e)
            if cand_by_person and len(cand_by_person) <= max_abbrev_hits:
                for entries in cand_by_person.values():
                    for e in entries:
                        key = (e["list"], e["name"], e.get("year"))
                        if key not in seen:
                            seen.add(key)
                            hits.append(e | {"abbrev_match": True})
        if len(self._match_cache) < 32768:
            self._match_cache[ck] = tuple(hits)
        return hits

    def stats(self) -> dict:
        return {t: len(L.get("entries", [])) for t, L in self.lists.items()}
