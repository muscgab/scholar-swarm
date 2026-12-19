"""任务级断点续跑（Checkpoint / Resume）。

按 (代表作 short, 施引论文 item_key) 原子落盘初筛（triage）与单篇精读/复核终局（issued / filtered / uncertain）到
`<run_dir>/checkpoint.json`。中断后使用 `--resume <prev_run_dir>` 重跑时，已完成的初筛和精读/复核 case 直接复用，
跳过重复的 LLM 调用，同时仍会补发对应的黑板/事件记录以便报告与前端视图保持完整。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger(__name__)

CHECKPOINT_VERSION = 1


def _case_key(target: str, item_key: str) -> str:
    return f"{target}::{item_key}"


class RunCheckpoint:
    """线程/协程内轻量级 JSON 断点存储（原子落盘 + 写节流）。"""

    def __init__(self, run_dir: Path, resume_from: Path | str | None = None, flush_interval_s: float = 2.0):
        self.path = run_dir / "checkpoint.json"
        self.flush_interval_s = flush_interval_s
        self._dirty = False
        self._last_flush = time.monotonic()
        self.data: dict = {
            "version": CHECKPOINT_VERSION,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "resumed_from": str(resume_from) if resume_from else None,
            "triage": {},
            "cases": {},
        }
        self._hits = {"triage": 0, "cases": 0}
        if resume_from:
            src = Path(resume_from)
            if src.is_dir():
                src = src / "checkpoint.json"
            self._load(src)

    def _load(self, src: Path) -> None:
        if not src.exists():
            log.warning("checkpoint file not found at %s; starting fresh", src)
            return
        try:
            raw = json.loads(src.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("triage"), dict):
                    self.data["triage"].update(raw["triage"])
                if isinstance(raw.get("cases"), dict):
                    self.data["cases"].update(raw["cases"])
                self._dirty = True
        except Exception as exc:
            log.warning("failed to load checkpoint %s: %r", src, exc)

    def get_triage(self, target: str, item_key: str) -> dict | None:
        hit = self.data["triage"].get(_case_key(target, item_key))
        if hit is not None:
            self._hits["triage"] += 1
            return json.loads(json.dumps(hit))
        return None

    def save_triage(self, target: str, item_key: str, tri: dict) -> None:
        # 只存可 JSON 序列化的核心字段，去掉体积较大的临时 _text
        slim = {k: v for k, v in tri.items() if k != "_text"}
        self.data["triage"][_case_key(target, item_key)] = slim
        self._mark_dirty()

    def get_case(self, target: str, item_key: str) -> dict | None:
        hit = self.data["cases"].get(_case_key(target, item_key))
        if hit is not None:
            self._hits["cases"] += 1
            return json.loads(json.dumps(hit))
        return None

    def save_case(self, target: str, item_key: str, outcome: str, draft: dict, payload: dict | None = None) -> None:
        self.data["cases"][_case_key(target, item_key)] = {
            "outcome": outcome,
            "draft": draft,
            "payload": payload,
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._mark_dirty(force=True)

    def _mark_dirty(self, force: bool = False) -> None:
        self._dirty = True
        now = time.monotonic()
        if force or (now - self._last_flush) >= self.flush_interval_s:
            self.flush()

    def flush(self) -> None:
        if not self._dirty:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            tmp = self.path.with_suffix(f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
            self._dirty = False
            self._last_flush = time.monotonic()
        except Exception as exc:
            log.debug("failed to flush checkpoint %s: %r", self.path, exc)

    def stats(self) -> dict:
        return {
            "triage_saved": len(self.data["triage"]),
            "cases_saved": len(self.data["cases"]),
            "triage_hits": self._hits["triage"],
            "case_hits": self._hits["cases"],
            "resumed_from": self.data.get("resumed_from"),
        }
