"""数据源：Semantic Scholar、arXiv、开放 PDF、GitHub、Hugging Face。全部经 Net 限速与缓存。"""
from __future__ import annotations

import asyncio
from functools import lru_cache
import html as htmllib
import ipaddress
import json
import re
import socket
import time
import unicodedata
import urllib.parse

import httpx

from .env import get_env
from .net import HOST_GAP, Net, is_arxiv_host

S2 = "https://api.semanticscholar.org/graph/v1"
CIT_FIELDS = "contexts,intents,isInfluential,title,year,venue,externalIds,authors,openAccessPdf,publicationDate"


_TITLE_STOP = frozenset({"a", "an", "the", "of", "for", "in", "on", "to", "with", "and", "via", "by", "from", "using", "based", "toward", "towards"})
_QUOTE_DASH_RE = re.compile(r"[\u2018\u2019\u201c\u201d\u2010-\u2015\u2212`'\"’‘“”]+")
_ARXIV_DOI_RE = re.compile(r"10\.48550/arxiv\.(\d{4}\.\d{4,5})(?:v\d+)?$", re.I)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_ARXIV_PREF_RE = re.compile(r"^arxiv:\s*")
_ARXIV_VER_RE = re.compile(r"v\d+$")
_DOI_URL_RE = re.compile(r"^https?://(?:dx\.)?doi\.org/")
_ALPHA_RE = re.compile(r"[a-z]+")


@lru_cache(maxsize=32768)
def _norm_title_cached(t: str) -> str:
    s = _QUOTE_DASH_RE.sub(" ", t)
    if not s.isascii():
        s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return _NON_ALNUM_RE.sub(" ", s.lower()).strip()


def norm_title(t: str) -> str:
    return _norm_title_cached(t) if t else ""


@lru_cache(maxsize=16384)
def norm_arxiv_id(ax: str | None, doi: str | None = None) -> str:
    """提取去版本号的规范化 arXiv ID（如 '2509.22727v2' -> '2509.22727'），兼从 arXiv DOI 反推。"""
    s = (ax or "").strip().lower()
    if s:
        s = _ARXIV_PREF_RE.sub("", s)
        s = _ARXIV_VER_RE.sub("", s)
        return s
    d = (doi or "").strip().lower()
    m = _ARXIV_DOI_RE.search(d)
    return m.group(1).lower() if m else ""


@lru_cache(maxsize=16384)
def norm_doi_id(doi: str | None) -> str:
    """规范化非 arXiv 的正式 DOI，用于跨版本强标识去重。"""
    d = (doi or "").strip().lower()
    d = _DOI_URL_RE.sub("", d)
    if not d or _ARXIV_DOI_RE.search(d):
        return ""
    return d


@lru_cache(maxsize=16384)
def _subtitle_key(title: str) -> str:
    """提取 'ShortName: Full Subtitle ...' 中的冒号后副标题（用于识别预印本加简称前缀 vs 正式版去前缀）。"""
    raw = (title or "").strip()
    if ":" not in raw:
        return ""
    head, rest = raw.split(":", 1)
    head_words = norm_title(head).split()
    sub = norm_title(rest)
    if 1 <= len(head_words) <= 4 and len(sub) >= 24 and len(sub.split()) >= 4:
        return sub
    return ""


@lru_cache(maxsize=16384)
def _title_content_words_frozen(t: str) -> frozenset[str]:
    return frozenset(w for w in norm_title(t).split() if len(w) >= 3 and w not in _TITLE_STOP)


def _title_content_words(t: str) -> set[str]:
    return set(_title_content_words_frozen(t or ""))


@lru_cache(maxsize=32768)
def _surname_from_name(nm: str) -> str:
    if not nm:
        return ""
    s = nm if nm.isascii() else unicodedata.normalize("NFKD", nm).encode("ascii", "ignore").decode()
    toks = _ALPHA_RE.findall(s.lower())
    return toks[-1] if (toks and len(toks[-1]) >= 2) else ""


def _author_surnames(p: dict) -> set[str]:
    out: set[str] = set()
    for a in (p.get("authors") or []):
        nm = a.get("name") if isinstance(a, dict) else str(a or "")
        sn = _surname_from_name(nm or "")
        if sn:
            out.add(sn)
    return out


def _is_formal_venue(venue: str | None) -> bool:
    v = (venue or "").strip().lower()
    if not v:
        return False
    return not any(k in v for k in ("arxiv", "biorxiv", "medrxiv", "preprint", "corr", "hal"))


def _paper_richness(it: dict) -> tuple:
    p = it.get("citingPaper") or {}
    ext = p.get("externalIds") or {}
    has_pdf = bool((p.get("openAccessPdf") or {}).get("url"))
    return (
        bool(it.get("contexts")),
        bool(ext.get("ArXiv")) or has_pdf,
        _is_formal_venue(p.get("venue")),
        len(it.get("contexts") or []),
        len(p.get("authors") or []),
        bool(p.get("title")),
    )


