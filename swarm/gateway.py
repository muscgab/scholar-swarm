"""数据网关（代码服务，不是智能体）。

独立于 Commander：所有联网下载都经过它。默认全部走本机；也可在 Console 右上角“网络”配置
一台可选的远程 SSH 机器，按路由决定每类请求走哪台：

- gcs     ：GCS 公开桶里的 arXiv PDF（4 路并发）
- oa_pdf  ：其他开放 PDF（ACL Anthology、出版商等；每个主机单连接、间隔 1 s）
- arxiv   ：arXiv 本身（export.arxiv.org 的 HTML / PDF，间隔 3.2 s；arxiv.org 间隔 15.5 s）。
            始终只走一台机器、全局单连接；失败不改用另一台（避免两台机器同时访问 arXiv）。

查论文信息（OpenAlex、S2）、模型调用、GitHub / HF、网页搜索始终在本机：密钥来自本地 .env / 环境变量，不离开本机。
路由设置保存在 configs/network.json，下一次运行生效。
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
import json
import logging
import re
import time
from pathlib import Path

log = logging.getLogger(__name__)
from urllib.parse import quote, urlsplit

from .fulltext import RemoteBulkFetcher, RemoteFetcher
from .net import Net, is_arxiv_host
from .sources import fetch_pdf

ROOT = Path(__file__).resolve().parent.parent
NETWORK_FILE = ROOT / "configs" / "network.json"
GCS_ARXIV = "https://storage.googleapis.com/storage/v1/b/arxiv-dataset/o"
ROUTES = {"gcs": "arXiv 公开镜像 PDF（GCS）", "oa_pdf": "其他公开论文 PDF（ACL、出版商等）", "arxiv": "arXiv 原文（HTML / PDF）"}
MACHINES = ("local", "remote")
DEFAULT_NETWORK = {"remote_host": None, "routes": {"gcs": "local", "oa_pdf": "local", "arxiv": "local"},
                   "fallback": True}
_HOST_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def validate_network(d: dict) -> dict:
    """校验并补全路由设置；不合法的字段抛 ValueError。"""
    out = json.loads(json.dumps(DEFAULT_NETWORK))
    rh = d.get("remote_host", out["remote_host"])
    if rh in (None, ""):
        out["remote_host"] = None
    elif isinstance(rh, str) and _HOST_RE.match(rh):
        out["remote_host"] = rh
    else:
        raise ValueError("远程机器名只能是 ~/.ssh/config 里的主机别名（字母、数字、. _ -）")
    for k, v in (d.get("routes") or {}).items():
        if k not in ROUTES:
            raise ValueError(f"未知路由：{k}")
        if v not in MACHINES:
            raise ValueError(f"路由 {k} 只能是 local 或 remote")
        out["routes"][k] = v
    if "fallback" in d:
        out["fallback"] = bool(d["fallback"])
    if not out["remote_host"]:
        out["routes"] = {k: "local" for k in ROUTES}
    return out


def load_network(cfg: dict | None = None) -> dict:
    d = json.loads(json.dumps(DEFAULT_NETWORK))
    if NETWORK_FILE.exists():
        try:
            d = validate_network(json.loads(NETWORK_FILE.read_text(encoding="utf-8")))
        except Exception as exc:  # noqa  文件坏了就用默认值
            log.warning("failed to parse %s, falling back to default network: %r", NETWORK_FILE, exc)
    cfg = cfg or {}
    if "html_host" in cfg and not cfg["html_host"]:  # 旧配置：html_host 为 null 表示全走本机
        d["remote_host"] = None
    if cfg.get("network"):
        d = validate_network({**d, **cfg["network"], "routes": {**d["routes"], **(cfg["network"].get("routes") or {})}})
    return validate_network(d)


def save_network(d: dict) -> dict:
    v = validate_network(d)
    NETWORK_FILE.write_text(json.dumps(v, ensure_ascii=False, indent=1), encoding="utf-8")
    return v


class LocalArxiv:
    """本机 arXiv 通道：与 RemoteFetcher 接口相同；全局单连接，按主机间隔（net.HOST_GAP），任意两次 arXiv 请求至少隔 3.2 s。"""

    MIN_ANY = 3.2

    def __init__(self, net: Net, on_status=None):
        self.net = net
        self.on_status = on_status or (lambda *a: None)
        self.heap: list = []
        self.items: dict[str, dict] = {}
        self.seq = itertools.count()
        self.wake = asyncio.Event()
        self.pump_task = None
        self.last_any = 0.0
        self.dead = False
        self.stats = {"sent": 0, "ok": 0, "fail": 0, "cancelled": 0}

    def request(self, url: str, prio: float) -> asyncio.Future:
        it = self.items.get(url)
        if it and it["state"] != "cancelled":
            if it["state"] == "pending" and prio > it["prio"]:
                it["prio"] = prio
                heapq.heappush(self.heap, (-prio, next(self.seq), url))
                self.wake.set()
            return it["fut"]
        fut = asyncio.get_event_loop().create_future()
        self.items[url] = {"prio": prio, "fut": fut, "state": "pending"}
        if self.dead:
            fut.set_result(None)
            return fut
        heapq.heappush(self.heap, (-prio, next(self.seq), url))
        self.wake.set()
        if not self.pump_task:
            self.pump_task = asyncio.create_task(self._pump())
        return fut

    def cancel(self, url: str) -> bool:
        it = self.items.get(url)
        if it and it["state"] == "pending":
            it["state"] = "cancelled"
            self.stats["cancelled"] += 1
            if not it["fut"].done():
                it["fut"].set_result(None)
            return True
        return False

    def pending(self) -> int:
        return sum(1 for it in self.items.values() if it["state"] == "pending")

    def _die(self):
        self.dead = True
        for it in self.items.values():
            if not it["fut"].done():
                it["fut"].set_result(None)

    async def _pump(self):
        try:
            while True:
                while not self.heap:
                    self.wake.clear()
                    await self.wake.wait()
                neg, _, url = heapq.heappop(self.heap)
                it = self.items.get(url)
                if not it or it["state"] != "pending" or -neg != it["prio"]:
                    continue
                it["state"] = "sent"
                self.stats["sent"] += 1
                wait = self.MIN_ANY - (time.monotonic() - self.last_any)
                if wait > 0:
                    await asyncio.sleep(wait)
                self.on_status("working", f"arXiv {url.split('//', 1)[-1][:60]}；排队 {self.pending()}")
                res = None
                try:
                    r = await self.net.fetch(url, kind="bytes", store=False, cache=False, max_tries=2, total_timeout=90.0,
                                             min_speed=8_000.0)
                    res = {"status": r.status, "url": r.url, "data": r.data, "error": None if r.data else (r.error or "fetch_failed")}
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa
                    res = {"status": None, "url": url, "data": None, "error": repr(e)[:160]}
                finally:
                    self.last_any = time.monotonic()
                it["state"] = "done"
                self.stats["ok" if res and res["status"] == 200 and res["data"] else "fail"] += 1
                if not it["fut"].done():
                    it["fut"].set_result(res)
                if self.pending() == 0:
                    self.on_status("idle", "")
        finally:
            self._die()

    async def close(self):
        self._die()
        if self.pump_task and not self.pump_task.done():
            self.pump_task.cancel()


class Gateway:
    def __init__(self, board, cfg: dict):
        self.b = board
        self.ncfg = load_network(cfg)
        self.routes = self.ncfg["routes"]
        self.remote_host = self.ncfg["remote_host"]
        self.fallback = self.ncfg["fallback"]
        self.net = Net(on_wait=lambda h, s, w: self._mstat("local", "waiting", f"{h} 返回 {s}，退避 {w:.0f}s"))
        self.bulk = (RemoteBulkFetcher(self.remote_host, gcs_conc=4, on_status=lambda st, t: self._mstat("remote", st, t))
                     if self.remote_host else None)
        if self.routes["arxiv"] == "remote" and self.remote_host:
            self.arxiv = RemoteFetcher(self.remote_host, on_status=lambda st, t: self._mstat("remote", st, t))
            self.arxiv_machine = "remote"
        else:
            self.arxiv = LocalArxiv(self.net, on_status=lambda st, t: self._mstat("local", st, t))
            self.arxiv_machine = "local"
        self.local_active = 0
        self.counts = {m: {"ok": 0, "fail": 0} for m in MACHINES}
        self.spawned = False

    # ---------------------------------------------------------------- 节点与状态
    def label(self, m: str) -> str:
        return "本机" if m == "local" else "远程机器"  # 隐私：运行数据不写 SSH 主机别名

    def route_text(self) -> str:
        parts = [f"{ROUTES[k]} → {self.label(v)}" for k, v in self.routes.items()]
        return "；".join(parts) + f"；失败时改用另一台：{'是（arXiv 除外）' if self.fallback and self.remote_host else '否'}"

    def spawn_nodes(self):
        b = self.b
        b.spawn("gateway", "gateway", "下载调度", parent=None,
                info={"desc": "独立管理所有联网下载，按设置分配给本机或远程机器，自动限速、重试与缓存",
                      "routes": self.routes, "remote": bool(self.remote_host), "fallback": self.fallback})
        mine = [ROUTES[k] for k, v in self.routes.items() if v == "local"]
        b.spawn("machine-local", "machine", "本机", parent="gateway",
                info={"desc": "这台电脑：查论文信息（OpenAlex / Semantic Scholar）、模型调用、GitHub / Hugging Face、网页搜索（本地 .env / 环境变量中的 API Key，只在本机使用）"
                              + ("；另负责：" + "、".join(mine) if mine else ""), "machine": "local"})
        if self.remote_host:
            theirs = [ROUTES[k] for k, v in self.routes.items() if v == "remote"]
            b.spawn("machine-remote", "machine", "远程机器", parent="gateway",
                    info={"desc": "远程机器（经 SSH）：" + ("、".join(theirs) if theirs else "当前没有分配任务，仅作失败时的备用"),
                          "machine": "remote"})
        b.write("gateway", "network", "下载分配：" + self.route_text())
        self.spawned = True

    def _mstat(self, m: str, st: str, txt: str):
        if not self.spawned or getattr(self.b.f, "closed", False):
            return
        nid = "machine-local" if m == "local" else "machine-remote"
        if nid in self.b.agents:
            self.b.status(nid, st, txt)

    def _local_begin(self, what: str):
        self.local_active += 1
        self._mstat("local", "working", f"下载中 {self.local_active}｜{what[:60]}")

    def _local_end(self, ok: bool):
        self.local_active = max(0, self.local_active - 1)
        self.counts["local"]["ok" if ok else "fail"] += 1
        self._mstat("local", "working" if self.local_active else "idle",
                    f"下载中 {self.local_active}；完成 {self.counts['local']['ok']}，失败 {self.counts['local']['fail']}" if self.local_active else "")

    def finish(self):
        b = self.b
        b.status("gateway", "done", "完成")
        st = getattr(self.bulk, "stats", {}) if self.bulk else {}
        ax = getattr(self.arxiv, "stats", {})
        b.write("gateway", "network_stats",
                f"本机下载：成功 {self.counts['local']['ok']}，失败 {self.counts['local']['fail']}；"
                + (f"远程机器批量通道：发出 {st.get('sent', 0)}，成功 {st.get('ok', 0)}，失败 {st.get('fail', 0)}"
                   f"（排队超时 {st.get('queued_timeout', 0)}，下载超时 {st.get('download_timeout', 0)}）；" if self.bulk else "")
                + f"arXiv 通道（{self.label(self.arxiv_machine)}）：发出 {ax.get('sent', 0)}，成功 {ax.get('ok', 0)}，取消 {ax.get('cancelled', 0)}")
        for m, nid in (("local", "machine-local"), ("remote", "machine-remote")):
            if nid in b.agents:
                worked = (self.counts["local"]["ok"] + self.counts["local"]["fail"] > 0) if m == "local" else bool(
                    (st.get("sent") or 0) or (self.arxiv_machine == "remote" and ax.get("sent")))
                b.status(nid, "done" if worked or m == "local" else "idle", "")

    # ---------------------------------------------------------------- 下载
    def _order(self, kind: str) -> list[str]:
        first = self.routes.get(kind, "local")
        if not self.remote_host:
            return ["local"]
        other = "local" if first == "remote" else "remote"
        return [first, other] if self.fallback else [first]

    async def gcs_name(self, arxiv_id: str) -> str | None:
        """GCS 桶里该论文最新版本 PDF 的对象名；桶里没有返回 None（目录查询不读缓存）。"""
        m = re.fullmatch(r"(\d{4})\.(\d{4,5})(?:v\d+)?", arxiv_id or "")
        if not m:
            return None
        prefix = f"arxiv/arxiv/pdf/{m.group(1)}/{m.group(1)}.{m.group(2)}v"
        data = None
        for mach in self._order("gcs"):
            if mach == "remote" and self.bulk:
                rb = await self.bulk.fetch(f"{GCS_ARXIV}?prefix={quote(prefix, safe='')}&fields=items(name,size)",
                                           tries=2, queue_timeout=300.0, total_timeout=15.0, read_timeout=10.0, min_speed=0.0)
                if rb and rb.get("status") == 200 and rb.get("data"):
                    try:
                        data = json.loads(rb["data"].decode("utf-8", "replace"))
                    except Exception:  # noqa
                        data = None
            elif mach == "local":
                r = await self.net.fetch(GCS_ARXIV, params={"prefix": prefix, "fields": "items(name,size)"},
                                         cache=False, max_tries=2, total_timeout=16.0)
                data = r.data if isinstance(r.data, dict) else None
            if data is not None:
                break
        items = (data or {}).get("items") or []
        vers = [(int(v.group(1)), it["name"]) for it in items if (v := re.search(r"v(\d+)\.pdf$", it.get("name", "")))]
        return max(vers)[1] if vers else None

    async def pdf(self, url: str, kind: str) -> tuple[bytes | None, str, str]:
        """下载一篇 PDF：返回（字节, 最终网址, 走的机器）。arXiv 主机的网址一律交给 arXiv 通道。"""
        host = (urlsplit(url).hostname or "").lower()
        if is_arxiv_host(host):
            r = await self.arxiv.request(url, prio=900)
            if r and r.get("status") == 200 and r.get("data") and r["data"][:5] == b"%PDF-":
                return r["data"], r.get("url") or url, self.arxiv_machine
            return None, url, ""
        gcs = kind == "gcs"
        for mach in self._order(kind):
            if mach == "remote" and self.bulk:
                rb = await self.bulk.fetch(url, tries=2, queue_timeout=600.0, total_timeout=30.0 if gcs else 22.0, read_timeout=15.0)
                if rb and rb.get("status") == 200 and rb.get("data") and rb["data"][:5] == b"%PDF-":
                    return rb["data"], rb.get("url") or url, "remote"
                if rb and rb.get("status") in (401, 403, 404, 410) and gcs:
                    return None, url, ""  # GCS 明确没有：不必换机器
            elif mach == "local":
                self._local_begin(url.split("//", 1)[-1])
                r = await fetch_pdf(self.net, url, store=False, max_tries=2, total_timeout=28.0 if gcs else 20.0)
                ok = bool(r and r.data)
                self._local_end(ok)
                if ok:
                    return r.data, r.url, "local"
        return None, url, ""

    async def close(self):
        if self.bulk:
            await self.bulk.close()
        await self.arxiv.close()
        await self.net.close()
