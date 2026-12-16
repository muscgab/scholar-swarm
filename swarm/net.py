"""网络层：按主机限速、退避重试、本地缓存（重跑与回放不再联网）。"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import random
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from .env import get_env

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "cache" / "http"
UA = "scholar-swarm/0.1 (course project; polite crawler)"

# 每个主机两次请求之间的最小间隔（秒）。
# arxiv.org 网站（/abs /pdf /html）：robots.txt 对所有爬虫写明 Crawl-delay: 15（2026-12-16 核对），按 15.5 s；
# export.arxiv.org 的 API：使用条款要求 >= 3 s、单连接（该域名的 robots.txt 禁止爬取网页，只用于 API）。
HOST_GAP = {
    "api.semanticscholar.org": 1.5,
    "arxiv.org": 15.5,
    "export.arxiv.org": 3.2,
    "api.openalex.org": 0.3,
    "api.github.com": 2.5,
    "huggingface.co": 1.0,
    "en.wikipedia.org": 1.0,
    "api.search.tinyfish.ai": 2.2,
    "storage.googleapis.com": 0.0,
}
# 每个主机同时允许的连接数（默认 1）。storage.googleapis.com 是 arXiv 官方批量通道（Kaggle 页给出的 GCS 公开桶
# gs://arxiv-dataset，推荐多线程下载），4 路并发（用户确认的默认值）。arxiv.org 始终单连接 + 15.5 s。
HOST_CONC = {"storage.googleapis.com": 4}


def is_arxiv_host(host: str | None) -> bool:
    h = (host or "").lower()
    return h == "arxiv.org" or h.endswith(".arxiv.org")


class ForbiddenRedirect(Exception):
    """跳转到了不允许的主机（例如从出版商链接跳到 arxiv.org）：不跟随、不重试。"""


_ORIG_HOST: contextvars.ContextVar[str | None] = contextvars.ContextVar("orig_host", default=None)


class _SlowStreamError(Exception):
    """流式读取速度低于阈值或超过最大体积，强制断开并丢弃该连接。"""


# 配置了环境变量或 .env 里的可选 key 就自动带上（放请求头，不进 URL、不进缓存键、不进日志）
KEYED_HOSTS = {
    "api.openalex.org": (("OPENALEX_API_KEY",), lambda k: {"Authorization": f"Bearer {k}"}),
    "api.semanticscholar.org": (("SEMANTIC_SCHOLAR_API_KEY", "S2_API_KEY"), lambda k: {"x-api-key": k}),
    "api.github.com": (("GITHUB_TOKEN",), lambda k: {"Authorization": f"Bearer {k}"}),
}


@dataclass
class Resp:
    status: int | None
    data: object | None
    url: str
    cached: bool = False
    error: str | None = None


class Net:
    def __init__(self, on_wait=None):
        timeout = httpx.Timeout(connect=12.0, read=30.0, write=15.0, pool=30.0)
        try:
            transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0")  # 优先 IPv4，规避代理 TUN IPv6 半挂
        except Exception:  # noqa
            transport = None
        self.client = httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers={"User-Agent": UA}, transport=transport,
                                        event_hooks={"request": [self._on_request]})
        self.locks: dict[str, asyncio.Semaphore] = {}
        self.last: dict[str, float] = {}
        self.on_wait = on_wait  # 回调：限流等待时通知事件流
        self.auth: dict[str, dict] = {}
        for host, (env_names, mk) in KEYED_HOSTS.items():
            k = get_env(*env_names)
            if k:
                self.auth[host] = mk(k)

    async def _on_request(self, request: httpx.Request):
        """每次发请求（含自动跳转）都会经过这里：跳到别的主机时，arXiv 一律拒绝；其他主机按该主机的间隔等待。"""
        orig = _ORIG_HOST.get()
        host = request.url.host
        if not orig or host == orig:
            return
        if is_arxiv_host(host):
            raise ForbiddenRedirect(f"{orig} 跳转到 {host}，按 arXiv 规则拒绝")
        gap = HOST_GAP.get(host, 1.0)
        now = time.monotonic()
        t = max(now, self.last.get(host, 0.0) + gap)
        self.last[host] = t
        if t > now:
            await asyncio.sleep(t - now)

    def keyed(self) -> list[str]:
        return [h for h in self.auth]

    async def close(self):
        await self.client.aclose()

    def _cache_path(self, key: str, kind: str) -> Path:
        ext = {"json": ".json", "text": ".txt", "bytes": ".bin"}[kind]
        return CACHE / key[:2] / (key + ext)

    async def _stream_bytes(self, method: str, url: str, *, params, json_body, headers,
                            min_speed: float = 35_000.0, max_bytes: int = 50 * 1024 * 1024) -> tuple[int, str, bytes | None, str | None]:
        """流式读取字节体：首包 12 s 超时，5 s 后平均速率低于 min_speed 自动断开丢弃病连接。"""
        stream_timeout = httpx.Timeout(connect=10.0, read=12.0, write=10.0, pool=15.0)
        hdr = {**(headers or {}), "Connection": "close"}  # 每次大文件用干净连接，避免复用半挂 Keep-Alive
        async with self.client.stream(method, url, params=params, json=json_body, headers=hdr, timeout=stream_timeout) as r:
            status = r.status_code
            ra = r.headers.get("retry-after")
            if status != 200:
                return status, str(r.url), None, ra
            chunks: list[bytes] = []
            got = 0
            t0 = time.monotonic()
            async for chunk in r.aiter_bytes(65536):
                if not chunk:
                    continue
                chunks.append(chunk)
                got += len(chunk)
                if got > max_bytes:
                    raise _SlowStreamError(f"超过体积上限 {max_bytes}")
                dt = time.monotonic() - t0
                if dt >= 5.0 and (got / dt) < min_speed:
                    raise _SlowStreamError(f"下载速率过低 {got / dt / 1024:.1f} KB/s")
            return 200, str(r.url), b"".join(chunks), ra

    async def fetch(self, url: str, *, params=None, method="GET", json_body=None, kind="json",
                    cache=True, max_tries=6, headers=None, store=True,
                    total_timeout: float | None = None, per_try_timeout: float | None = None,
                    min_speed: float = 35_000.0) -> Resp:
        raw_key = json.dumps([method, url, params, json_body], sort_keys=True, ensure_ascii=False)
        key = hashlib.sha1(raw_key.encode()).hexdigest()
        f = self._cache_path(key, kind)
        meta = f.with_suffix(f.suffix + ".meta")
        if cache and f.exists():
            final_url = json.loads(meta.read_text(encoding="utf-8"))["url"] if meta.exists() else url
            if kind == "json":
                data = json.loads(f.read_text(encoding="utf-8"))
            elif kind == "text":
                data = f.read_text(encoding="utf-8")
            else:
                data = f.read_bytes()
            return Resp(200, data, final_url, cached=True)

        per_try = (45.0 if kind != "bytes" else None) if per_try_timeout is None else per_try_timeout

        async def _run() -> Resp:
            host = httpx.URL(url).host
            lock = self.locks.setdefault(host, asyncio.Semaphore(HOST_CONC.get(host, 1)))
            status = None
            last_err: str | None = None
            for attempt in range(max_tries):
                r = None
                ra = None
                final_url = url
                raw_bytes = None
                forbidden = False
                async with lock:
                    gap = HOST_GAP.get(host, 1.0)
                    dt = time.monotonic() - self.last.get(host, 0.0)
                    if dt < gap:
                        await asyncio.sleep(gap - dt)
                    tok = _ORIG_HOST.set(host)
                    try:
                        hdr = {**self.auth.get(host, {}), **(headers or {})} or None
                        if kind == "bytes":
                            coro = self._stream_bytes(method, url, params=params, json_body=json_body, headers=hdr, min_speed=min_speed)
                            status, final_url, raw_bytes, ra = await (asyncio.wait_for(coro, timeout=per_try) if per_try else coro)
                        else:
                            coro = self.client.request(method, url, params=params, json=json_body, headers=hdr)
                            r = await (asyncio.wait_for(coro, timeout=per_try) if per_try else coro)
                            status = r.status_code
                            final_url = str(r.url)
                            ra = r.headers.get("retry-after")
                            if status != 200:
                                last_err = f"HTTP {status}"
                    except ForbiddenRedirect as e:
                        status, forbidden, last_err = None, True, str(e)[:120]
                    except asyncio.TimeoutError:
                        r, status, raw_bytes, last_err = None, None, None, f"请求超时（>{per_try:.0f}s）"
                    except httpx.TimeoutException as e:
                        r, status, raw_bytes, last_err = None, None, None, f"网络超时：{type(e).__name__}"
                    except (httpx.HTTPError, _SlowStreamError) as e:
                        r, status, raw_bytes, last_err = None, None, None, repr(e)[:160]
                    finally:
                        _ORIG_HOST.reset(tok)
                        self.last[host] = time.monotonic()
                if forbidden:  # 跳到 arXiv 等禁止主机：不重试
                    return Resp(None, None, url, error=last_err)
                ok = (status == 200 and raw_bytes is not None) if kind == "bytes" else (r is not None and status == 200)
                if ok:
                    try:
                        data = raw_bytes if kind == "bytes" else (r.json() if kind == "json" else r.text)
                    except (ValueError, json.JSONDecodeError) as e:
                        ok, last_err = False, f"JSON 解析失败：{type(e).__name__}"
                if ok and not store:  # 不落盘（如 PDF：调用方只存解析后的文本）
                    return Resp(200, data, final_url)
                if ok:
                    f.parent.mkdir(parents=True, exist_ok=True)
                    if kind == "json":
                        f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                    elif kind == "text":
                        f.write_text(data, encoding="utf-8")
                    else:
                        f.write_bytes(data)
                    meta.write_text(json.dumps({"url": final_url, "fetched": time.strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
                    return Resp(200, data, final_url)
                if status in (401, 403, 404, 410) or (status == 400 and attempt >= 1):
                    return Resp(status, None, url, error=last_err or f"HTTP {status}")
                if attempt + 1 >= max_tries:
                    break
                max_wait = 30.0 if kind == "bytes" else 60.0
                if ra and ra.replace(".", "", 1).isdigit():
                    wait = min(max_wait, max(0.5, float(ra)))
                else:
                    wait = min(max_wait, 2 * 2 ** attempt) + random.random()
                if self.on_wait:
                    self.on_wait(host, status, wait)
                await asyncio.sleep(wait)
            return Resp(status, None, url, error=last_err)

        if total_timeout is not None:
            try:
                return await asyncio.wait_for(_run(), timeout=total_timeout)
            except asyncio.TimeoutError:
                return Resp(None, None, url, error=f"总时长超时（>{total_timeout:.0f}s）")
        return await _run()
