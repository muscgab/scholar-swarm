"""本地服务：静态托管 Console 与运行结果，并提供按调研任务隔离的 Commander 对话接口。

启动：python3 -m swarm.server   （只监听 127.0.0.1:8765）
- POST /api/chat   {"text": "...", "run_id": "...|null"} → 和对应调研任务的 Commander 说话：
      - 指定历史 run_id：基于该次运行的真实 coverage/evidence 回答追问；
      - 指定正在运行的 run_id：查实时进度、回答待确认问题、或随时停止；
      - run_id 为空（新对话）或发出新查人指令：新建独立 run_id 及其专属对话窗口。
- POST /api/answer {"run_id", "qid", "answer", "label"} → 点选项回答对应运行的 Commander 提问
- GET  /api/chat?run_id=X&since=N → 对应调研任务的专属对话记录（runs/<run_id>/chat.jsonl；run_id 为空返回未绑定运行的新对话）
- GET  /api/state → 当前运行与待回答的问题
- GET  /api/network → 网络路由设置（每类下载走本机还是远程机器）；POST 同路径保存，下一次运行生效
- GET  /api/network/probe?host=X → 用 ssh 试连远程机器（只执行 true，不传数据；主机名只接受 ssh 配置里的别名格式）
"""
from __future__ import annotations

import asyncio
import json
import re
import time

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .board import Board
from .gateway import ROUTES, load_network, save_network, validate_network
from .llm import LLM, Ledger, _llm_config
from .run import DEFAULTS, ROOT, new_run_id, run_session

app = FastAPI()
STATE = {"session": None, "task": None, "run_id": None, "instruction": None, "switch": None}
LEGACY_CHAT_FILE = ROOT / "runs" / "chat.jsonl"
NEW_CHAT_FILE = ROOT / "runs" / "_new_chat.jsonl"
(ROOT / "runs").mkdir(exist_ok=True)
_LEGACY_CHAT: list[dict] = []
if LEGACY_CHAT_FILE.exists():
    for _line in LEGACY_CHAT_FILE.open(encoding="utf-8"):
        _line = _line.strip()
        if not _line:
            continue
        try:
            _LEGACY_CHAT.append(json.loads(_line))
        except json.JSONDecodeError:
            pass
# 按任务隔离的内存对话缓存：key = run_id 字符串，或 "" 表示未绑定运行的“新对话”窗口
CHAT_BY_RUN: dict[str, list[dict]] = {}
_EVENT_SEED_SIZE: dict[str, int] = {}
_chat_llm: LLM | None = None
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")


def _norm_run_id(run_id: str | None) -> str | None:
    if run_id is None:
        return None
    rid = str(run_id).strip()
    if not rid:
        return None
    if not _RUN_ID_RE.match(rid) or ".." in rid or "/" in rid or "\\" in rid:
        raise HTTPException(400, "非法的 run_id")
    return rid


def _chat_file(run_id: str | None):
    if not run_id:
        return NEW_CHAT_FILE
    d = ROOT / "runs" / run_id
    d.mkdir(parents=True, exist_ok=True)
    return d / "chat.jsonl"