def _merge_citation_pair(keep: dict, drop: dict) -> dict:
    """把两条同篇不同版本记录合并到 keep：补齐正式 venue/ArXiv/DOI/PDF、合并 S2 原句并记录归并版本。"""
    kp = keep.setdefault("citingPaper", {})
    dp = drop.get("citingPaper") or {}
    # 若 keep 是预印本/空 venue 而 drop 有正式发表 venue，提升 venue（保留 arXiv/contexts 优势）
    if not _is_formal_venue(kp.get("venue")) and _is_formal_venue(dp.get("venue")):
        kp["venue"] = dp.get("venue")
        if dp.get("year") and (not kp.get("year") or int(dp["year"]) >= int(kp["year"])):
            kp["year"] = dp["year"]
    if not kp.get("year") and dp.get("year"):
        kp["year"] = dp["year"]
    # 合并 externalIds
    kext = kp.setdefault("externalIds", {}) or {}
    dext = dp.get("externalIds") or {}
    for k in ("ArXiv", "DOI", "OpenAlex"):
        if not kext.get(k) and dext.get(k):
            kext[k] = dext[k]
    # 若 keep 的 DOI 是 arXiv DOI 而 drop 有正式 DOI，替换为正式 DOI（保留 ArXiv 字段）
    if kext.get("DOI") and _ARXIV_DOI_RE.search(str(kext["DOI"])) and dext.get("DOI") and not _ARXIV_DOI_RE.search(str(dext["DOI"])):
        if not kext.get("ArXiv"):
            ax = norm_arxiv_id(None, str(kext["DOI"]))
            if ax:
                kext["ArXiv"] = ax
        kext["DOI"] = dext["DOI"]
    kp["externalIds"] = kext
    if not (kp.get("openAccessPdf") or {}).get("url") and (dp.get("openAccessPdf") or {}).get("url"):
        kp["openAccessPdf"] = dp["openAccessPdf"]
    # 合并 contexts 去重
    ctxs = list(keep.get("contexts") or [])
    seen_c = {norm_title(c) for c in ctxs if c}
    for c in (drop.get("contexts") or []):
        nc = norm_title(c)
        if nc and nc not in seen_c:
            seen_c.add(nc)
            ctxs.append(c)
    keep["contexts"] = ctxs
    # 若 keep 作者缺 authorId 或数量少，补作者信息（仅当 keep 为空时）
    if not kp.get("authors") and dp.get("authors"):
        kp["authors"] = dp["authors"]
    # 源标记
    ks, ds = keep.get("_src"), drop.get("_src")
    if ks and ds and ks != ds:
        keep["_src"] = "both"
    # 记录被归并的别名版本，供覆盖统计/追溯
    vers = keep.setdefault("_merged_versions", [])
    dt = (dp.get("title") or "").strip()
    if dt and norm_title(dt) != norm_title(kp.get("title")):
        entry = {"title": dt, "year": dp.get("year"), "venue": dp.get("venue")}
        if entry not in vers:
            vers.append(entry)
    for mv in (drop.get("_merged_versions") or []):
        if mv not in vers:
            vers.append(mv)
    return keep


def _paper_dedupe_feat(p: dict) -> tuple:
    t = p.get("title") or ""
    y = p.get("year")
    return (int(y) if y else None, _author_surnames(p), norm_title(t), _subtitle_key(t), _title_content_words_frozen(t))


def _is_near_version_dup_feat(f1: tuple, f2: tuple) -> bool:
    y1, a1, nt1, sub1, w1 = f1
    y2, a2, nt2, sub2, w2 = f2
    if y1 and y2 and abs(y1 - y2) > 2:
        return False
    if not a1 or not a2 or not nt1 or not nt2:
        return False
    inter_a = len(a1 & a2)
    min_a = min(len(a1), len(a2))
    if inter_a / min_a < 0.6:
        return False
    if min_a >= 2 and inter_a < 2:
        return False
    if (sub1 and (sub1 == nt2 or (sub2 and sub1 == sub2))) or (sub2 and sub2 == nt1):
        return True
    if w1 and w2:
        inter_w = len(w1 & w2)
        if inter_w >= 5 and inter_w / min(len(w1), len(w2)) >= 0.85:
            return True
    return False


def _is_near_version_dup(p1: dict, p2: dict) -> bool:
    """判断是否同篇跨版本（预印本加简称前缀 vs 会议正式版，或副标题微调的同作者同工作）。"""
    return _is_near_version_dup_feat(_paper_dedupe_feat(p1), _paper_dedupe_feat(p2))


