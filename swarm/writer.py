"""报告里由模型撰写的部分：每条签发证据一句话，写施引论文拿目标论文做了什么。其余正文由 report.py 按数据生成。

流程：模型写一遍（开启思考）→ 代码做文风检查和数字核对 → 命中的条目带着命中项让模型重写一次
→ 仍命中硬性规则，或出现原始记录里没有的数字，就退回代码模板（短标签 + 分析员理由，理由做最小清洗）。

文风规则参考 op7418/humanizer-zh 的 SKILL.md（基于 Wikipedia “Signs of AI writing” 整理的 31 种模式），
挑了适合单句学术描述的部分；清单只是检查线索，所以只对短句生效，不用来判断作者身份。
DeepSeek 不能直接加载 skill，做法是把规则压进系统提示词，再用下面的正则在代码侧复查。
"""
from __future__ import annotations

import asyncio
import json
import re

from .agents import LABELS

SHORT_LABELS = {"adoption": "直接采用", "extension": "扩展改进", "positive_eval": "正面评价", "data_reuse": "复用数据或资源",
                "baseline": "作为对比基准", "background": "背景提及", "negative": "指出局限", "unclear": "无法判断"}

REPORT_SYS = """你给引用调研报告写证据说明：每条证据写一句中文，说明施引论文在哪一部分、具体怎样使用了目标论文。

依据：只能用该条给出的 section（章节）、quote（原文短引）、rationale（分析员理由）。三者里没有的内容一律不写，包括数字、数据集、指标、效果和动机。

写法：
- 一句话，30 到 70 个汉字，以句号结尾。
- 主语是施引论文：有 cite 简称就用简称，没有就写“该文”。
- 写清动作和对象：用了目标论文的什么（模型、编码器、解码器、数据集、评测方法等），放在自己方法或实验的什么位置，在上面加了什么。
- 位置按 section 写成“方法部分”“实验部分”“引言”或“4.1 节”这类说法，不写段落编号。
- 施引论文自己说的评价（如 SOTA、性能好）可以转述，但要写成它的说法，例如“理由是其性能较好”；类型为“作为对比基准”时，只如实写清在哪个实验或表格中将其作为对比基线，不得拔高成正面评价。
- 示例（A 是施引论文，X 是目标论文）：“A 在实验部分以 X 为基座模型，在其解码器上加入自己的对齐损失，并与原始 X 对比。”

不要写：
- 作者、作者团队、头衔、单位（系统另行展示）。
- 类型标签的复述，如“属直接采用其方法”“属扩展改进”（type 字段只供你理解）。
- 自己的评价或意义判断：彰显、标志着、里程碑、至关重要、充分体现、有力证明、高度认可、深远影响、广泛、普遍、常被。
- “不仅……还……”“不是……而是……”句式；“值得注意的是”“综上所述”一类过渡和收尾。
- 破折号、感叹号、粗体；标点用中文全角。

只输出 JSON：{"items": {"E01": "……"}}"""

REWRITE_TIP = """下面几条没有通过文风检查。逐条重写，避开 problems 里列出的问题，其他要求不变；只能依据该条的 section、quote、rationale，不得新增内容。
只输出 JSON：{"items": {"E01": "……"}}"""

# (名称, 正则, 是否硬性)。硬性规则重写后仍命中就退回模板；软性规则只触发一次重写。
STYLE_RULES: list[tuple[str, str, bool]] = [
    ("假对比“不仅…还/更”", r"不仅[^。]{0,40}?(而且|更|还|也)", True),
    ("假对比“不是…而是”", r"(不是|并非|不只是|不单是)[^。]{0,40}?而是", True),
    ("意义拔高", r"彰显|标志着|里程碑|开创性|划时代|新篇章|新时代|奠定了?[^。]{0,6}基础|奠基|引领|革命性|颠覆", True),
    ("AI 高频词", r"至关重要|不可或缺|举足轻重|深入探讨|深度剖析|赋能|无缝|闭环|助力|全方位|多维度|一站式|底层逻辑|抓手", True),
    ("影响力断言", r"深远(的)?影响|广泛(的)?影响|重大影响|影响深远|重要地位|核心地位", True),
    ("评价套话", r"充分(体现|证明|说明|展示|肯定)|有力(地)?(证明|支撑|说明)|高度(认可|评价|肯定)|足以(说明|证明)|可见一斑|不容忽视", True),
    ("句尾拔高", r"(体现|展现|彰显|印证|凸显|折射)(了|出)", True),
    ("夸饰形容词", r"卓越|杰出|出色|强大的|极具|堪称|标杆|经典之作", True),
    ("过渡或收尾套话", r"值得(注意|一提|关注)的是|需要指出的是|综上所述|总而言之|总的来说|由此可见|不难看出|显而易见|毋庸置疑|众所周知", True),
    ("以偏概全", r"广泛|普遍|常被|众多|诸多|大量(的)?(工作|研究|论文)", True),
    ("借权威", r"学界|业界|公认|专家(认为|指出)", True),
    ("作者或头衔", r"作者团队|研究团队|研究者们|(?:该文|论文|其)作者|Fellow|院士|教授|知名学者|著名学者|大牛|权威学者", True),
    ("复述类型标签", r"属于?[^，。；]{0,10}(采用|扩展|改进|评价|复用|基线|基准|背景)|直接采用其方法|在其基础上扩展改进|明确正面评价|仅复用其数据|作为对比基[线准]", True),
    ("“进行”加动词", r"进行了?[^，。；]{0,4}?(研究|分析|探讨|改进|扩展|评估|验证|比较|对比|优化|测试|实验)", False),
    ("“随着”开头", r"随着[^。]{0,20}的(发展|进步|兴起|普及)", True),
    ("破折号", r"——|—|--", True),
    ("感叹号", r"[！!]", True),
    ("Markdown 装饰", r"\*\*|__|`|^#+\s", True),
    ("“的”过多", r"(?:[^的]*的){5,}", False),
]
_RULES = [(n, re.compile(p), hard) for n, p, hard in STYLE_RULES]
HARD = {n for n, _, hard in STYLE_RULES if hard} | {"无中文", "缺失", "原始记录里没有的数字"}
LEN_MIN, LEN_MAX, LEN_HARD = 20, 95, 130  # 按字符计（英文名也算字符）；超过 LEN_HARD 视为硬性