def _seed_from_events(run_id: str) -> list[dict]:
    """命令行/配置启动且无 chat.jsonl 的历史运行：只读提取 Commander 原始播报作为初始对话，不写回磁盘。"""
    evp = ROOT / "runs" / run_id / "events.jsonl"
    if not evp.exists():
        return []
    out: list[dict] = []
    t0: float | None = None
    for line in evp.open(encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        et = ev.get("type")
        d = ev.get("data") or {}
        ts_val = ev.get("ts")
        if et == "run_start" and isinstance(ts_val, (int, float)):
            t0 = float(ts_val)
        if isinstance(ts_val, (int, float)):
            ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts_val))
        elif t0 is not None and isinstance(ev.get("t"), (int, float)):
            ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t0 + float(ev["t"])))
        else:
            ts_str = ""
        rec = None
        if et == "user_msg":
            rec = {"who": "user", "text": d.get("text", ""), "run_id": run_id}
        elif ev.get("agent") == "commander" and et == "say":
            rec = {"who": "commander", "text": d.get("text", ""), "run_id": run_id}
        elif et == "question":
            rec = {"who": "commander", "text": d.get("text", ""), "run_id": run_id, "kind": "question",
                   "qid": d.get("qid"), "options": d.get("options"), "why": d.get("why"), "timeout": d.get("timeout")}
        elif et == "answer":
            if d.get("how") == "用户回答":
                rec = {"who": "user", "text": d.get("answer", ""), "run_id": run_id, "kind": "answer", "qid": d.get("qid")}
            else:
                rec = {"who": "commander", "text": f"（{d.get('how')}）", "run_id": run_id, "kind": "note"}
        elif et == "run_end":
            if d.get("stopped"):
                pass
            elif d.get("error"):
                rec = {"who": "commander", "text": f"这次调研出错停止：{str(d['error'])[:200]}", "run_id": run_id, "kind": "run_end"}
            else:
                c = d.get("coverage") or {}
                rep = f"/runs/{run_id}/report.html" if (ROOT / "runs" / run_id / "report.html").exists() else None
                rec = {"who": "commander", "text": f"调研结束：共收录有效引用 {c.get('签发证据', 0)} 篇，有分歧 {c.get('存疑', 0)} 篇。报告已生成。",
                       "run_id": run_id, "kind": "run_end"}
                if rep:
                    rec["report"] = rep
        if rec and rec.get("text"):
            rec["id"] = len(out) + 1
            rec["ts"] = ts_str
            rec["_from_events"] = True
            out.append(rec)
    return out


def get_chat_list(run_id: str | None) -> list[dict]:
    key = run_id or ""
    if key in CHAT_BY_RUN:
        # 若该运行只靠 events.jsonl 合成且无专属 chat.jsonl，文件增长时同步刷新（如命令行运行进行中）
        if run_id and key in _EVENT_SEED_SIZE and not (ROOT / "runs" / run_id / "chat.jsonl").exists():
            evp = ROOT / "runs" / run_id / "events.jsonl"
            sz = evp.stat().st_size if evp.exists() else 0
            if sz != _EVENT_SEED_SIZE[key]:
                rows = _seed_from_events(run_id)
                for i, r in enumerate(rows, 1):
                    r["id"] = i
                CHAT_BY_RUN[key] = rows
                _EVENT_SEED_SIZE[key] = sz
        return CHAT_BY_RUN[key]
    rows: list[dict] = []
    if not run_id:
        # 新对话窗口：只读兼容旧全局 chat.jsonl 中未绑定运行的闲聊 + 新对话专属文件
        for c in _LEGACY_CHAT:
            if not c.get("run_id"):
                rows.append(dict(c))
        if NEW_CHAT_FILE.exists():
            for line in NEW_CHAT_FILE.open(encoding="utf-8"):
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    else:
        fp = ROOT / "runs" / run_id / "chat.jsonl"
        has_legacy = [dict(c) for c in _LEGACY_CHAT if c.get("run_id") == run_id]
        if fp.exists():
            # 若存在专属文件，按原样读取；若之前有旧全局记录且专属文件首条不重复，则把旧记录放前面保持完整
            file_rows = []
            for line in fp.open(encoding="utf-8"):
                line = line.strip()
                if line:
                    try:
                        file_rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
            if has_legacy and file_rows and not file_rows[0].get("_migrated"):
                rows = has_legacy + file_rows
            else:
                rows = file_rows
        elif has_legacy:
            rows = has_legacy
        else:
            evp = ROOT / "runs" / run_id / "events.jsonl"
            _EVENT_SEED_SIZE[key] = evp.stat().st_size if evp.exists() else 0
            rows = _seed_from_events(run_id)
    # 规范化该窗口内严格递增的 id（从 1 起）
    for i, r in enumerate(rows, 1):
        r["id"] = i
    CHAT_BY_RUN[key] = rows
    return rows