def _dedupe_pool(rows: list[dict]) -> tuple[list[dict], int]:
    """统一多键跨版本去重：ArXiv ID → 正式 DOI → 规范化标题/去空格标题 → 同作者副标题/高重合近重复。"""
    kept: list[dict] = []
    kept_feats: list[tuple] = []
    by_ax: dict[str, int] = {}
    by_doi: dict[str, int] = {}
    by_title: dict[str, int] = {}
    by_squash: dict[str, int] = {}
    by_sub: dict[str, list[int]] = {}
    by_word: dict[str, list[int]] = {}

    def _register_keys(idx: int, it: dict, feat: tuple | None = None):
        p = it.get("citingPaper") or {}
        ext = p.get("externalIds") or {}
        ax = norm_arxiv_id(ext.get("ArXiv"), ext.get("DOI"))
        doi = norm_doi_id(ext.get("DOI"))
        if feat is None:
            feat = _paper_dedupe_feat(p)
        _, _, nt, sub, wset = feat
        sq = nt.replace(" ", "")
        if ax:
            by_ax[ax] = idx
        if doi:
            by_doi[doi] = idx
        if nt:
            by_title[nt] = idx
        if len(sq) >= 20:
            by_squash[sq] = idx
        if sub:
            by_sub.setdefault(sub, []).append(idx)
        for w in wset:
            if len(w) >= 4:
                by_word.setdefault(w, []).append(idx)

    for raw_it in rows:
        p = raw_it.get("citingPaper") or {}
        raw_t = p.get("title") or ""
        nt = norm_title(raw_t)
        if not nt:
            continue
        ext = p.get("externalIds") or {}
        ax = norm_arxiv_id(ext.get("ArXiv"), ext.get("DOI"))
        doi = norm_doi_id(ext.get("DOI"))
        sq = nt.replace(" ", "")
        sub = _subtitle_key(raw_t)
        wset = _title_content_words_frozen(raw_t)
        cur_feat: tuple | None = None

        hit_idx: int | None = None
        if ax and ax in by_ax:
            hit_idx = by_ax[ax]
        elif doi and doi in by_doi:
            hit_idx = by_doi[doi]
        elif nt in by_title:
            hit_idx = by_title[nt]
        elif len(sq) >= 20 and sq in by_squash:
            hit_idx = by_squash[sq]
        else:
            cand_idxs: set[int] = set()
            if sub and sub in by_sub:
                cand_idxs.update(by_sub[sub])
            if nt in by_sub:
                cand_idxs.update(by_sub[nt])
            words = sorted((w for w in wset if len(w) >= 4 and w in by_word),
                           key=lambda w: len(by_word[w]))
            for w in words[:4]:
                if len(by_word[w]) <= 40:
                    cand_idxs.update(by_word[w])
            if cand_idxs:
                y = p.get("year")
                cur_feat = (int(y) if y else None, _author_surnames(p), nt, sub, wset)
                for ci in cand_idxs:
                    if _is_near_version_dup_feat(kept_feats[ci], cur_feat):
                        hit_idx = ci
                        break

        if hit_idx is not None:
            old = kept[hit_idx]
            if _paper_richness(raw_it) > _paper_richness(old):
                merged_it = _merge_citation_pair(dict(raw_it), old)
            else:
                merged_it = _merge_citation_pair(old, raw_it)
            kept[hit_idx] = merged_it
            mfeat = _paper_dedupe_feat(merged_it.get("citingPaper") or {})
            kept_feats[hit_idx] = mfeat
            _register_keys(hit_idx, merged_it, mfeat)
        else:
            idx = len(kept)
            item_copy = dict(raw_it)
            kept.append(item_copy)
            if cur_feat is None:
                y = p.get("year")
                cur_feat = (int(y) if y else None, _author_surnames(p), nt, sub, wset)
            kept_feats.append(cur_feat)
            _register_keys(idx, item_copy, cur_feat)

    return kept, len(rows) - len(kept)


async def s2_paper(net: Net, pid: str, with_status: bool = False):
    r = await net.fetch(f"{S2}/paper/{pid}", params={
        "fields": "paperId,title,year,venue,externalIds,authors,citationCount,openAccessPdf,abstract"},
        max_tries=4, per_try_timeout=30.0)
    data = r.data if (r.status or 0) < 400 else None
    return (data, r.status) if with_status else data


async def s2_citations(net: Net, pid: str, cap: int = 1000) -> list[dict]:
    out, offset = [], 0
    while offset < cap:
        r = await net.fetch(f"{S2}/paper/{pid}/citations",
                            params={"fields": CIT_FIELDS, "limit": 100, "offset": offset},
                            max_tries=4, per_try_timeout=30.0)
        if not r.data:
            break
        out += r.data.get("data", [])
        if "next" not in r.data:
            break
        offset = r.data["next"]
    return out


async def s2_authors(net: Net, ids: list[str]) -> dict[str, dict]:
    res: dict[str, dict] = {}
    ids = [i for i in dict.fromkeys(ids) if i]
    for k in range(0, len(ids), 500):
        r = await net.fetch(f"{S2}/author/batch", method="POST", json_body={"ids": ids[k:k + 500]},
                            params={"fields": "name,affiliations,hIndex,citationCount,paperCount,homepage"},
                            max_tries=4, per_try_timeout=30.0)
        for a in (r.data or []):
            if a and a.get("authorId"):
                res[a["authorId"]] = a
    return res


