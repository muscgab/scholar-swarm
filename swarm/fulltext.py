"""全文获取（代码服务，不是智能体）。

- 解析结果缓存：PDF / HTML 不落原文件，只存解析后的文本（gzip JSON，约为原 PDF 的 1%）。
- 远程 arXiv 通道（RemoteFetcher）：经一条独立 SSH 连接在远程机器上顺序取 arXiv（全局单连接；
  export.arxiv.org 间隔 >= 3.2 s，arxiv.org 间隔 >= 15.5 s）；跨主机跳转一律拒绝；按优先级出队，可提级或取消；
  单次读超时后重启这条连接（最多 3 次），只让这一篇失败。
- 远程批量通道（RemoteBulkFetcher）：GCS 公开桶 PDF（4 路并发）与其他开放 PDF（每个主机单独排队、单连接、间隔 1 s）
  经第二条 SSH 连接在远程机器上拉取，回传本机内存解析（远端不落盘）。不同主机各自排队，互不堵塞；
  本机的超时从远端真正开始下载时算起；本机放弃的请求会通知远端取消。拒绝访问 arXiv（含跳转过去）。
"""
from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import heapq
import itertools
import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger(__name__)

from .locate import Doc
from .net import CACHE, UA

DOCS = CACHE.parent / "docs"
PARSER_V = "1"  # 解析器改动后加一，旧缓存自动失效
# PDF 解析单独计版本（2026-12-17 改为 2：旧版每个参考文献块只留前 600 字，列表后半段丢失）。
# 只让 PDF 缓存失效、重新下载解析；arXiv HTML 的解析没变，缓存照用（避免重新逐篇排队取 export HTML）。
PDF_PARSER_V = "2"


def _path(key: str) -> Path:
    v = PDF_PARSER_V if key.startswith(("gcs-arxiv:", "pdf:")) else PARSER_V
    h = hashlib.sha1(f"{v}|{key}".encode()).hexdigest()
    return DOCS / h[:2] / (h + ".json.gz")


def full_text_of(d: Doc) -> str:
    if d.kind == "arxiv_html":
        return "\n".join(p["text"] for p in d.paras) + "\n" + "\n".join(
            t["caption"] + " " + " | ".join(t["rows"]) for t in d.tables)
    return "\n".join(p["text"] for p in d.paras)


def load_doc(key: str) -> Doc | None:
    f = _path(key)
    if not f.exists():
        return None
    x = json.loads(gzip.decompress(f.read_bytes()))
    d = Doc(x["kind"], x["url"], x["version"])
    d.paras, d.refs, d.authors_block, d.tables = x["paras"], x["refs"], x["authors_block"], x["tables"]
    d.full_text = full_text_of(d)
    return d