def chat_add(who: str, text: str, run_id: str | None = None, **kw) -> dict:
    rows = get_chat_list(run_id)
    fp = _chat_file(run_id)
    # 若该运行首次落盘新消息且此前仅有事件合成基底，先将基底一并固化以免重启后 id 漂移
    if run_id and not fp.exists() and rows and any(r.get("_from_events") for r in rows):
        with fp.open("w", encoding="utf-8") as fh:
            for r in rows:
                clean = {k: v for k, v in r.items() if k != "_from_events"}
                clean["_migrated"] = True
                fh.write(json.dumps(clean, ensure_ascii=False) + "\n")
        _EVENT_SEED_SIZE.pop(run_id, None)
    rec = {"id": (rows[-1]["id"] + 1) if rows else 1, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
           "who": who, "text": text, "run_id": run_id} | kw
    rows.append(rec)
    with fp.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def llm() -> LLM:
    global _chat_llm
    cfg_sig = _llm_config()  # 每次校验 .env / 环境变量，缺失时抛清晰 RuntimeError，改动后自动热重载
    if _chat_llm is None or (_chat_llm.key, _chat_llm.base_url, _chat_llm.model, _chat_llm.thinking_mode) != cfg_sig:
        # 对话用的模型调用单独记账，事件写在 runs/_chat/
        to = min(120.0, float(DEFAULTS.get("llm_timeout_s") or 120.0))
        _chat_llm = LLM(Ledger(DEFAULTS.get("budget_usd")), Board(ROOT / "runs" / "_chat"), concurrency=2, timeout_s=to)
    return _chat_llm


def running() -> bool:
    t = STATE["task"]
    return bool(t and not t.done())


def _infer_run_entry(rd) -> dict | None:
    """当 runs/index.json 不存在或未收录某运行目录时，从目录内文件自动合成索引项（只读，不写盘）。"""
    if not rd.is_dir() or rd.name.startswith(("_", ".")):
        return None
    if not (rd / "events.jsonl").exists() and not (rd / "coverage.json").exists():
        return None
    rid = rd.name
    status = "done"
    ins = rid
    ev_cnt = None
    when = ""
    cov_p = rd / "coverage.json"
    if cov_p.exists():
        try:
            raw = json.loads(cov_p.read_text(encoding="utf-8"))
            c = raw.get("coverage") or {}
            t = raw.get("teacher") or {}
            ins = raw.get("instruction") or t.get("name") or ins
            if "签发证据" in c:
                ev_cnt = c.get("签发证据")
        except Exception:
            pass
    else:
        status = "stopped"
        cfg_p = rd / "config.json"
        if cfg_p.exists():
            try:
                cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
                ins = (cfg.get("teacher") or {}).get("name") or ins
            except Exception:
                pass
    if ev_cnt is None and (rd / "evidence.json").exists():
        try:
            ev_cnt = len(json.loads((rd / "evidence.json").read_text(encoding="utf-8")))
        except Exception:
            pass
    try:
        mtime = max((p.stat().st_mtime for p in (cov_p, rd / "events.jsonl") if p.exists()), default=rd.stat().st_mtime)
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
    except OSError:
        when = ""
    row = {"run_id": rid, "status": status, "time": when, "instruction": ins}
    if ev_cnt is not None:
        row["evidence"] = ev_cnt
    return row