def dedupe_citations(rows: list[dict]) -> tuple[list[dict], int]:
    """按 ArXiv ID、正式 DOI、规范化标题与同作者跨版本近重复合并同一论文的不同版本。"""
    return _dedupe_pool(rows)


async def arxiv_html(net: Net, arxiv_id: str):
    r = await net.fetch(f"https://arxiv.org/html/{arxiv_id}", kind="text")
    if r.data and "ltx_page_content" in r.data:
        return r
    return None


GCS_ARXIV = "https://storage.googleapis.com/storage/v1/b/arxiv-dataset/o"


async def gcs_arxiv_name(net: Net, arxiv_id: str, bulk=None) -> str | None:
    """GCS 桶里该论文最新版本 PDF 的对象名（如 arxiv/arxiv/pdf/2301/2301.07507v3.pdf）；桶里没有返回 None。目录查询不读缓存。"""
    m = re.fullmatch(r"(\d{4})\.(\d{4,5})(?:v\d+)?", arxiv_id or "")
    if not m:
        return None
    base = f"{m.group(1)}.{m.group(2)}"
    prefix = f"arxiv/arxiv/pdf/{m.group(1)}/{base}v"
    data = None
    if bulk is not None:
        q = f"{GCS_ARXIV}?prefix={urllib.parse.quote(prefix, safe='')}&fields=items(name,size)"
        rb = await bulk.fetch(q, tries=2, total_timeout=15.0, read_timeout=10.0)
        if rb and rb.get("status") == 200 and rb.get("data"):
            try:
                data = json.loads(rb["data"].decode("utf-8", "replace"))
            except Exception:  # noqa
                data = None
    if data is None:
        r = await net.fetch(GCS_ARXIV, params={"prefix": prefix, "fields": "items(name,size)"},
                            cache=False, max_tries=2, total_timeout=16.0)
        data = r.data
    items = (data or {}).get("items") or [] if isinstance(data, dict) else []
    vers = [(int(v.group(1)), it["name"]) for it in items if (v := re.search(r"v(\d+)\.pdf$", it.get("name", "")))]
    return max(vers)[1] if vers else None


async def gcs_arxiv_pdf(net: Net, arxiv_id: str):
    """arXiv 官方批量通道：GCS 公开桶 gs://arxiv-dataset（每周更新，只有 PDF）。取桶里最新版本；桶里没有返回 None。
    目录查询不读缓存（新论文入桶后下次运行能取到），PDF 本身照常缓存。"""
    m = re.fullmatch(r"(\d{4})\.(\d{4,5})(?:v\d+)?", arxiv_id or "")
    if not m:
        return None  # 旧式编号（如 cs/0601001）不查桶，交给 arxiv.org
    base = f"{m.group(1)}.{m.group(2)}"
    r = await net.fetch(GCS_ARXIV, params={"prefix": f"arxiv/arxiv/pdf/{m.group(1)}/{base}v", "fields": "items(name,size)"},
                        cache=False, max_tries=3, per_try_timeout=15.0, total_timeout=30.0)
    items = (r.data or {}).get("items") or [] if isinstance(r.data, dict) else []
    vers = [(int(v.group(1)), it["name"]) for it in items if (v := re.search(r"v(\d+)\.pdf$", it.get("name", "")))]
    if not vers:
        return None
    name = max(vers)[1]
    return await fetch_pdf(net, f"https://storage.googleapis.com/arxiv-dataset/{name}")


async def fetch_pdf(net: Net, url: str, store: bool = True, max_tries: int = 3, total_timeout: float = 28.0):
    if not url:
        return None
    r = await net.fetch(url, kind="bytes", store=store, max_tries=max_tries, total_timeout=total_timeout)
    if r.data and r.data[:5] == b"%PDF-":
        return r
    return None


async def github_repos(net: Net, query: str, sort: str | None = "stars") -> dict | None:
    params = {"q": query, "per_page": 10}
    if sort:
        params["sort"] = sort
    r = await net.fetch("https://api.github.com/search/repositories",
                        params=params,
                        max_tries=3, per_try_timeout=20.0, total_timeout=60.0)
    return r.data if isinstance(r.data, dict) else None


async def hf_models(net: Net, query: str) -> list | None:
    r = await net.fetch("https://huggingface.co/api/models", params={"search": query, "limit": 20},
                        max_tries=3, per_try_timeout=20.0, total_timeout=60.0)
    return r.data if isinstance(r.data, list) else None


async def hf_spaces_count(net: Net, query: str) -> int | None:
    """名称含检索词的 Hugging Face Spaces 数（最多统计 100 个）。"""
    r = await net.fetch("https://huggingface.co/api/spaces", params={"search": query, "limit": 100},
                        max_tries=3, per_try_timeout=20.0, total_timeout=60.0)
    return len(r.data) if isinstance(r.data, list) else None


async def hf_derived_count(net: Net, model_id: str) -> int | None:
    """以某模型为 base_model 的派生模型数（最多统计 100 个）。"""
    r = await net.fetch("https://huggingface.co/api/models", params={"filter": f"base_model:{model_id}", "limit": 100},
                        max_tries=3, per_try_timeout=20.0, total_timeout=60.0)
    return len(r.data) if isinstance(r.data, list) else None


