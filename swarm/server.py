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
import logging
import os
import re
import shutil
import time

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

log = logging.getLogger(__name__)
from pydantic import BaseModel
from starlette.middleware.gzip import GZipMiddleware

from .board import Board
from .gateway import ROUTES, load_network, save_network, validate_network
from .llm import LLM, Ledger, _llm_config
from .run import DEFAULTS, ROOT, _index_update, new_run_id, run_session

app = FastAPI()
app.add_middleware(GZipMiddleware, minimum_size=1024)
STATE = {"session": None, "task": None, "run_id": None, "instruction": None}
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
_EVENT_SEED_T0: dict[str, float | None] = {}
_RUN_INDEX_CACHE: tuple[tuple, list[dict]] | None = None
_RUN_ENTRY_CACHE: dict[str, tuple[tuple, dict | None]] = {}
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


def _seed_from_events(run_id: str, offset: int = 0, existing: list[dict] | None = None,
                      t0: float | None = None) -> tuple[list[dict], int, float | None]:
    """命令行/配置启动且无 chat.jsonl 的历史运行：增量只读提取 Commander 原始播报作为初始对话，不写回磁盘。"""
    evp = ROOT / "runs" / run_id / "events.jsonl"
    if not evp.exists():
        return (existing if existing is not None else []), 0, t0
    out: list[dict] = existing if existing is not None else []
    with evp.open("rb") as fh:
        if offset > 0:
            fh.seek(offset)
        new_pos = offset
        for raw_line in fh:
            if not raw_line.endswith(b"\n"):
                break  # 末行尚未写完，下次再读
            new_pos += len(raw_line)
            line = raw_line.decode("utf-8", "replace").strip()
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
    return out, new_pos, t0


def get_chat_list(run_id: str | None) -> list[dict]:
    key = run_id or ""
    if key in CHAT_BY_RUN:
        # 若该运行只靠 events.jsonl 合成且无专属 chat.jsonl，文件增长时增量刷新（如命令行运行进行中）
        if run_id and key in _EVENT_SEED_SIZE and not (ROOT / "runs" / run_id / "chat.jsonl").exists():
            evp = ROOT / "runs" / run_id / "events.jsonl"
            sz = evp.stat().st_size if evp.exists() else 0
            prev_pos = _EVENT_SEED_SIZE[key]
            if sz > prev_pos:
                rows, new_pos, new_t0 = _seed_from_events(run_id, offset=prev_pos, existing=CHAT_BY_RUN[key], t0=_EVENT_SEED_T0.get(key))
                CHAT_BY_RUN[key] = rows
                _EVENT_SEED_SIZE[key] = new_pos
                _EVENT_SEED_T0[key] = new_t0
            elif sz < prev_pos:
                rows, new_pos, new_t0 = _seed_from_events(run_id)
                CHAT_BY_RUN[key] = rows
                _EVENT_SEED_SIZE[key] = new_pos
                _EVENT_SEED_T0[key] = new_t0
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
            rows, new_pos, new_t0 = _seed_from_events(run_id)
            _EVENT_SEED_SIZE[key] = new_pos
            _EVENT_SEED_T0[key] = new_t0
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
    sess_p = rd / "session.json"
    if not (rd / "events.jsonl").exists() and not (rd / "coverage.json").exists():
        if not sess_p.exists():
            return None
        try:
            sd = json.loads(sess_p.read_text(encoding="utf-8"))
            when = sd.get("time") or time.strftime("%Y-%m-%d %H:%M", time.localtime(sess_p.stat().st_mtime))
            return {"run_id": rd.name, "status": sd.get("status") or "draft", "time": when, "instruction": sd.get("title") or "新调研"}
        except Exception as exc:
            log.debug("failed to parse session.json for %s: %r", rd.name, exc)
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
        except Exception as exc:
            log.debug("failed to parse coverage.json for %s: %r", rid, exc)
    else:
        status = "stopped"
        cfg_p = rd / "config.json"
        if cfg_p.exists():
            try:
                cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
                ins = (cfg.get("teacher") or {}).get("name") or ins
            except Exception as exc:
                log.debug("failed to parse config.json for %s: %r", rid, exc)
    if ev_cnt is None and (rd / "evidence.json").exists():
        try:
            ev_cnt = len(json.loads((rd / "evidence.json").read_text(encoding="utf-8")))
        except Exception as exc:
            log.debug("failed to parse evidence.json for %s: %r", rid, exc)
    try:
        mtime = max((p.stat().st_mtime for p in (cov_p, rd / "events.jsonl") if p.exists()), default=rd.stat().st_mtime)
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
    except OSError:
        when = ""
    row = {"run_id": rid, "status": status, "time": when, "instruction": ins}
    if ev_cnt is not None:
        row["evidence"] = ev_cnt
    return row