def _build_run_index() -> list[dict]:
    """合并本地 runs/index.json 与磁盘实际存在的运行目录：既保留完整本地历史，又让克隆后无 index.json 时自动发现示例运行。"""
    runs_dir = ROOT / "runs"
    runs_dir.mkdir(exist_ok=True)
    idx_file = runs_dir / "index.json"
    out: list[dict] = []
    seen: set[str] = set()
    if idx_file.exists():
        try:
            for r in json.loads(idx_file.read_text(encoding="utf-8")):
                rid = r.get("run_id")
                if rid and (runs_dir / rid).is_dir() and rid not in seen:
                    out.append(r)
                    seen.add(rid)
        except Exception:
            pass
    discovered: list[tuple[float, dict]] = []
    for rd in runs_dir.iterdir():
        if rd.name in seen:
            continue
        ent = _infer_run_entry(rd)
        if ent:
            try:
                mt = rd.stat().st_mtime
            except OSError:
                mt = 0.0
            discovered.append((mt, ent))
    discovered.sort(key=lambda x: x[0], reverse=True)
    for _, ent in discovered:
        out.append(ent)
    return out


def _run_index_meta(run_id: str) -> dict:
    for r in _build_run_index():
        if r.get("run_id") == run_id:
            return r
    return {}


def status_text(run_id: str | None = None) -> str:
    """给对话模型的“当前窗口对应调研状态”：严格绑定 run_id，只放真实数据，回答时不得超出这些。"""
    S = STATE["session"]
    bg_note = ""
    if running() and STATE["run_id"] and STATE["run_id"] != run_id:
        bg_note = f"\n（后台另有一项正在运行的调研：{STATE['run_id']}，指令“{STATE['instruction']}”。）"

    # 1) 当前窗口正是正在运行的调研
    if run_id and running() and S and STATE["run_id"] == run_id:
        b = S.board
        cmd = b.agents.get("commander", {})
        person = (b.notes.get("person") or {}).get("label")
        papers = [c["short"] for c in (b.notes.get("selection_rule") or {}).get("chosen", [])]
        an = [a for a in b.agents.values() if a["role"] == "analyst"]
        busy = sum(1 for a in an if a["status"] in ("working", "thinking"))
        return (f"本窗口绑定正在进行的调研：指令“{STATE['instruction']}”，运行编号 {STATE['run_id']}，已进行 {int(time.time() - b.t0)} 秒。\n"
                f"总控当前：{cmd.get('status')}，{cmd.get('activity') or '—'}。\n"
                f"已确认学者：{person or '尚未确认'}；代表作：{'、'.join(papers) or '尚未选出'}。\n"
                f"精读分析员 {len(an)} 个（工作中 {busy}）；已收录有效引用 {len(S.issued)} 篇，未收录 {len(S.filtered)} 篇，有分歧 {len(S.uncertain)} 篇；"
                f"模型调用 {S.ledger.total['calls']} 次，估算费用 ${S.ledger.total['list_cost']:.3f}。\n"
                f"待用户回答的问题：{len(S.human.pending)} 个。")

    # 2) 当前窗口绑定了某次历史/已结束运行
    if run_id:
        rd = ROOT / "runs" / run_id
        meta = _run_index_meta(run_id)
        cov_p = rd / "coverage.json"
        ev_p = rd / "evidence.json"
        if not rd.exists():
            return f"本窗口指向运行 {run_id}，但未找到该运行目录。{bg_note}"
        parts = [f"本窗口绑定历史调研任务：{run_id}（状态：{meta.get('status') or '已结束'}，时间：{meta.get('time') or '未知'}）。"]
        if cov_p.exists():
            try:
                raw = json.loads(cov_p.read_text(encoding="utf-8"))
                c = raw.get("coverage") or {}
                teacher = raw.get("teacher") or {}
                ins = raw.get("instruction") or meta.get("instruction") or ""
                if ins:
                    parts.append(f"原始指令：“{ins}”")
                if teacher.get("name"):
                    parts.append(f"目标学者：{teacher.get('name')}{('（' + teacher.get('label') + '）') if teacher.get('label') else ''}")
                reps = c.get("代表作") or [p.get("short") for p in (raw.get("papers") or []) if p.get("short")]
                parts.append(f"代表作：{'、'.join(reps) or '无'}；精读 {c.get('深读合计', '未知')} 篇，收录有效引用 {c.get('签发证据', 0)} 篇，有分歧 {c.get('存疑', 0)} 篇，未收录 {c.get('过滤合计', '未知')} 篇。")
                per_paper = c.get("各代表作") or {}
                if per_paper:
                    pp_lines = []
                    for ps, pv in per_paper.items():
                        pp_lines.append(f"  - {ps}：去重后引用 {pv.get('merged')}，排除自引 {pv.get('self_excluded')}，初筛 {pv.get('triaged')}，可分析全文 {pv.get('readable')}，精读 {pv.get('deep_read')}，收录 {pv.get('issued')}")
                    parts.append("各代表作引用统计：\n" + "\n".join(pp_lines))
                stop = raw.get("stop") or {}
                if stop.get("reason"):
                    parts.append(f"停止理由：{stop['reason']}")
                led = raw.get("ledger") or {}
                if led:
                    parts.append(f"模型调用：{led.get('calls', 0)} 次，估算费用 ${float(led.get('list_cost') or 0):.4f}。")
                unc = raw.get("uncertain") or []
                if unc:
                    parts.append("有分歧暂未收录的论文：" + "；".join(str(x)[:60] for x in unc[:8]))
            except Exception:
                parts.append("coverage.json 读取失败。")
        else:
            parts.append("本次运行尚未生成 coverage.json（可能中途停止或早期失败）。")
        if ev_p.exists():
            try:
                evs = json.loads(ev_p.read_text(encoding="utf-8"))
                if evs:
                    ev_lines = []
                    for e in evs[:15]:
                        pres = "、".join(p.get("name", "") for p in (e.get("prestige") or []))
                        ev_lines.append(
                            f"  - {e.get('eid')} [{e.get('label_zh')}] {e.get('title')}（{e.get('year') or ''}，代表作 {e.get('target') or ''}）"
                            + (f"｜头衔作者：{pres}" if pres else "")
                            + (f"｜理由：{str(e.get('rationale') or '')[:90]}" if e.get("rationale") else "")
                        )
                    parts.append(f"已收录的有效引用（共 {len(evs)} 篇）：\n" + "\n".join(ev_lines))
            except Exception:
                pass
        if (rd / "report.html").exists():
            parts.append(f"报告路径：runs/{run_id}/report.html。")
        return "\n".join(parts) + bg_note

    # 3) 未绑定运行的“新对话”窗口
    return f"本窗口是尚未启动调研的新对话窗口。用户说要查某位学者时即可新建独立调研任务。{bg_note}"