def normalize(t: str) -> str:
    """只做不改变意思的整理：去空白和外层成对引号、半角标点改全角、补句号。"""
    t = re.sub(r"\s+", " ", str(t or "")).strip()
    while len(t) >= 2 and (t[0], t[-1]) in (('"', '"'), ("'", "'"), ("“", "”")):
        t = t[1:-1].strip()
    cjk = r"[一-鿿]"
    for a, b in ((",", "，"), (";", "；"), (":", "："), ("?", "？")):
        t = re.sub(rf"(?<={cjk})\s*{re.escape(a)}\s*", b, t)
        t = re.sub(rf"\s*{re.escape(a)}\s*(?={cjk})", b, t)
    t = re.sub(rf"(?<={cjk})\s*\(\s*([^()]*?)\s*\)", r"（\1）", t)
    if t.count('"') >= 2 and t.count('"') % 2 == 0:
        parts = t.split('"')
        t = "".join(p + ("“" if i % 2 == 0 else "”") if i < len(parts) - 1 else p for i, p in enumerate(parts))
    if t:
        if t[-1] == "”":
            if len(t) < 2 or t[-2] not in "。？":
                t += "。"
        elif t[-1] not in "。？":
            t = t.rstrip("，；：、.") + "。"
    return t


def style_hits(text: str) -> list[str]:
    """返回命中的文风规则名（不含数字核对）。report.py 也用它复查旧运行。"""
    t = text or ""
    hits = [n for n, rx, _ in _RULES if rx.search(t)]
    if not re.search(r"[一-鿿]{6,}", t):
        hits.append("无中文")
    n = len(t)
    if n > LEN_HARD:
        hits.append(f"过长（{n} 字）")
    elif n > LEN_MAX:
        hits.append(f"偏长（{n} 字）")
    elif 0 < n < LEN_MIN:
        hits.append(f"过短（{n} 字）")
    return hits


def _is_hard(hit: str) -> bool:
    return hit in HARD or hit.startswith("过长") or hit.startswith("原始记录里没有的数字")


def _src(e: dict) -> str:
    return " ".join(str(x) for x in (e.get("section"), e.get("quote"), e.get("rationale"), e.get("title"), e.get("year"),
                                     e.get("target"), _cite_short(e.get("title"))) if x)


def bad_numbers(text: str, e: dict) -> list[str]:
    """数字核对：句子里出现的数字（含 4.1 这类编号）必须能在原始记录里找到。"""
    src = _src(e)
    return [n for n in re.findall(r"\d+(?:\.\d+)*", text or "") if n not in src]


def _cite_short(title: str | None) -> str:
    """施引论文简称：标题冒号前不超过 4 个词、24 个字符的部分（如 G3R、TP-Link），没有就返回空串。"""
    head = (title or "").split(":")[0].strip()
    return head if ":" in (title or "") and 1 <= len(head) <= 24 and len(head.split()) <= 4 else ""


def clean_rationale(t: str) -> str:
    """模板用：分析员理由的最小清洗。只删标签复述分句、替换破折号和感叹号、统一标点，不改事实。"""
    t = normalize(t)
    t = re.sub(r"——|—|--", "，", t).replace("！", "。").replace("!", "。")
    t = re.sub(r"[，；]\s*(?:均|亦)?属于?[^，。；]{0,12}(?:采用|扩展|改进|继承|评价|复用|基线|背景|局限|方法|模型|数据)[^，。；]{0,6}(?=[，。；]|$)", "", t)
    t = re.sub(r"[，；]{2,}", "，", t)
    t = re.sub(r"[，；、]+。", "。", t)
    t = re.sub(r"。{2,}", "。", t)
    return t.strip()