# ---------------- OpenAlex：作者消歧与发表列表 ----------------
OA = "https://api.openalex.org"


async def oa_institutions(net: Net, name: str) -> list[dict]:
    r = await net.fetch(f"{OA}/institutions", params={"search": name, "per-page": 5,
                                                         "select": "id,display_name,country_code,works_count"},
                        max_tries=4, per_try_timeout=30.0)
    return (r.data or {}).get("results", [])


async def oa_author_candidates(net: Net, name: str, inst_id: str | None = None, n: int = 10) -> list[dict]:
    params = {"search": name, "per-page": n,
              "select": "id,display_name,display_name_alternatives,orcid,works_count,cited_by_count,summary_stats,last_known_institutions,affiliations,topics"}
    if inst_id:
        params["filter"] = f"affiliations.institution.id:{inst_id}"
    r = await net.fetch(f"{OA}/authors", params=params, max_tries=4, per_try_timeout=35.0)
    return (r.data or {}).get("results", [])


async def oa_top_works(net: Net, author_id: str, n: int = 3) -> list[dict]:
    r = await net.fetch(f"{OA}/works", params={"filter": f"authorships.author.id:{author_id}", "sort": "cited_by_count:desc",
                                               "per-page": n, "select": "id,title,publication_year,cited_by_count"},
                        max_tries=4, per_try_timeout=30.0)
    return (r.data or {}).get("results", [])


async def oa_works(net: Net, author_id: str, cap: int = 1000) -> list[dict]:
    out, page = [], 1
    while len(out) < cap:
        r = await net.fetch(f"{OA}/works", params={"filter": f"authorships.author.id:{author_id}", "per-page": 200, "page": page,
                                                   "sort": "cited_by_count:desc",
                                                   "select": "id,doi,title,publication_year,cited_by_count,type,authorships,primary_location,locations,ids"},
                            max_tries=4, per_try_timeout=35.0)
        rows = (r.data or {}).get("results", [])
        out += rows
        if len(rows) < 200:
            break
        page += 1
    return out


async def s2_match(net: Net, title: str) -> dict | None:
    r = await net.fetch(f"{S2}/paper/search/match", params={"query": title, "fields": "paperId,title,year,externalIds"},
                        max_tries=3, per_try_timeout=25.0)
    rows = (r.data or {}).get("data") or []
    return rows[0] if rows else None


# ---------------- 通用搜索：TinyFish TinySearch（可选，免费档需自备 TINYFISH_API_KEY） ----------------

def tinyfish_key() -> str | None:
    return get_env("TINYFISH_API_KEY")


async def web_search(net: Net, query: str, purpose: str = "", key: str | None = None, timeout_s: float = 30.0) -> list[dict] | None:
    """返回 [{title, url, snippet, site}]；未配置 key 返回 None；429/超时/网络失败抛 RuntimeError（不混进“无结果”）。"""
    if not key:
        return None
    to = float(timeout_s) if timeout_s else 30.0
    r = await net.fetch("https://api.search.tinyfish.ai", params={"query": query, "purpose": purpose[:300], "language": "en"},
                        headers={"X-API-Key": key}, max_tries=3, per_try_timeout=to, total_timeout=to * 3 + 30.0)
    if r.status != 200 or not isinstance(r.data, dict):
        why = r.error or (f"HTTP {r.status}" if r.status else "超时或网络错误")
        raise RuntimeError(f"TinySearch 失败（{why}）")
    return [{"title": x.get("title"), "url": x.get("url"), "snippet": x.get("snippet"), "site": x.get("site_name")}
            for x in r.data.get("results") or []][:8]


# ---------------- OpenAlex 施引列表（只用元数据，不用内容下载）：与 S2 合并，S2 提供引用原句，OpenAlex 不提供 ----------------

OA_CIT_SELECT = "id,title,publication_year,publication_date,doi,ids,authorships,best_oa_location,locations,primary_location"
_AX_RE = re.compile(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5})|10\.48550/arxiv\.(\d{4}\.\d{4,5})", re.I)


def oa_short(oid: str | None) -> str:
    return (oid or "").rstrip("/").split("/")[-1]


def oa_abstract(inv: dict | None) -> str:
    if not inv:
        return ""
    pos = sorted((i, w) for w, idx in inv.items() for i in idx)
    return " ".join(w for _, w in pos)


def oa_arxiv(w: dict) -> str | None:
    for s in [w.get("doi") or ""] + [(l.get("landing_page_url") or "") + " " + (l.get("pdf_url") or "") for l in w.get("locations") or []]:
        m = _AX_RE.search(s)
        if m:
            return m.group(1) or m.group(2)
    return None


