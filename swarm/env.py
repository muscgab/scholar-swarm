"""本地配置与密钥读取：优先系统环境变量，其次项目根目录 .env 文件。

- 不依赖 macOS 钥匙串，跨平台（macOS / Linux / Windows）开箱即用。
- 密钥只在运行时读入内存，绝不打印、绝不写入日志或缓存键。
- 按文件修改时间自动热加载 .env，修改密钥后无需重启即可用于新请求。
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"

_cache_sig: tuple[bool, int, int] | None = None
_cache_vals: dict[str, str] = {}


def _strip_quotes(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1].strip()
    # 未加引号的值支持行尾 " # 注释"
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    return val


def _load_dotenv(path: Path | None = None) -> dict[str, str]:
    global _cache_sig, _cache_vals
    target = ENV_FILE if path is None else path
    try:
        st = target.stat()
        sig = (True, st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (False, 0, 0)
    if target == ENV_FILE and sig == _cache_sig:
        return _cache_vals
    parsed: dict[str, str] = {}
    if sig[0]:
        try:
            for raw in target.read_text(encoding="utf-8-sig").splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if not k:
                    continue
                val = _strip_quotes(v)
                if val:
                    parsed[k] = val
        except OSError:
            pass
    if target == ENV_FILE:
        _cache_sig = sig
        _cache_vals = parsed
    return parsed


def get_env(name: str, *aliases: str, default: str | None = None) -> str | None:
    """按 环境变量 > .env 的顺序读取配置；按主名与兼容别名依次查找。"""
    dotenv = _load_dotenv()
    for key in (name, *aliases):
        v = os.environ.get(key)
        if v is not None and v.strip():
            return v.strip()
    for key in (name, *aliases):
        v = dotenv.get(key)
        if v is not None and v.strip():
            return v.strip()
    return default


def require_env(name: str, *aliases: str, purpose: str = "") -> str:
    v = get_env(name, *aliases)
    if v:
        return v
    extra = f"（用于{purpose}）" if purpose else ""
    raise RuntimeError(
        f"未配置 {name}{extra}：请复制 .env.example 为项目根目录下的 .env 并填写对应 API Key，或在环境变量中设置 {name}。"
    )


def normalize_chat_url(url: str) -> str:
    """兼容完整 /chat/completions 地址与 OpenAI 风格 Base URL（如 .../v1）。"""
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/chat/completions"):
        return u
    if u.endswith("/v1") or "/v1/" in u:
        return f"{u}/chat/completions"
    # 纯域名或未带版本段的根地址（例如 https://api.deepseek.com）
    if u.count("/") == 2:
        return f"{u}/v1/chat/completions"
    return f"{u}/chat/completions"