def template(e: dict) -> str:
    lab = SHORT_LABELS.get(e["label"], LABELS.get(e["label"], e["label"]))
    body = clean_rationale(e.get("rationale") or "")
    return f"{lab}：{body}" if body else lab


def _check(text: str, e: dict) -> list[str]:
    hits = style_hits(text) if text else ["缺失"]
    nums = bad_numbers(text, e)
    if nums:
        hits.append("原始记录里没有的数字：" + "、".join(nums))
    return hits


def _slim(e: dict) -> dict:
    return {"eid": e["eid"], "cite": _cite_short(e.get("title")), "title": e.get("title"), "target": e.get("target"),
            "type": SHORT_LABELS.get(e["label"], e["label"]), "section": e.get("section"), "quote": e.get("quote"),
            "rationale": e.get("rationale")}


async def _write_chunk(llm, target: dict, chunk: list[dict]) -> dict:
    user = (f"目标论文：{target.get('title')}（简称 {target.get('short')}）\n"
            f"证据记录（target 是被引用的那篇目标论文）：\n{json.dumps([_slim(e) for e in chunk], ensure_ascii=False, indent=0)}")
    j = await llm.json_call(REPORT_SYS, user, agent="reporter", role="reporter", thinking=True, max_tokens=12000)
    return {k: normalize(v) for k, v in (j.get("items") or {}).items() if isinstance(v, str)}


async def _rewrite_chunk(llm, target: dict, rows: list[tuple[dict, str, list[str]]]) -> dict:
    data = [_slim(e) | {"previous": prev, "problems": hits} for e, prev, hits in rows]
    user = (f"目标论文：{target.get('title')}（简称 {target.get('short')}）\n{REWRITE_TIP}\n"
            f"{json.dumps(data, ensure_ascii=False, indent=0)}")
    j = await llm.json_call(REPORT_SYS, user, agent="reporter", role="reporter", thinking=True, max_tokens=12000)
    return {k: normalize(v) for k, v in (j.get("items") or {}).items() if isinstance(v, str)}


async def write_report_text(llm, target: dict, evidence: list[dict], chunk_size: int = 10) -> dict:
    """返回 {"items": {eid: 句子}, "summary": "", "_style": 检查记录}。

    每条证据另写入 e["text_check"]（status: ok / rewritten / template，first_hits，final_hits），
    run.py 随后把证据存进 evidence.json，report.py 据此在附录说明文风检查结果。
    """
    chunks = [evidence[i:i + chunk_size] for i in range(0, len(evidence), chunk_size)]
    errors: list[str] = []

    async def first(chunk):
        try:
            return await _write_chunk(llm, target, chunk)
        except RuntimeError as ex:
            errors.append(f"首写调用失败：{ex}"[:160])
            return {}

    items: dict[str, str] = {}
    for part in await asyncio.gather(*(first(c) for c in chunks)):
        items.update(part)

    first_hits = {e["eid"]: _check(items.get(e["eid"], ""), e) for e in evidence}
    todo = [e for e in evidence if first_hits[e["eid"]]]
    rewritten: dict[str, str] = {}
    if todo:
        async def again(chunk):
            try:
                return await _rewrite_chunk(llm, target, [(e, items.get(e["eid"], ""), first_hits[e["eid"]]) for e in chunk])
            except RuntimeError as ex:
                errors.append(f"重写调用失败：{ex}"[:160])
                return {}
        for part in await asyncio.gather(*(again(todo[i:i + chunk_size]) for i in range(0, len(todo), chunk_size))):
            rewritten.update(part)

    out, style = {}, {"rules": [n for n, _, _ in STYLE_RULES] + ["数字核对", f"长度 {LEN_MIN}–{LEN_MAX} 字"],
                      "checked": len(evidence), "ok": [], "rewritten": {}, "template": {}, "soft_kept": {}, "errors": errors}
    for e in evidence:
        eid = e["eid"]
        h1 = first_hits[eid]
        if not h1:
            out[eid], status, final = items[eid], "ok", []
            style["ok"].append(eid)
        else:
            rw = rewritten.get(eid)
            cand = rw or items.get(eid, "")
            final = _check(cand, e)
            if cand and not any(_is_hard(h) for h in final):
                if rw:
                    out[eid], status = cand, "rewritten"
                    style["rewritten"][eid] = h1
                else:
                    out[eid], status = cand, "ok"
                    style["ok"].append(eid)
                if final:
                    style["soft_kept"][eid] = final
            else:
                out[eid], status = template(e), "template"
                style["template"][eid] = final or h1
        e["text_check"] = {"status": status, "first_hits": h1, "final_hits": final if (status != "ok" or final) else []}
    return {"items": out, "summary": "", "_style": style}