async def oa_find_work(net: Net, ext: dict, title: str | None) -> dict | None:
    """按 DOI → arXiv DOI → 标题 找 OpenAlex 作品。按 ID 取单条免费；标题过滤每次约 $0.0001。"""
    tries = []
    if ext.get("DOI"):
        tries.append(f"doi:{ext['DOI']}")
    if ext.get("ArXiv"):
        tries.append(f"doi:10.48550/arXiv.{ext['ArXiv']}")
    for t in tries:
        r = await net.fetch(f"{OA}/works/{t}", max_tries=4, per_try_timeout=30.0)
        if isinstance(r.data, dict) and r.data.get("id"):
            return r.data
    if title:
        q = re.sub(r"[^\w\s-]", " ", title)
        r = await net.fetch(f"{OA}/works", params={"filter": f"title.search:{q}", "per-page": 10},
                            max_tries=4, per_try_timeout=30.0)
        want = norm_title(title)
        for w in (r.data or {}).get("results", []) if isinstance(r.data, dict) else []:
            if norm_title(w.get("title")) == want:
                return w
    return None


async def oa_citing(net: Net, wid: str, cap: int = 1000) -> list[dict]:
    out, page = [], 1
    while len(out) < cap:
        r = await net.fetch(f"{OA}/works", params={"filter": f"cites:{oa_short(wid)}", "per-page": 200, "page": page,
                                                    "select": OA_CIT_SELECT},
                            max_tries=4, per_try_timeout=35.0)
        res = (r.data or {}).get("results", []) if isinstance(r.data, dict) else []
        out += res
        if len(res) < 200:
            break
        page += 1
    return out[:cap]


def oa_to_citation(w: dict) -> dict:
    """OpenAlex 作品 → 与 S2 引用条目同形（作者 ID 用 OpenAlex 的 A 号；没有引用原句）。"""
    doi = (w.get("doi") or "").replace("https://doi.org/", "") or None
    ax = oa_arxiv(w)
    pdf = (w.get("best_oa_location") or {}).get("pdf_url")
    src = ((w.get("primary_location") or {}).get("source") or {}).get("display_name")
    return {"contexts": [], "intents": [], "isInfluential": None, "_src": "openalex",
            "citingPaper": {"paperId": oa_short(w.get("id")), "title": w.get("title"), "year": w.get("publication_year"),
                            "venue": src, "publicationDate": w.get("publication_date"),
                            "externalIds": {k: v for k, v in {"DOI": doi, "ArXiv": ax, "OpenAlex": oa_short(w.get("id"))}.items() if v},
                            "authors": [{"name": (a.get("author") or {}).get("display_name"), "authorId": oa_short((a.get("author") or {}).get("id")) or None}
                                        for a in w.get("authorships") or []],
                            "openAccessPdf": {"url": pdf} if pdf else None}}


def merge_sources(s2_rows: list[dict], oa_rows: list[dict]) -> tuple[list[dict], int, dict]:
    """S2 与 OpenAlex 按 ArXiv ID / 正式 DOI / 规范化标题 / 跨版本近重复合并：两边都有的保留更完整记录并补齐元数据。"""
    s2_clean = [dict(r, _src="s2") for r in s2_rows]
    oa_clean = [dict(r, _src="openalex") for r in oa_rows]
    s2_dedup, dup_s2 = _dedupe_pool(s2_clean)
    oa_dedup, dup_oa = _dedupe_pool(oa_clean)
    merged, cross_dup = _dedupe_pool(s2_dedup + oa_dedup)
    both = sum(1 for it in merged if it.get("_src") == "both")
    s2_only = sum(1 for it in merged if it.get("_src") == "s2")
    oa_only = sum(1 for it in merged if it.get("_src") == "openalex")
    cross_ver_n = sum(len(it.get("_merged_versions") or []) for it in merged)
    total_dup = dup_s2 + dup_oa + max(0, cross_dup - both)
    stats = {"s2_rows": len(s2_rows), "oa_rows": len(oa_rows), "both": both, "oa_only": oa_only,
             "s2_only": s2_only, "merged": len(merged), "cross_version_merged": cross_ver_n}
    return merged, total_dup, stats


async def oa_author_stats(net: Net, ids: list[str]) -> dict[str, dict]:
    """OpenAlex 作者的被引与 h 指数（列表过滤，每 50 人一次）；返回与 S2 作者档案同名字段。"""
    res: dict[str, dict] = {}
    ids = [i for i in dict.fromkeys(ids) if i and i.startswith("A")]
    for k in range(0, len(ids), 50):
        r = await net.fetch(f"{OA}/authors", params={"filter": "openalex:" + "|".join(ids[k:k + 50]), "per-page": 50,
                                                      "select": "id,display_name,cited_by_count,summary_stats,last_known_institutions"},
                            max_tries=4, per_try_timeout=35.0)
        for a in (r.data or {}).get("results", []) if isinstance(r.data, dict) else []:
            res[oa_short(a["id"])] = {"name": a.get("display_name"), "hIndex": (a.get("summary_stats") or {}).get("h_index"),
                                      "citationCount": a.get("cited_by_count"),
                                      "affiliations": [i.get("display_name") for i in a.get("last_known_institutions") or []]}
    return res


