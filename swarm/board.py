"""共享黑板 + 事件流。事件按行写入 events.jsonl，Console 读取它做实时显示与回放。"""
from __future__ import annotations

import json
import time
from pathlib import Path


class Board:
    def __init__(self, run_dir: Path):
        self.run_dir = run_dir
        run_dir.mkdir(parents=True, exist_ok=True)
        self.f = open(run_dir / "events.jsonl", "w", encoding="utf-8")
        self.seq = 0
        self.t0 = time.time()
        # 黑板：各阶段的结构化状态
        self.papers: dict[str, dict] = {}      # 施引论文 id -> 元数据与处理状态
        self.drafts: dict[str, dict] = {}      # 施引论文 id -> Analyst 草稿
        self.evidence: list[dict] = []         # 已签发的正式证据
        self.persons: dict[str, dict] = {}     # 人物核验缓存
        self.decisions: list[dict] = []        # Commander 决策
        self.notes: dict = {}
        self.agents: dict[str, dict] = {}      # 节点注册表：身份、父节点、状态
        self.counts = {"drafts": 0, "evidence": 0, "persons": 0, "filtered": 0, "uncertain": 0}
        self.listeners: list = []              # 外部订阅（如对话服务把 Commander 的话转进对话记录）
        self.tx_dir = run_dir / "transcripts"  # 每个智能体的完整对话（提示词、回复、推理、工具调用与结果），按需加载
        self.tx_files: dict[str, object] = {}
        self.tx_tools: dict[str, dict] = {}    # agent -> {tool_call_id: 工具名}

    def emit(self, type_: str, agent: str, data: dict | None = None, parent: str | None = None,
             trigger: str | None = None):
        self.seq += 1
        ev = {"seq": self.seq, "t": round(time.time() - self.t0, 3),
              "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "type": type_, "agent": agent,
              "parent": parent, "trigger": trigger, "data": data or {}}
        self.f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        self.f.flush()
        for fn in self.listeners:
            try:
                fn(ev)
            except Exception:  # noqa  订阅方出错不影响运行
                pass
        return ev

    # ---- Console 用的语义化事件 ----
    def spawn(self, aid: str, role: str, label: str, parent: str | None = None, info: dict | None = None):
        self.agents[aid] = {"id": aid, "role": role, "label": label, "parent": parent, "status": "idle",
                            "activity": "", "info": info or {}}
        return self.emit("spawn", aid, {"role": role, "label": label, "info": info or {}}, parent=parent)

    def status(self, aid: str, status: str, activity: str = ""):
        if aid in self.agents:
            self.agents[aid].update(status=status, activity=activity)
        return self.emit("status", aid, {"status": status, "activity": activity})

    def say(self, aid: str, text: str):
        return self.emit("say", aid, {"text": text})

    def thought(self, aid: str, text: str):
        t = " ".join((text or "").split())
        return self.emit("thought", aid, {"text": t[:700] + ("…" if len(t) > 700 else "")})

    def msg(self, src: str, dst: str, kind: str, text: str, full: str | None = None):
        d = {"to": dst, "kind": kind, "text": text}
        if full and full != text:
            d["full"] = full  # 事件里的 text 是一句话摘要，full 是完整内容（对话窗口显示）
        return self.emit("msg", src, d)

    def tx(self, agent: str, rec: dict):
        """追加一条完整对话记录到 transcripts/<agent>.jsonl（不进事件流，Console 打开对话窗口时再读）。"""
        f = self.tx_files.get(agent)
        if f is None:
            self.tx_dir.mkdir(exist_ok=True)
            safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in agent)
            f = self.tx_files[agent] = open(self.tx_dir / f"{safe}.jsonl", "a", encoding="utf-8")
        tools = self.tx_tools.setdefault(agent, {})
        for tc in rec.get("tool_calls") or []:
            tools[tc.get("id")] = tc.get("name")
        if rec.get("role") == "tool" and rec.get("tool_call_id") in tools:
            rec["tool_name"] = tools[rec["tool_call_id"]]
        f.write(json.dumps({"t": round(time.time() - self.t0, 3), **rec}, ensure_ascii=False) + "\n")
        f.flush()

    def write(self, aid: str, key: str, summary: str):
        if key in self.counts and key not in ("filtered", "uncertain"):
            self.counts[key] = {"drafts": len(self.drafts), "evidence": len(self.evidence),
                                "persons": len(self.persons)}[key]
        return self.emit("board", aid, {"key": key, "summary": summary, "counts": dict(self.counts)})

    def bump(self, key: str, aid: str, summary: str):
        self.counts[key] += 1
        return self.emit("board", aid, {"key": key, "summary": summary, "counts": dict(self.counts)})

    def decision_trace(self, aid: str, action: str, why: str, detail: dict | None = None):
        rec = {"agent": aid, "action": action, "why": why, "detail": detail or {}}
        self.decisions.append(rec)
        return self.emit("decision", aid, rec)

    def snapshot(self):
        snap = {"papers": self.papers, "drafts": self.drafts, "evidence": self.evidence,
                "persons": self.persons, "decisions": self.decisions, "notes": self.notes,
                "agents": self.agents, "counts": self.counts}
        (self.run_dir / "blackboard.json").write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")

    def close(self):
        self.snapshot()
        self.f.close()
        for f in self.tx_files.values():
            f.close()
