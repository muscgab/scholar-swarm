"""缓存与历史运行清理工具（默认仅预览 dry-run，传入 --apply 才真正删除）。

用法：
  python3 scripts/cleanup.py                        # 预览可清理的旧缓存与旧运行
  python3 scripts/cleanup.py --cache-days 14        # 预览 14 天前的 http/docs 缓存
  python3 scripts/cleanup.py --keep-runs 10 --apply # 真正清理，仅保留最近 10 次运行与受保护基准运行
"""
from __future__ import annotations

import argparse
import shutil
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROTECTED_RUNS = frozenset({"chenlu3-1216-115102"})


def _dir_size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def _fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} GB"


def plan_cleanup(
    root: Path = ROOT,
    cache_days: int = 30,
    keep_runs: int = 10,
    protected_runs: set[str] | frozenset[str] = DEFAULT_PROTECTED_RUNS,
    now: float | None = None,
) -> dict:
    """计算待清理的缓存文件与旧运行目录（纯只读，不删除任何文件）。"""
    now = time.time() if now is None else now
    cutoff = now - max(0, cache_days) * 86400

    stale_cache_files: list[tuple[Path, int]] = []
    for sub in ("http", "docs"):
        base = root / "cache" / sub
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff:
                stale_cache_files.append((p, st.st_size))

    stale_runs: list[tuple[Path, int]] = []
    runs_dir = root / "runs"
    if runs_dir.is_dir():
        run_entries: list[tuple[float, Path]] = []
        for rd in runs_dir.iterdir():
            if not rd.is_dir() or rd.name in protected_runs:
                continue
            try:
                mtime = rd.stat().st_mtime
            except OSError:
                continue
            run_entries.append((mtime, rd))
        run_entries.sort(key=lambda x: x[0], reverse=True)
        for _, rd in run_entries[max(0, keep_runs):]:
            stale_runs.append((rd, _dir_size(rd)))

    return {
        "cache_files": stale_cache_files,
        "cache_bytes": sum(sz for _, sz in stale_cache_files),
        "runs": stale_runs,
        "runs_bytes": sum(sz for _, sz in stale_runs),
    }


def apply_cleanup(plan: dict) -> dict:
    removed_files = 0
    removed_runs = 0
    for p, _ in plan["cache_files"]:
        try:
            p.unlink(missing_ok=True)
            removed_files += 1
        except OSError:
            pass
    for rd, _ in plan["runs"]:
        try:
            shutil.rmtree(rd)
            removed_runs += 1
        except OSError:
            pass
    return {"removed_files": removed_files, "removed_runs": removed_runs}


def main():
    ap = argparse.ArgumentParser(description="清理过期缓存与历史运行（默认 dry-run）")
    ap.add_argument("--cache-days", type=int, default=30, help="清理多少天前的 cache/http 与 cache/docs 文件（默认 30）")
    ap.add_argument("--keep-runs", type=int, default=10, help="保留最近多少个非受保护的 runs/* 目录（默认 10）")
    ap.add_argument("--protect", action="append", default=[], help="额外保护的 run_id（可重复传入）")
    ap.add_argument("--apply", action="store_true", help="真正执行删除（不传则仅预览）")
    args = ap.parse_args()

    protected = set(DEFAULT_PROTECTED_RUNS) | set(args.protect)
    plan = plan_cleanup(ROOT, cache_days=args.cache_days, keep_runs=args.keep_runs, protected_runs=protected)
    total = plan["cache_bytes"] + plan["runs_bytes"]
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] cache (> {args.cache_days}d): {len(plan['cache_files'])} files, {_fmt_bytes(plan['cache_bytes'])}")
    print(f"[{mode}] runs (keep {args.keep_runs}, protected={sorted(protected)}): {len(plan['runs'])} dirs, {_fmt_bytes(plan['runs_bytes'])}")
    for rd, sz in plan["runs"]:
        print(f"  - {rd.name} ({_fmt_bytes(sz)})")
    print(f"[{mode}] total reclaimable: {_fmt_bytes(total)}")
    if args.apply:
        res = apply_cleanup(plan)
        print(f"Done: removed {res['removed_files']} cache files, {res['removed_runs']} run dirs.")


if __name__ == "__main__":
    main()