# ---------------- 受控网页正文抓取（Verifier 与 EcoAnalyst/EcoAuditor 共用） ----------------

_ALLOWED_MIME_PREFIXES = ("text/", "application/xhtml", "application/json", "application/xml")
_STATIC_EXT_RE = re.compile(r"\.(?:pdf|png|jpe?g|gif|webp|svg|ico|zip|tar|gz|bz2|xz|mp4|mp3|wav|woff2?|ttf|eot|css|js)(?:\?|$)", re.I)


_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")  # 常见透明代理（mihomo/Clash）DNS Fake-IP 段


def _ip_is_blocked(ip_str: str, *, allow_fake_ip: bool = False) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if allow_fake_ip and isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_NET:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified)


async def validate_public_url(url: str) -> tuple[bool, str]:
    """校验 URL：仅允许公网 http/https，拒绝私网/回环/保留 IP 与 arxiv.org。"""
    u = (url or "").strip()
    if not u:
        return False, "空 URL"
    try:
        sp = urllib.parse.urlsplit(u)
    except ValueError:
        return False, "URL 语法无效"
    if sp.scheme.lower() not in ("http", "https"):
        return False, f"不允许的协议：{sp.scheme or '空'}"
    host = (sp.hostname or "").strip().lower()
    if not host or host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        return False, f"拒绝本地/内网主机：{host or '空'}"
    if is_arxiv_host(host):
        return False, f"按 arXiv 限流规则禁止通过 web_fetch 访问 {host}"
    # 若本身是字面 IP，严格拦截所有非公网 IP（不允许直接输入 198.18.x.x 等字面保留 IP）
    try:
        ipaddress.ip_address(host)
    except ValueError:
        is_literal_ip = False
    else:
        is_literal_ip = True
    if is_literal_ip:
        if _ip_is_blocked(host, allow_fake_ip=False):
            return False, f"拒绝非公网 IP：{host}"
        return True, ""
    # 域名 DNS 解析核验（不阻塞事件循环；放行代理 Fake-IP 198.18.0.0/15，严禁回环/RFC1918 私网/链路本地）
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, sp.port or (443 if sp.scheme == "https" else 80), type=socket.SOCK_STREAM),
            timeout=5.0,
        )
    except Exception:
        if "." in host and not host.endswith((".localhost", ".lan", ".home", ".arpa")):
            return True, ""
        return False, f"主机名解析失败：{host}"
    ips = {info[4][0] for info in infos if info and info[4]}
    if not ips:
        return False, f"无法解析主机：{host}"
    for ip_s in ips:
        if _ip_is_blocked(ip_s, allow_fake_ip=True):
            return False, f"主机 {host} 解析到非公网地址（{ip_s}），已拦截"
    return True, ""


_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_HREF_RE = re.compile(r'href\s*=\s*["\']([^"\'#]{2,400})["\']', re.I)
_HTML_NOISE_RE = re.compile(r"<(?:script|style|noscript|svg|template|iframe)[^>]*>.*?</(?:script|style|noscript|svg|template|iframe)>", re.S | re.I)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_HTML_BLOCK_RE = re.compile(r"</?(?:p|div|br|li|tr|h[1-6]|section|article|blockquote|dt|dd|header|footer|nav|aside)[^>]*>", re.I)


def _html_to_text_and_links(raw: str, base_url: str, max_chars: int) -> tuple[str, str, list[str], bool]:
    """清洗 HTML，返回 (title, text, public_links, truncated)。"""
    tm = _HTML_TITLE_RE.search(raw)
    title = " ".join(htmllib.unescape(_HTML_TAG_RE.sub(" ", tm.group(1))).split())[:200] if tm else ""
    # 提取页面内显式链接（供 Verifier 继续顺链核查个人主页/奖项页）
    links: list[str] = []
    seen_l: set[str] = set()
    for m in _HTML_HREF_RE.finditer(raw):
        h = htmllib.unescape(m.group(1)).strip()
        if not h or h.startswith(("javascript:", "mailto:", "tel:", "data:")):
            continue
        absu = urllib.parse.urljoin(base_url, h).split("#", 1)[0]
        sp = urllib.parse.urlsplit(absu)
        if sp.scheme.lower() not in ("http", "https") or not sp.hostname:
            continue
        if is_arxiv_host(sp.hostname) or _STATIC_EXT_RE.search(sp.path or ""):
            continue
        if absu not in seen_l:
            seen_l.add(absu)
            links.append(absu)
            if len(links) >= 60:
                break
    # 剥离脚本、样式、导航、页脚等噪音
    body = _HTML_NOISE_RE.sub(" ", raw)
    body = _HTML_COMMENT_RE.sub(" ", body)
    body = _HTML_BLOCK_RE.sub("\n", body)
    body = htmllib.unescape(_HTML_TAG_RE.sub(" ", body))
    lines = [" ".join(ln.split()) for ln in body.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln)
    trunc = len(cleaned) > max_chars
    return title, cleaned[:max_chars], links, trunc