def _infer_run_entry_cached(rd) -> dict | None:
    name = rd.name
    if name.startswith(("_", ".")) or not rd.is_dir():
        return None
    def _st(p):
        try:
            s = p.stat()
            return (s.st_mtime_ns, s.st_size)
        except OSError:
            return None
    sig = (_st(rd / "coverage.json"), _st(rd / "events.jsonl"), _st(rd / "evidence.json"), _st(rd / "config.json"))
    hit = _RUN_ENTRY_CACHE.get(name)
    if hit and hit[0] == sig:
        return hit[1]
    ent = _infer_run_entry(rd)
    _RUN_ENTRY_CACHE[name] = (sig, ent)
    return ent


def _build_run_index() -> list[dict]:
    """合并本地 runs/index.json 与磁盘实际存在的运行目录：带 mtime 缓存，未变化时直接命中内存。"""
    global _RUN_INDEX_CACHE
    runs_dir = ROOT / "runs"
    runs_dir.mkdir(exist_ok=True)
    idx_file = runs_dir / "index.json"
    try:
        ist = idx_file.stat()
        idx_sig = (ist.st_mtime_ns, ist.st_size)
    except OSError:
        idx_sig = None
    try:
        dir_mtime = runs_dir.stat().st_mtime_ns
    except OSError:
        dir_mtime = 0
    cache_key = (idx_sig, dir_mtime)
    if _RUN_INDEX_CACHE is not None and _RUN_INDEX_CACHE[0] == cache_key:
        return _RUN_INDEX_CACHE[1]
    out: list[dict] = []
    seen: set[str] = set()
    if idx_sig is not None:
        try:
            for r in json.loads(idx_file.read_text(encoding="utf-8")):
                rid = r.get("run_id")
                if rid and (runs_dir / rid).is_dir() and rid not in seen:
                    out.append(r)
                    seen.add(rid)
        except Exception as exc:
            log.debug("failed to parse runs/index.json: %r", exc)
    discovered: list[tuple[float, dict]] = []
    for rd in runs_dir.iterdir():
        if rd.name in seen:
            continue
        ent = _infer_run_entry_cached(rd)
        if ent:
            try:
                mt = rd.stat().st_mtime
            except OSError:
                mt = 0.0
            discovered.append((mt, ent))
    discovered.sort(key=lambda x: x[0], reverse=True)
    for _, ent in discovered:
        out.append(ent)
    _RUN_INDEX_CACHE = (cache_key, out)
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

    # 1.5) 当前窗口是刚通过“新调研”创建的空白草稿会话（尚未启动调研）
    if _is_draft_session(run_id):
        return f"本窗口是刚刚新建的空白调研对话窗口（{run_id}），尚未启动任何调研任务。用户可以直接打招呼或提问，或在说出要查的学者姓名与机构后直接在本窗口启动调研。{bg_note}"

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
            except Exception as exc:
                log.debug("failed to read evidence.json for status_text (%s): %r", run_id, exc)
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
- chat：其他一切（打招呼、问你在不在、问本次调研的进度/结果/某篇引用论文细节、问怎么用、对选项有疑问、提意见、闲聊）。
拿不准是 stop 还是别的时，按 chat 处理并在回复里问清楚，不要擅自停。
例子：
- “你停止”“停下吧，先别查了”“取消” → stop；“停止的话结果会保存吗？” → chat。
- “查俞凯老师吧”“帮我看看上海交大的俞凯” → research。即使当前已有调研在跑也判 research，由系统直接拦截并提示，不要擅自承诺切换。
- “E02 那篇论文为什么算直接采用？”“这次一共排除了多少篇？” → chat（追问本次调研结果）。
- 本窗口有问题在等回答时：“做对话系统的那位”“第二个” → answer；“这几个人有什么区别？” → chat。
回答：中文，平实易懂、简短直接（1–4 句），像同事说话；不要使用“签发”“分诊”“证据”“红队审计”“消歧”等内部术语，直接说“收录/有效引用”“初筛”“精读”“独立复核”“确认学者身份”。进度和数字只能严格根据“当前状态”与“本窗口近期对话”回答，状态里没有的就明确说不知道，不要编。
只输出 JSON：{"intent": "stop|research|answer|chat", "reply": "给用户的话"}"""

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


def _session_file(run_id: str):
    return ROOT / "runs" / run_id / "session.json"


def _is_draft_session(run_id: str | None) -> bool:
    if not run_id:
        return False
    rd = ROOT / "runs" / run_id
    return (rd / "session.json").exists() and not (rd / "events.jsonl").exists() and not (rd / "coverage.json").exists()


def _create_draft_session() -> dict:
    global _RUN_INDEX_CACHE
    base = new_run_id("ask")
    run_id = base
    seq = 2
    while (ROOT / "runs" / run_id).exists():
        run_id = f"{base}-{seq}"
        seq += 1
    rd = ROOT / "runs" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    now_str = time.strftime("%Y-%m-%d %H:%M")
    meta = {"run_id": run_id, "status": "draft", "title": "新调研", "first_message": None, "time": now_str}
    _session_file(run_id).write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    entry = {"run_id": run_id, "status": "draft", "time": now_str, "instruction": "新调研"}
    _index_update(entry)
    _RUN_INDEX_CACHE = None
    return entry


def _maybe_set_session_title(run_id: str | None, text: str) -> str | None:
    """若是新会话且尚未命名，把用户的第一句话设为该会话标题并同步到 runs/index.json。"""
    global _RUN_INDEX_CACHE
    if not run_id:
        return None
    sp = _session_file(run_id)
    if not sp.exists():
        return None
    try:
        meta = json.loads(sp.read_text(encoding="utf-8"))
    except Exception as exc:
        log.debug("failed to read session.json for %s: %r", run_id, exc)
        return None
    if meta.get("first_message"):
        return None
    title = text.strip().replace("\n", " ")[:120] or "新调研"
    meta["first_message"] = title
    meta["title"] = title
    sp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    entry = {"run_id": run_id, "status": meta.get("status") or "draft", "time": meta.get("time") or time.strftime("%Y-%m-%d %H:%M"), "instruction": title}
    _index_update(entry)
    _RUN_INDEX_CACHE = None
    return title


def _session_title_for_run(run_id: str, fallback: str) -> str:
    sp = _session_file(run_id)
    if sp.exists():
        try:
            meta = json.loads(sp.read_text(encoding="utf-8"))
            if meta.get("first_message"):
                return meta["first_message"]
        except Exception as exc:
            log.debug("failed to read session title for %s: %r", run_id, exc)
    return fallback


def start_run(text: str, user_text: str | None = None, ack: str | None = None, run_id: str | None = None) -> str:
    global _RUN_INDEX_CACHE
    run_id = run_id or new_run_id("ask")
    display_title = _session_title_for_run(run_id, text)
    STATE.update(run_id=run_id, instruction=display_title)
    if user_text:
        chat_add("user", user_text, run_id=run_id)
    if ack:
        chat_add("commander", ack, run_id=run_id)
    _RUN_INDEX_CACHE = None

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


def _index_remove(run_id: str) -> None:
    idx_file = ROOT / "runs" / "index.json"
    if not idx_file.exists():
        return
    try:
        rows = json.loads(idx_file.read_text(encoding="utf-8"))
        if isinstance(rows, list):
            kept = [r for r in rows if r.get("run_id") != run_id]
            tmp = idx_file.with_suffix(f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(kept, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, idx_file)
    except Exception as exc:
        log.debug("failed to remove %s from runs/index.json: %r", run_id, exc)


@app.post("/api/sessions")
def create_session():
    """点击“新调研”时立即在运行栏目创建一个新的空会话（草稿态），用户第一句话自动成为标题。运行期间禁止创建新会话。"""
    if running():
        cur = STATE.get("instruction") or STATE.get("run_id") or "当前调研"
        raise HTTPException(409, f"当前已有调研正在运行（{cur}），运行期间不能创建新会话，请等待完成或先停止")
    entry = _create_draft_session()
    return {"ok": True, "run_id": entry["run_id"], "entry": entry}


@app.delete("/api/sessions/{run_id}")
def delete_session(run_id: str):
    """删除指定会话：移除 runs/<run_id>/ 目录、runs/index.json 条目与内存缓存（运行中禁止删除）。"""
    global _RUN_INDEX_CACHE
    if not _RUN_ID_RE.match(run_id) or run_id in (".", ".."):
        raise HTTPException(400, "非法的会话编号")
    if running() and STATE.get("run_id") == run_id:
        raise HTTPException(409, "该调研正在运行中，请先停止后再删除")
    runs_root = (ROOT / "runs").resolve()
    rd = (runs_root / run_id).resolve()
    if rd.parent != runs_root:
        raise HTTPException(400, "非法的会话路径")
    if rd.is_dir():
        shutil.rmtree(rd)
    _index_remove(run_id)
    CHAT_BY_RUN.pop(run_id, None)
    _RUN_ENTRY_CACHE.pop(run_id, None)
    _RUN_INDEX_CACHE = None
    if STATE.get("run_id") == run_id and not running():
        STATE.update(run_id=None, instruction=None, session=None)
    return {"ok": True, "deleted": run_id}


@app.post("/api/chat")
async def chat(m: Msg):
    text = m.text.strip()
    if not text:
        raise HTTPException(400, "消息为空")
    rid = _norm_run_id(m.run_id)
    draft = _is_draft_session(rid)
    title_set = _maybe_set_session_title(rid, text)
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
    extra = {"title": title_set} if title_set else {}

    # 1) 发起全新调研（当前无运行）：若当前已是新建草稿会话则直接复用该 run_id，否则新建独立 run_id
    if intent == "research" and not running():
        new_id = start_run(text, user_text=text, ack=reply or "好，开始查。", run_id=rid if draft else None)
        return {"ok": True, "run_id": new_id, "switched": True, "intent": intent, **extra}

    # 其余意图：留在当前窗口 rid 记录用户消息
    rec = chat_add("user", text, run_id=rid)
    rec["intent"] = intent

    if intent == "stop":
        if not running():
            chat_add("commander", reply or "现在没有在进行的调研。", run_id=rid)
            return {"ok": True, "run_id": rid, "intent": intent, **extra}
        active_id = STATE["run_id"]
        if rid != active_id:
            chat_add("commander", f"好，马上停止后台正在运行的调研（{active_id}）。", run_id=rid)
        else:
            chat_add("commander", "好，马上停。", run_id=rid)
        await stop_run()
        return {"ok": True, "run_id": rid, "stopped": active_id, "intent": intent, **extra}

    if intent == "answer" and waiting:
        qid = next(iter(S.human.pending))
        S.human.answer(qid, text)
        return {"ok": True, "run_id": rid, "answered": qid, "intent": intent, **extra}

    if intent == "research" and running():
        chat_add("commander", f"当前已有调研正在后台运行：“{STATE['instruction']}”（{STATE['run_id']}），同时只能运行一项调研。请等待它完成，或先发送“停止”后再发起新调研。", run_id=rid)
        return {"ok": True, "run_id": rid, "blocked": True, "active_run_id": STATE["run_id"], "intent": intent, **extra}

    chat_add("commander", reply or "嗯。", run_id=rid)
    return {"ok": True, "run_id": rid, "intent": intent, **extra}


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


_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@app.get("/api/runs/{run_id}/stream")
async def stream_run_events(run_id: str, request: Request, from_idx: int = 0):
    """SSE 增量事件流：按行 tail runs/<run_id>/events.jsonl，支持 Last-Event-ID 断线续传。"""
    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(status_code=400, detail="invalid run_id")
    evp = ROOT / "runs" / run_id / "events.jsonl"
    if not evp.parent.is_dir():
        raise HTTPException(status_code=404, detail="run not found")
    hdr_id = request.headers.get("last-event-id")
    if hdr_id and hdr_id.isdigit():
        from_idx = max(from_idx, int(hdr_id) + 1)
    start_idx = max(0, int(from_idx))

    async def _gen():
        idx = 0
        offset = 0
        last_ping = time.monotonic()
        while True:
            if await request.is_disconnected():
                break
            if evp.exists():
                try:
                    size = evp.stat().st_size
                    if size < offset:
                        offset = 0
                        idx = 0
                    if size > offset:
                        with evp.open("r", encoding="utf-8", errors="replace") as fh:
                            fh.seek(offset)
                            while True:
                                line = fh.readline()
                                if not line:
                                    break
                                if not line.endswith("\n"):
                                    break  # 半行尚未写完，下次再读
                                offset = fh.tell()
                                payload = line.strip()
                                if not payload:
                                    continue
                                if idx >= start_idx:
                                    yield f"id: {idx}\ndata: {payload}\n\n"
                                idx += 1
                                last_ping = time.monotonic()
                except OSError as exc:
                    log.debug("SSE read error for %s: %r", run_id, exc)
            is_live = running() and STATE.get("run_id") == run_id
            if not is_live and evp.exists() and (ROOT / "runs" / run_id / "coverage.json").exists():
                yield "event: eof\ndata: {}\n\n"
                break
            if time.monotonic() - last_ping >= 15.0:
                yield ": keepalive\n\n"
                last_ping = time.monotonic()
            await asyncio.sleep(0.35)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/runs/index.json")
def runs_index():
    return _build_run_index()


app.mount("/console", StaticFiles(directory=ROOT / "console", html=True), name="console")
app.mount("/runs", StaticFiles(directory=ROOT / "runs"), name="runs")

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