CHAT_SYS = """你是“学者引用影响力调研”系统的总控助手，正在和用户对话。
每个调研任务都有自己独立的对话窗口：你只代表“当前状态”中绑定的这次调研任务回答问题，不要把不同任务混在一起。
你的能力：用户说要查某位学者（姓名，最好加机构），你就新建一次独立调研任务——确认学者身份（拿不准会问用户）、挑选代表作、快速初筛并精读引用论文、独立复核结果、生成中文调研报告和引用明细表。你也能按用户要求停止正在进行的调研，或在历史调研窗口中严格基于该次运行的真实数据回答追问。
先判断用户这句话的意图，只能是下面一种（“当前状态”里写了哪些情况成立）：
- stop：要你停止、取消、别查了、停下、先停一下正在进行的调研（只在有调研进行时成立；问“什么时候停”“会不会停”之类的问题不算）。
- research：要你去查某位学者（出现人名并要求查/调研/看看；注意：如果只是追问本次调研中某篇引用论文或某位作者的细节，不算 research，算 chat）。
- answer：在回答本窗口正在等的那个问题（只在“本窗口正在等用户回答的问题”存在时成立）：选了某个选项，或描述了方向、合作者、代表作、主页等。
- confirm：同意你刚问的“要不要停掉当前调研、改查新的人”（只在你刚这样问过时成立）。
- deny：不同意上面那件事，继续当前调研。
- chat：其他一切（打招呼、问你在不在、问本次调研的进度/结果/某篇引用论文细节、问怎么用、对选项有疑问、提意见、闲聊）。
拿不准是 stop 还是别的时，按 chat 处理并在回复里问清楚，不要擅自停。
例子：
- “你停止”“停下吧，先别查了”“取消” → stop；“停止的话结果会保存吗？” → chat。
- “改查俞凯老师吧”“换成王瑞”“帮我看看上海交大的俞凯” → research。即使当前有调研在跑也判 research：是否切换由系统来问，你不要自己在 reply 里问。
- “E02 那篇论文为什么算直接采用？”“这次一共排除了多少篇？” → chat（追问本次调研结果）。
- 你问过要不要切换之后：“好”“换吧”“行” → confirm；“算了”“不用，继续” → deny。
- 本窗口有问题在等回答时：“做对话系统的那位”“第二个” → answer；“这几个人有什么区别？” → chat。
回答：中文，平实易懂、简短直接（1–4 句），像同事说话；不要使用“签发”“分诊”“证据”“红队审计”“消歧”等内部术语，直接说“收录/有效引用”“初筛”“精读”“独立复核”“确认学者身份”。进度和数字只能严格根据“当前状态”与“本窗口近期对话”回答，状态里没有的就明确说不知道，不要编。
只输出 JSON：{"intent": "stop|research|answer|confirm|deny|chat", "reply": "给用户的话"}"""