def save_doc(key: str, d: Doc) -> None:
    f = _path(key)
    f.parent.mkdir(parents=True, exist_ok=True)
    x = {"kind": d.kind, "url": d.url, "version": d.version, "paras": d.paras, "refs": d.refs,
         "authors_block": d.authors_block, "tables": d.tables}
    payload = gzip.compress(
        json.dumps(x, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        compresslevel=1,
    )
    tmp = f.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_bytes(payload)
    os.replace(tmp, f)


# ---------------------------------------------------------------- 远程 arXiv 通道（单连接）

ARXIV_HELPER = r"""
import sys, json, time, base64, urllib.request, urllib.error, urllib.parse

import os as _os, threading as _th, time as _tm
def _orphan_guard():
    while True:
        if _os.getppid() == 1:
            _os._exit(0)
        _tm.sleep(3)
_th.Thread(target=_orphan_guard, daemon=True).start()
UA = sys.argv[1]
GAP = {"export.arxiv.org": 3.2, "arxiv.org": 15.5}
MIN_ANY = 3.2
last = {}
last_any = 0.0

class NoCrossHost(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if (urllib.parse.urlsplit(newurl).hostname or "").lower() != (urllib.parse.urlsplit(req.full_url).hostname or "").lower():
            raise urllib.error.URLError("cross_host_redirect:" + newurl[:120])
        return urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, newurl)

opener = urllib.request.build_opener(NoCrossHost)
for line in sys.stdin:
    try:
        req = json.loads(line)
    except Exception:
        continue
    host = (urllib.parse.urlsplit(req["url"]).hostname or "").lower()
    out = {"id": req["id"]}
    if not (host == "arxiv.org" or host.endswith(".arxiv.org")):
        out.update(status=None, error="not_arxiv")
    else:
        now = time.time()
        wait = max(GAP.get(host, 15.5) - (now - last.get(host, 0.0)), MIN_ANY - (now - last_any), 0.0)
        if wait > 0:
            time.sleep(wait)
        try:
            with opener.open(urllib.request.Request(req["url"], headers={"User-Agent": UA}), timeout=50) as r:
                chunks, got, t0 = [], 0, time.monotonic()
                err = None
                while True:
                    b = r.read(65536)
                    if not b:
                        break
                    chunks.append(b)
                    got += len(b)
                    if got > 50 * 1024 * 1024:
                        err = "max_bytes_exceeded"
                        break
                    if time.monotonic() - t0 > 65.0:
                        err = "wall_timeout"
                        break
                if err:
                    out.update(status=None, url=r.geturl(), error=err)
                else:
                    out.update(status=r.status, url=r.geturl(), data=base64.b64encode(b"".join(chunks)).decode())
        except urllib.error.HTTPError as e:
            out.update(status=e.code)
        except Exception as e:
            out.update(status=None, error=repr(e)[:200])
        last[host] = last_any = time.time()
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
"""


def _ssh_cmd(host: str, script: str, *args: str) -> list[str]:
    b64 = base64.b64encode(script.encode()).decode()
    tail = " ".join(f"'{a}'" for a in args)
    cmd = f"python3 -u -c \"exec(__import__('base64').b64decode('{b64}').decode())\" {tail}"
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=20",
            "-o", "ServerAliveCountMax=3", "-o", "LogLevel=ERROR", host, cmd]


class RemoteFetcher:
    """远程 arXiv 通道：全局单连接、按主机间隔，按优先级出队。连接断开或单次超时会重启（最多 3 次），之后所有请求返回 None。"""

    READ_TIMEOUT = 75.0
    MAX_RESTARTS = 3
    GAP = {"export.arxiv.org": 3.2, "arxiv.org": 15.5}  # 本机也按这个间隔放行（远端重启后不记得上一次的时间）
    MIN_ANY = 3.2

    def __init__(self, host: str, gap: float = 3.2, on_status=None):
        self.host, self.gap, self.on_status = host, gap, on_status or (lambda *a: None)
        self.proc = None
        self.starting = False  # 只启动一次出队任务（多个请求同时到达时不能各起一个）
        self.start_task = None
        self.dead = False
        self.error = ""
        self.restarts = 0
        self.heap: list = []
        self.items: dict[str, dict] = {}  # url -> {prio, fut, state: pending|sent|done|cancelled}
        self.seq = itertools.count()
        self.wake = asyncio.Event()
        self.pump_task = None
        self.stats = {"sent": 0, "ok": 0, "fail": 0, "cancelled": 0, "restarts": 0}
        self.last: dict[str, float] = {}
        self.last_any = 0.0

    async def _spawn(self) -> bool:
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *_ssh_cmd(self.host, ARXIV_HELPER, UA),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=64 * 1024 * 1024)
            return True
        except Exception as e:  # noqa
            self.error = repr(e)[:200]
            return False

    async def _kill(self):
        p, self.proc = self.proc, None
        if p and p.returncode is None:
            try:
                p.kill()
                await asyncio.wait_for(p.wait(), 5)
            except Exception as exc:  # noqa
                log.debug("remote fetcher kill cleanup error: %r", exc)

    async def _start(self):
        if self.dead:
            return
        if not await self._spawn():
            self._die()
            return
        if self.dead:
            await self._kill()
            return
        self.pump_task = asyncio.create_task(self._pump())

    def _die(self):
        self.dead = True
        for it in self.items.values():
            if not it["fut"].done():
                it["fut"].set_result(None)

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
        if not self.starting:
            self.starting = True
            self.start_task = asyncio.create_task(self._start())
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
                h = url.split("//", 1)[-1].split("/", 1)[0].lower()
                now = time.monotonic()
                wait = max(self.GAP.get(h, 15.5) - (now - self.last.get(h, 0.0)), self.MIN_ANY - (now - self.last_any), 0.0)
                if wait > 0:
                    await asyncio.sleep(wait)
                self.on_status("working", f"arXiv {url.split('//', 1)[-1][:60]}；排队 {self.pending()}")
                res = None
                try:
                    if not self.proc and not await self._spawn():
                        raise ConnectionError(self.error or "ssh 启动失败")
                    self.proc.stdin.write((json.dumps({"id": url, "url": url}) + "\n").encode())
                    await asyncio.wait_for(self.proc.stdin.drain(), timeout=15.0)
                    line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=self.READ_TIMEOUT)
                    if not line:
                        raise ConnectionError("ssh 通道已关闭")
                    r = json.loads(line)
                    data = base64.b64decode(r["data"]) if r.get("data") else None
                    res = {"status": r.get("status"), "url": r.get("url") or url, "data": data, "error": r.get("error")}
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa  这一篇失败；重启连接继续处理后面的
                    self.error = repr(e)[:200]
                    await self._kill()
                    self.restarts += 1
                    self.stats["restarts"] = self.restarts
                    if self.restarts > self.MAX_RESTARTS:
                        it["state"] = "done"
                        self.stats["fail"] += 1
                        if not it["fut"].done():
                            it["fut"].set_result(None)
                        self.on_status("error", f"arXiv 通道重启 {self.MAX_RESTARTS} 次仍失败，停用：{self.error}")
                        self._die()
                        return
                    self.on_status("waiting", f"arXiv 通道超时或断开，重启（第 {self.restarts} 次）")
                self.last[h] = self.last_any = time.monotonic()
                it["state"] = "done"
                self.stats["ok" if res and res["status"] == 200 and res["data"] else "fail"] += 1
                if not it["fut"].done():
                    it["fut"].set_result(res)
                if self.pending() == 0:
                    self.on_status("idle", "")
        except asyncio.CancelledError:
            raise
        finally:
            self._die()

    async def close(self):
        self._die()
        for t in (self.start_task, self.pump_task):
            if t and not t.done():
                t.cancel()
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.stdin.close()
                await asyncio.wait_for(self.proc.wait(), 5)
            except Exception:  # noqa
                await self._kill()


