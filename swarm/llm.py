"""OpenAI 兼容大语言模型客户端（默认 OpenCode Go · DeepSeek V4.1 Flash 1214）。

- API key / 端点 / 模型名通过环境变量或项目根目录 .env 读取，不打印、不落盘到日志。
- 支持任意 OpenAI 兼容接口（OpenCode Go、DeepSeek 官方 API、阿里云百炼、校内致远一号等）。
- 全局并发闸门 + 预算账本；429 / 5xx / 超时按指数退避重试。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import random
import time
import uuid

import httpx

from .env import get_env, normalize_chat_url, require_env

DEFAULT_BASE = "https://opencode.ai/inference/go/openai/v1/chat/completions"
UA = "scholar-swarm/0.1"
DEFAULT_MODEL = "deepseek-v4.1-flash"


def _llm_config(model_override: str | None = None) -> tuple[str, str, str, str]:
    """读取 (api_key, chat_url, model, thinking_mode)。"""
    key = require_env("LLM_API_KEY", "OPENCODE_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", purpose="大语言模型调用")
    raw_base = get_env("LLM_BASE_URL", "OPENAI_BASE_URL", default=DEFAULT_BASE) or DEFAULT_BASE
    base = normalize_chat_url(raw_base) or DEFAULT_BASE
    model = model_override or get_env("LLM_MODEL", default=DEFAULT_MODEL) or DEFAULT_MODEL
    thinking_mode = (get_env("LLM_THINKING_PARAM", default="auto") or "auto").lower()
    return key, base, model, thinking_mode


class Ledger:
    """预算账本：按角色累计 token 与额度。list_cost 为按标价折算的美元数。"""

    def __init__(self, budget_usd: float | None):
        self.budget = budget_usd
        self.total = {"calls": 0, "input": 0, "cached": 0, "output": 0, "reasoning": 0,
                      "list_cost": 0.0, "allowance": 0.0, "secs": 0.0}
        self.by_role: dict[str, dict] = {}

    def add(self, role: str, usage: dict, secs: float):
        oc = usage.get("opencode") or {}
        row = {"calls": 1, "input": usage.get("prompt_tokens", 0),
               "cached": (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
               "output": usage.get("completion_tokens", 0),
               "reasoning": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0),
               "list_cost": float(oc.get("list_cost") or 0), "allowance": float(oc.get("allowance") or 0),
               "secs": secs}
        for d in (self.total, self.by_role.setdefault(role, {k: 0 for k in self.total})):
            for k, v in row.items():
                d[k] += v
        return row

    def used_frac(self) -> float:
        return self.total["list_cost"] / self.budget if self.budget else 0.0


SLOT_WAIT_NOTE_S = 2.0  # 排队等槽超过这么久才在图上标出来


class LLM:
    PRIORITY_ROLES = frozenset({"verifier", "commander"})
    NO_SLOT_NOTE_ROLES = frozenset({"triage"})  # 初筛是汇总节点、调用极多，不发“排队等槽”事件

    def __init__(self, ledger: Ledger, board, concurrency: int = 10, model: str | None = None,
                 timeout_s: float | None = 300, priority_concurrency: int = 0):
        self.key, self.base_url, self.model, self.thinking_mode = _llm_config(model)
        self.ledger = ledger
        self.board = board
        self.timeout_s = None if timeout_s in (None, 0) else float(timeout_s)
        conc = max(1, int(concurrency or 10))
        p_conc = max(0, int(priority_concurrency or 0))
        if p_conc > 0 and conc > p_conc:
            self.pri_sem = asyncio.Semaphore(p_conc)
            self.sem = asyncio.Semaphore(conc - p_conc)
            self.split_slots = (p_conc, conc - p_conc)
        else:
            self.sem = asyncio.Semaphore(conc)
            self.pri_sem = self.sem
            self.split_slots = (0, conc)
        limits = httpx.Limits(max_connections=max(60, conc * 2), max_keepalive_connections=max(40, conc + 10))
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_s or 300.0, connect=30.0), limits=limits)
        self.inflight = 0
        self._drop_thinking_param = False

    def _should_send_disable_thinking(self) -> bool:
        if self._drop_thinking_param or self.thinking_mode == "off":
            return False
        if self.thinking_mode == "on":
            return True
        # auto 模式：OpenCode Go 与显式支持 thinking 参数的端点发送，其他第三方端点如拒收则自动降级
        return ("opencode.ai" in self.base_url.lower()) or ("deepseek" in self.model.lower())

    async def close(self):
        await self.client.aclose()

    async def chat(self, messages, *, agent: str, role: str, session: str | None = None, tools=None,
                   json_mode=False, thinking=True, max_tokens=6000, tries=5) -> dict:
        # 完整对话记录：只追加这次新出现的输入消息（已记过的打上 _tx 标记；助手回复在返回时记，不重复记）
        for m in messages:
            if m.get("_tx") or m.get("role") == "assistant":
                continue
            rec = {"dir": "in", "role": m.get("role"), "content": m.get("content") or "", "session": session, "call_role": role}
            if m.get("tool_call_id"):
                rec["tool_call_id"] = m["tool_call_id"]
            self.board.tx(agent, rec)
            m["_tx"] = 1
        body = {"model": self.model, "messages": [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages],
                "max_tokens": max_tokens}
        if tools:
            body["tools"] = tools
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if not thinking and self._should_send_disable_thinking():
            body["thinking"] = {"type": "disabled"}
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json",
                   "User-Agent": UA}
        if "opencode.ai" in self.base_url.lower():
            headers["x-opencode-session"] = session or str(uuid.uuid4())
        last_err = None
        slot = self.pri_sem if role in self.PRIORITY_ROLES else self.sem
        async with self._slot(slot, None if role in self.NO_SLOT_NOTE_ROLES else agent):
            self.inflight += 1
            try:
                for attempt in range(tries):
                    t0 = time.time()
                    ra = None
                    try:
                        req = self.client.post(self.base_url, json=body, headers=headers)
                        r = await (asyncio.wait_for(req, timeout=self.timeout_s) if self.timeout_s else req)
                        if r.status_code == 200:
                            d = r.json()
                            choices = d.get("choices") if isinstance(d, dict) else None
                            if not choices or not isinstance(choices[0], dict) or "message" not in choices[0]:
                                last_err = f"返回体缺少 choices：{str(d)[:160]}"
                            else:
                                secs = round(time.time() - t0, 2)
                                row = self.ledger.add(role, d.get("usage") or {}, secs)
                                self.board.emit("llm", agent, {"role": role, "secs": secs, "in": row["input"],
                                                               "cached": row["cached"], "out": row["output"],
                                                               "reasoning": row["reasoning"],
                                                               "cost": round(row["list_cost"], 6),
                                                               "total_cost": round(self.ledger.total["list_cost"], 5),
                                                               "inflight": self.inflight})
                                msg = choices[0]["message"]
                                tcs = []
                                for tc in msg.get("tool_calls") or []:
                                    fn = tc.get("function") or {}
                                    try:
                                        args = json.loads(fn.get("arguments") or "{}")
                                    except json.JSONDecodeError:
                                        args = fn.get("arguments")
                                    tcs.append({"id": tc.get("id"), "name": fn.get("name"), "args": args})
                                self.board.tx(agent, {"dir": "out", "role": "assistant", "content": msg.get("content") or "",
                                                      "reasoning": msg.get("reasoning_content") or "", "tool_calls": tcs,
                                                      "session": session, "call_role": role, "secs": secs, "in": row["input"],
                                                      "cached": row["cached"], "out": row["output"], "cost": round(row["list_cost"], 6),
                                                      "finish": choices[0].get("finish_reason")})
                                return msg | {"_finish": choices[0].get("finish_reason")}
                        else:
                            ra = r.headers.get("retry-after")
                            last_err = f"HTTP {r.status_code}: {r.text[:200]}"
                            # 兼容不支持非标准 thinking 字段的第三方 OpenAI 兼容网关：自动去掉后立即重试
                            if r.status_code in (400, 422) and "thinking" in body and "thinking" in r.text.lower():
                                body.pop("thinking", None)
                                self._drop_thinking_param = True
                                continue
                            if r.status_code not in (408, 409, 429, 500, 502, 503, 504):
                                break
                    except asyncio.TimeoutError:
                        last_err = f"单次模型调用超时（>{self.timeout_s:.0f}s）"
                    except httpx.TimeoutException as e:
                        last_err = f"模型调用超时：{e!r}"[:200]
                    except (httpx.HTTPError, json.JSONDecodeError) as e:
                        last_err = repr(e)[:200]
                    if attempt + 1 >= tries:
                        break
                    if ra and ra.replace(".", "", 1).isdigit():
                        wait = min(60.0, max(0.5, float(ra)))
                    else:
                        wait = min(60, 2 * 2 ** attempt) + random.random()
                    self.board.emit("llm_retry", agent, {"error": last_err, "wait": round(wait, 1), "attempt": attempt + 1})
                    await asyncio.sleep(wait)
            finally:
                self.inflight -= 1
        raise RuntimeError(f"LLM 调用失败：{last_err}")

    @contextlib.asynccontextmanager
    async def _slot(self, slot: asyncio.Semaphore, agent: str):
        """占用一个模型槽；排队超过 SLOT_WAIT_NOTE_S 秒才发 slot_wait 事件（前端把节点标成“排队等槽”），拿到槽后再发一次解除。"""
        waited = False
        try:
            await asyncio.wait_for(slot.acquire(), timeout=SLOT_WAIT_NOTE_S)
        except asyncio.TimeoutError:
            waited = agent is not None
            if waited:
                self.board.emit("slot_wait", agent, {"wait": True})
            await slot.acquire()
        try:
            if waited:
                self.board.emit("slot_wait", agent, {"wait": False})
            yield
        finally:
            slot.release()

    async def json_call(self, system: str, user: str, *, agent: str, role: str, thinking=False,
                        max_tokens=3000, session=None, json_tries: int = 2) -> dict:
        """要求返回 JSON 对象；解析失败时最多重试 json_tries - 1 次（有明确上限）。"""
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        for _ in range(max(1, json_tries)):
            m = await self.chat(msgs, agent=agent, role=role, json_mode=True, thinking=thinking,
                                max_tokens=max_tokens, session=session)
            txt = (m.get("content") or "").strip()
            try:
                obj = json.loads(txt)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                s, e = txt.find("{"), txt.rfind("}")
                if s >= 0 and e > s:
                    try:
                        obj = json.loads(txt[s:e + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass
        raise RuntimeError("模型未返回合法 JSON 对象")