STOP_RE = re.compile(r"(停止|停下|停掉|停一下|别查了|不查了|不用查了|取消|中止|终止|暂停|\bstop\b)", re.I)


def context_text(run_id: str | None) -> str:
    """意图判断与回答用的上下文：绑定运行的真实状态 + 本窗口近期对话 + 本窗口待答问题 + 待确认改查。"""
    parts = [status_text(run_id)]
    S = STATE["session"]
    if run_id and running() and S and STATE["run_id"] == run_id and S.human.pending:
        rows = get_chat_list(run_id)
        q = next((c for c in reversed(rows) if c.get("kind") == "question" and c.get("qid") in S.human.pending), None)
        if q:
            parts.append("本窗口正在等用户回答的问题：" + q["text"] + "\n选项：" +
                         "；".join(f"{o['label']}（{'、'.join(o.get('papers') or [])}）" for o in q.get("options") or []))
    sw = STATE.get("switch")
    if sw and sw.get("from_run") == run_id:
        parts.append(f"你刚在本窗口问过用户：要不要停掉后台正在跑的调研、改查“{sw['text']}”。")
    recent = [c for c in get_chat_list(run_id) if c.get("kind") != "note"][-10:]
    if recent:
        hist = "\n".join(f"- {'用户' if c.get('who') == 'user' else 'Commander'}：{str(c.get('text') or '')[:220]}" for c in recent)
        parts.append("本窗口近期对话：\n" + hist)
    return "\n\n".join(parts)


async def stop_run(wait: float = 20) -> bool:
    t = STATE["task"]
    if not (t and not t.done()):
        return False
    t.cancel()
    try:
        await asyncio.wait_for(asyncio.shield(t), wait)
    except (asyncio.CancelledError, asyncio.TimeoutError, Exception):  # noqa  取消后的收尾由 run_session 完成
        pass
    return True


def forward(run_id: str):
    def fn(ev: dict):
        d = ev.get("data") or {}
        if ev["agent"] == "commander" and ev["type"] == "say":
            chat_add("commander", d.get("text", ""), run_id=run_id)
        elif ev["type"] == "question":
            chat_add("commander", d.get("text", ""), run_id=run_id, kind="question", qid=d.get("qid"),
                     options=d.get("options"), why=d.get("why"), timeout=d.get("timeout"))
        elif ev["type"] == "answer" and d.get("how") != "用户回答":
            chat_add("commander", f"（{d.get('how')}）", run_id=run_id, kind="note")
        elif ev["type"] == "run_end":
            if d.get("stopped"):
                pass  # “已停止”那句由 run_session 的 say 转进来
            elif d.get("error"):
                chat_add("commander", f"这次调研出错停止：{d['error'][:200]}", run_id=run_id, kind="run_end")
            else:
                c = d.get("coverage") or {}
                chat_add("commander", f"调研结束：共收录有效引用 {c.get('签发证据', 0)} 篇，有分歧 {c.get('存疑', 0)} 篇。报告已生成。",
                         run_id=run_id, kind="run_end", report=f"/runs/{run_id}/report.html")
    return fn