# ---------------------------------------------------------------- 远程批量通道（GCS + 开放 PDF）

BULK_HELPER = r"""
import sys, os, json, time, base64, threading, queue, urllib.request, urllib.error, urllib.parse

import os as _os, threading as _th, time as _tm
def _orphan_guard():
    while True:
        if _os.getppid() == 1:
            _os._exit(0)
        _tm.sleep(3)
_th.Thread(target=_orphan_guard, daemon=True).start()
UA = sys.argv[1]
GCS_CONC = int(sys.argv[2])
GAP = {"storage.googleapis.com": 0.0}
DEFAULT_GAP = 1.0
out_lock = threading.Lock()
st = threading.Lock()
queues = {}
last = {}
cancelled = set()

def forbid(h):
    return h == "arxiv.org" or h.endswith(".arxiv.org")

def send(o):
    line = json.dumps(o) + "\n"
    with out_lock:
        sys.stdout.write(line)
        sys.stdout.flush()

def wait_gap(h):
    g = GAP.get(h, DEFAULT_GAP)
    if g <= 0:
        return
    with st:
        now = time.monotonic()
        t = max(now, last.get(h, 0.0) + g)
        last[h] = t
    if t > now:
        time.sleep(t - now)

class Forbidden(Exception):
    pass

class Redir(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        nh = (urllib.parse.urlsplit(newurl).hostname or "").lower()
        oh = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
        if forbid(nh):
            raise Forbidden("redirect_to_arxiv:" + nh)
        if nh != oh:
            wait_gap(nh)
        return urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, newurl)

opener = urllib.request.build_opener(Redir)

def download(url, read_to, min_speed, max_bytes, max_wall, jid):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Connection": "close"})
    with opener.open(req, timeout=read_to) as r:
        if r.status != 200:
            return r.status, r.geturl(), None, ""
        chunks, got, t0 = [], 0, time.monotonic()
        while True:
            if jid in cancelled:
                return None, r.geturl(), None, "cancelled"
            b = r.read(65536)
            if not b:
                break
            chunks.append(b)
            got += len(b)
            if got > max_bytes:
                return None, r.geturl(), None, "max_bytes_exceeded"
            dt = time.monotonic() - t0
            if max_wall and dt > max_wall:
                return None, r.geturl(), None, "wall_timeout"
            if min_speed > 0 and dt >= 5.0 and got / dt < min_speed:
                return None, r.geturl(), None, "slow_stream:%.1fKB/s" % (got / dt / 1024)
        return 200, r.geturl(), b"".join(chunks), ""

def handle(job):
    jid, url = job["id"], job["url"]
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    send({"id": jid, "event": "start"})
    tries = int(job.get("tries", 2))
    read_to = float(job.get("read_timeout", 15.0))
    min_speed = float(job.get("min_speed", 40000.0))
    max_bytes = int(job.get("max_bytes", 50 * 1024 * 1024))
    max_wall = float(job.get("max_wall", 45.0))
    last_status, last_url, last_err = None, url, ""
    for att in range(max(1, tries)):
        if jid in cancelled:
            send({"id": jid, "status": None, "error": "cancelled"})
            return
        wait_gap(host)
        try:
            s, fu, data, err = download(url, read_to, min_speed, max_bytes, max_wall, jid)
            last_status, last_url, last_err = s, fu, err
            if s == 200 and data is not None:
                send({"id": jid, "status": 200, "url": fu, "data": base64.b64encode(data).decode()})
                return
            if s in (400, 401, 403, 404, 410):
                send({"id": jid, "status": s, "url": fu})
                return
        except Forbidden as e:
            send({"id": jid, "status": None, "error": str(e)})
            return
        except urllib.error.HTTPError as e:
            last_status, last_err = e.code, "http_%d" % e.code
            if e.code in (400, 401, 403, 404, 410):
                send({"id": jid, "status": e.code, "url": url})
                return
        except Exception as e:
            last_status, last_err = None, repr(e)[:180]
        if att + 1 < tries:
            time.sleep(1.2 * (att + 1))
    send({"id": jid, "status": last_status, "url": last_url, "error": last_err})

def worker(q):
    while True:
        job = q.get()
        if job["id"] in cancelled:
            send({"id": job["id"], "status": None, "error": "cancelled"})
            continue
        try:
            handle(job)
        except Exception as e:
            send({"id": job["id"], "status": None, "error": repr(e)[:180]})

def queue_for(host):
    key = "gcs" if host == "storage.googleapis.com" else host
    with st:
        q = queues.get(key)
        if q is None:
            q = queue.Queue()
            queues[key] = q
            for _ in range(GCS_CONC if key == "gcs" else 1):
                threading.Thread(target=worker, args=(q,), daemon=True).start()
    return q

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        job = json.loads(line)
    except Exception:
        continue
    if "cancel" in job:
        cancelled.add(job["cancel"])
        continue
    host = (urllib.parse.urlsplit(job.get("url", "")).hostname or "").lower()
    if forbid(host) or not host:
        send({"id": job["id"], "status": None, "error": "forbidden_host"})
        continue
    queue_for(host).put(job)
os._exit(0)
"""