async def fetch_webpage(net: Net, url: str, *, max_bytes: int = 524288, max_chars: int = 12000,
                        timeout_s: float = 15.0) -> dict:
    """受控网页抓取：校验公网 URL + 禁 arXiv + 逐跳防跳转至私网/arXiv + 仅文本 MIME + 512 KB/15 s/12k 字上限。"""
    ok, why = await validate_public_url(url)
    if not ok:
        return {"ok": False, "url": url, "status": None, "error": why}
    cur = url
    timeout = httpx.Timeout(connect=min(10.0, timeout_s), read=timeout_s, write=10.0, pool=15.0)
    last_err = "请求失败"
    for attempt in range(2):
        try:
            cur = url
            for hop in range(5):
                ok2, why2 = await validate_public_url(cur)
                if not ok2:
                    return {"ok": False, "url": cur, "status": None, "error": why2}
                host = (urllib.parse.urlsplit(cur).hostname or "").lower()
                lock = net.locks.setdefault(host, asyncio.Semaphore(1))
                async with lock:
                    gap = HOST_GAP.get(host, 0.8)
                    dt = time.monotonic() - net.last.get(host, 0.0)
                    if dt < gap:
                        await asyncio.sleep(gap - dt)
                    net.last[host] = time.monotonic()
                    async with net.client.stream("GET", cur, follow_redirects=False, timeout=timeout,
                                                 headers={"Accept": "text/html,text/plain,application/xhtml+xml;q=0.9,*/*;q=0.5"}) as r:
                        st = r.status_code
                        if st in (301, 302, 303, 307, 308) and r.headers.get("location"):
                            cur = urllib.parse.urljoin(cur, r.headers["location"])
                            continue
                        if st >= 400:
                            return {"ok": False, "url": str(r.url), "status": st, "error": f"HTTP {st}"}
                        ctype = (r.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                        if ctype and not any(ctype.startswith(p) for p in _ALLOWED_MIME_PREFIXES):
                            return {"ok": False, "url": str(r.url), "status": st, "error": f"非文本内容类型（{ctype}），已跳过"}
                        chunks: list[bytes] = []
                        got = 0
                        byte_cut = False
                        async for ch in r.aiter_bytes(16384):
                            if not ch:
                                continue
                            if got + len(ch) > max_bytes:
                                chunks.append(ch[:max(0, max_bytes - got)])
                                byte_cut = True
                                break
                            chunks.append(ch)
                            got += len(ch)
                        raw_bytes = b"".join(chunks)
                        if raw_bytes.startswith(b"%PDF-"):
                            return {"ok": False, "url": str(r.url), "status": st, "error": "检测到 PDF 二进制文件，已跳过"}
                        enc = r.charset_encoding or "utf-8"
                        raw_txt = raw_bytes.decode(enc, errors="replace")
                        if "html" in ctype or "<html" in raw_txt[:400].lower() or "<body" in raw_txt[:1000].lower():
                            title, text, links, char_cut = _html_to_text_and_links(raw_txt, str(r.url), max_chars)
                        else:
                            title = ""
                            links = []
                            char_cut = len(raw_txt) > max_chars
                            text = raw_txt[:max_chars]
                        return {"ok": True, "url": str(r.url), "status": st, "title": title, "text": text,
                                "links": links, "truncated": bool(byte_cut or char_cut), "bytes": got}
            return {"ok": False, "url": cur, "status": None, "error": "重定向次数过多"}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:120]}"
            if attempt == 0:
                await asyncio.sleep(0.8)
    return {"ok": False, "url": cur, "status": None, "error": last_err}


async def github_readme(net: Net, full_name: str, default_branch: str | None = None, *,
                        max_chars: int = 12000, timeout_s: float = 15.0) -> dict:
    """经 raw.githubusercontent.com 抓仓库 README 原文，不消耗 api.github.com 60/h 限流配额。"""
    full = (full_name or "").strip().strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full):
        return {"ok": False, "error": f"非法仓库名：{full}", "url": None, "text": ""}
    branches = list(dict.fromkeys([b for b in (default_branch, "main", "master") if b]))
    fnames = ("README.md", "readme.md", "README.rst", "README.txt", "README")
    for br in branches:
        for fn in fnames:
            raw_url = f"https://raw.githubusercontent.com/{full}/{br}/{fn}"
            r = await fetch_webpage(net, raw_url, max_bytes=262144, max_chars=max_chars, timeout_s=timeout_s)
            if r.get("ok") and (r.get("text") or "").strip():
                html_url = f"https://github.com/{full}/blob/{br}/{fn}"
                return {"ok": True, "url": html_url, "raw_url": raw_url, "branch": br, "filename": fn,
                        "text": r["text"], "truncated": r.get("truncated", False)}
            # 404 继续试下一个分支/文件名；网络错误则提前返回
            if r.get("status") not in (404, 400):
                break
    return {"ok": False, "error": "未找到可读 README（已试 main/master）", "url": f"https://github.com/{full}", "text": ""}