def start_run(text: str, user_text: str | None = None, ack: str | None = None) -> str:
    run_id = new_run_id("ask")
    STATE.update(run_id=run_id, instruction=text)
    if user_text:
        chat_add("user", user_text, run_id=run_id)
    if ack:
        chat_add("commander", ack, run_id=run_id)

    def hook(S):
        STATE["session"] = S
        S.board.listeners.append(forward(run_id))

    async def go():
        try:
            await run_session(dict(DEFAULTS), text, run_id, interactive=True, on_session=hook)
        except Exception as e:  # noqa  错误已写入事件流并转进对话
            print("run failed:", repr(e))
    STATE["task"] = asyncio.create_task(go())
    return run_id


class Msg(BaseModel):
    text: str
    run_id: str | None = None


class Ans(BaseModel):
    run_id: str
    qid: str
    answer: str
    label: str | None = None


@app.get("/")
def home():
    return RedirectResponse("/console/index.html")


@app.get("/api/state")
def state():
    S = STATE["session"]
    pending = list(S.human.pending) if (S and running()) else []
    return {"running": running(), "run_id": STATE["run_id"], "instruction": STATE["instruction"], "pending": pending}


@app.get("/api/chat")
def chat_log(run_id: str | None = None, since: int = 0):
    rid = _norm_run_id(run_id)
    rows = get_chat_list(rid)
    return [{k: v for k, v in c.items() if not k.startswith("_")} for c in rows if c["id"] > since][-300:]


@app.post("/api/chat")
async def chat(m: Msg):
    text = m.text.strip()
    if not text:
        raise HTTPException(400, "消息为空")
    rid = _norm_run_id(m.run_id)
    S = STATE["session"]
    # 仅当本窗口正是当前在跑的任务且存在待答问题时，才把消息视作候选回答
    waiting = bool(rid and running() and S and STATE["run_id"] == rid and S.human.pending)
    ctx = context_text(rid)
    try:
        j = await llm().json_call(CHAT_SYS, f"当前状态：\n{ctx}\n\n用户说：{text}", agent="commander-chat",
                                  role="commander", thinking=False, max_tokens=600)
    except RuntimeError as e:  # 未配置密钥或模型不可用时：明显的停止词照样停；缺 key 直接提示配置方法
        err_msg = str(e)
        if "未配置 LLM_API_KEY" in err_msg:
            j = {"intent": "stop" if (running() and STOP_RE.search(text)) else "chat", "reply": err_msg}
        else:
            j = {"intent": "stop" if (running() and STOP_RE.search(text)) else "answer" if waiting else "chat",
                 "reply": "我这边模型调用暂时失败了，稍后再说一次？"}
    intent, reply = j.get("intent"), (j.get("reply") or "").strip()

    # 1) 发起全新调研（当前无运行）：直接建新 run_id 并把用户指令与回复写入新任务的独立对话窗口，不污染旧窗口
    if intent == "research" and not running():
        STATE["switch"] = None
        new_id = start_run(text, user_text=text, ack=reply or "好，开始查。")
        return {"ok": True, "run_id": new_id, "switched": True, "intent": intent}

    # 2) 确认切换新调研：先停旧，再建新 run_id 的独立对话窗口
    sw = STATE.get("switch")
    if intent == "confirm" and sw and sw.get("from_run") == rid:
        new_text = sw["text"]
        STATE["switch"] = None
        chat_add("user", text, run_id=rid)
        chat_add("commander", "好，先停掉当前运行的调研，开启新调研窗口。", run_id=rid)
        await stop_run()
        new_id = start_run(new_text, user_text=new_text, ack="已切换至新调研任务，开始查。")
        return {"ok": True, "run_id": new_id, "switched": True, "intent": intent}

    # 其余意图：留在当前窗口 rid 记录用户消息
    rec = chat_add("user", text, run_id=rid)
    rec["intent"] = intent

    if intent == "stop":
        STATE["switch"] = None
        if not running():
            chat_add("commander", reply or "现在没有在进行的调研。", run_id=rid)
            return {"ok": True, "run_id": rid, "intent": intent}
        active_id = STATE["run_id"]
        if rid != active_id:
            chat_add("commander", f"好，马上停止后台正在运行的调研（{active_id}）。", run_id=rid)
        else:
            chat_add("commander", "好，马上停。", run_id=rid)
        await stop_run()
        return {"ok": True, "run_id": rid, "stopped": active_id, "intent": intent}

    if intent == "answer" and waiting:
        qid = next(iter(S.human.pending))
        S.human.answer(qid, text)
        return {"ok": True, "run_id": rid, "answered": qid, "intent": intent}

    if intent == "deny" and sw and sw.get("from_run") == rid:
        STATE["switch"] = None
        chat_add("commander", reply or "好，继续当前的调研。", run_id=rid)
        return {"ok": True, "run_id": rid, "intent": intent}

    if intent == "research" and running():
        STATE["switch"] = {"text": text, "from_run": rid}
        chat_add("commander", f"我还在查“{STATE['instruction']}”（{STATE['run_id']}）。要停掉它、改查这位吗？", run_id=rid)
        return {"ok": True, "run_id": rid, "intent": intent}

    chat_add("commander", reply or "嗯。", run_id=rid)
    return {"ok": True, "run_id": rid, "intent": intent}