class RemoteBulkFetcher:
    """远程批量下载：GCS 4 路并发，其他主机各自单连接排队。超时从远端开始下载算起，放弃时通知远端取消。"""

    def __init__(self, host: str, gcs_conc: int = 4, on_status=None):
        self.host = host
        self.gcs_conc = gcs_conc
        self.on_status = on_status or (lambda *a: None)
        self.proc = None
        self.dead = False
        self.error = ""
        self.start_lock = asyncio.Lock()
        self.write_lock = asyncio.Lock()
        self.seq = itertools.count(1)
        self.inflight: dict[int, dict] = {}
        self.reader_task = None
        self.stats = {"sent": 0, "ok": 0, "fail": 0, "queued_timeout": 0, "download_timeout": 0, "cancelled": 0}

    def _report(self, url: str = ""):
        active = sum(1 for x in self.inflight.values() if x["start"].done())
        queued = len(self.inflight) - active
        st = "working" if self.inflight else "idle"
        self.on_status(st, (f"下载中 {active}，排队 {queued}；完成 {self.stats['ok']}，失败 {self.stats['fail']}"
                            + (f"｜{url.split('//', 1)[-1][:48]}" if url else "")) if self.inflight else "")

    async def _ensure_started(self) -> bool:
        if self.dead:
            return False
        if self.proc and self.proc.returncode is None:
            return True
        async with self.start_lock:
            if self.dead:
                return False
            if self.proc and self.proc.returncode is None:
                return True
            try:
                self.proc = await asyncio.create_subprocess_exec(
                    *_ssh_cmd(self.host, BULK_HELPER, UA, str(self.gcs_conc)),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    limit=96 * 1024 * 1024)
            except Exception as e:  # noqa
                self._die(repr(e)[:180])
                return False
            self.reader_task = asyncio.create_task(self._reader())
            return True

    def _die(self, err: str = "", notify: bool = True):
        self.dead = True
        if err:
            self.error = err
        for x in list(self.inflight.values()):
            for f in (x["start"], x["done"]):
                if not f.done():
                    f.set_result(None)
        self.inflight.clear()
        if notify:
            self.on_status("error", f"远程批量通道不可用：{self.error}"[:120])

    async def _reader(self):
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    raise ConnectionError("远程批量通道已关闭")
                r = json.loads(line)
                x = self.inflight.get(r.get("id"))
                if not x:
                    continue
                if r.get("event") == "start":
                    if not x["start"].done():
                        x["start"].set_result(True)
                    self._report(x["url"])
                    continue
                self.inflight.pop(r["id"], None)
                data = base64.b64decode(r["data"]) if r.get("data") else None
                self.stats["ok" if r.get("status") == 200 and data is not None else "fail"] += 1
                for f in (x["start"], x["done"]):
                    if not f.done():
                        f.set_result({"status": r.get("status"), "url": r.get("url"), "data": data, "error": r.get("error")}
                                     if f is x["done"] else True)
                self._report()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa
            self._die(repr(e)[:180])

    async def _send(self, obj: dict) -> bool:
        async with self.write_lock:
            if self.dead or not self.proc or self.proc.returncode is not None:
                return False
            self.proc.stdin.write((json.dumps(obj) + "\n").encode())
            await asyncio.wait_for(self.proc.stdin.drain(), timeout=15.0)
            return True

    async def fetch(self, url: str, *, tries: int = 2, queue_timeout: float = 600.0, total_timeout: float = 30.0,
                    read_timeout: float = 15.0, min_speed: float = 40_000.0) -> dict | None:
        """queue_timeout：在远端排队最多等多久；total_timeout：远端开始下载后最多等多久。"""
        if not await self._ensure_started():
            return None
        jid = next(self.seq)
        loop = asyncio.get_event_loop()
        x = {"url": url, "start": loop.create_future(), "done": loop.create_future()}
        self.inflight[jid] = x
        self.stats["sent"] += 1
        try:
            if not await self._send({"id": jid, "url": url, "tries": tries, "read_timeout": read_timeout,
                                     "min_speed": min_speed, "max_wall": total_timeout + 5.0}):
                self.inflight.pop(jid, None)
                return None
            self._report()
            try:
                await asyncio.wait_for(asyncio.shield(x["start"]), timeout=queue_timeout)
            except asyncio.TimeoutError:
                self.stats["queued_timeout"] += 1
                raise
            return await asyncio.wait_for(asyncio.shield(x["done"]), timeout=total_timeout)
        except asyncio.CancelledError:
            self.inflight.pop(jid, None)
            self.stats["cancelled"] += 1
            raise
        except asyncio.TimeoutError:
            if jid in self.inflight:
                self.inflight.pop(jid, None)
                if x["start"].done():
                    self.stats["download_timeout"] += 1
                self.stats["cancelled"] += 1
                self.stats["fail"] += 1
                try:
                    await self._send({"cancel": jid})
                except Exception as exc:  # noqa
                    log.debug("remote bulk cancel send error (jid=%s): %r", jid, exc)
                self._report()
            return x["done"].result() if x["done"].done() else None
        except Exception as e:  # noqa
            self.inflight.pop(jid, None)
            self._die(repr(e)[:180])
            return None

    async def close(self):
        self._die(notify=False)
        if self.reader_task and not self.reader_task.done():
            self.reader_task.cancel()
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.stdin.close()
                await asyncio.wait_for(self.proc.wait(), 5)
            except Exception:  # noqa
                try:
                    self.proc.kill()
                    await asyncio.wait_for(self.proc.wait(), 3)
                except Exception as exc:  # noqa
                    log.debug("remote bulk kill cleanup error: %r", exc)