@app.post("/api/answer")
def answer(a: Ans):
    S = STATE["session"]
    if not S or STATE["run_id"] != a.run_id or not running():
        raise HTTPException(404, "这次运行已不在进行")
    if not S.human.answer(a.qid, a.answer):
        raise HTTPException(409, "这个问题已经不在等待中")
    chat_add("user", a.label or a.answer, run_id=a.run_id, kind="answer", qid=a.qid)
    return {"ok": True}


class NetCfg(BaseModel):
    remote_host: str | None = None
    routes: dict = {}
    fallback: bool = True


@app.get("/api/network")
def network_get():
    return {"config": load_network(), "routes": ROUTES, "running": running(),
            "fixed_local": "查论文信息（OpenAlex / Semantic Scholar）、模型调用、GitHub / Hugging Face、网页搜索——使用本地 .env / 环境变量中的 API Key，密钥不离开本机"}


@app.post("/api/network")
def network_set(c: NetCfg):
    try:
        v = save_network(getattr(c, "model_dump", c.dict)())
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"config": v, "applies": "当前有调研在进行，新设置从下一次运行开始生效" if running() else "下一次运行生效"}


@app.get("/api/network/probe")
async def network_probe(host: str | None = None):
    try:
        host = validate_network({"remote_host": host})["remote_host"] if host else load_network()["remote_host"]
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not host:
        return {"remote_host": None, "ok": None}
    t0 = time.time()
    p = await asyncio.create_subprocess_exec("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "LogLevel=ERROR",
                                             host, "true", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        rc = await asyncio.wait_for(p.wait(), 12)
    except asyncio.TimeoutError:
        p.kill()
        await p.wait()
        rc = None
    return {"remote_host": host, "ok": rc == 0, "secs": round(time.time() - t0, 2)}


@app.get("/runs/index.json")
def runs_index():
    return _build_run_index()


app.mount("/console", StaticFiles(directory=ROOT / "console", html=True), name="console")
app.mount("/runs", StaticFiles(directory=ROOT / "runs"), name="runs")

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
