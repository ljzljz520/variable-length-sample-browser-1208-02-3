"""64MiB 试带单核读取的计时与工作集计量。

读取与解析全部在当前线程完成（不使用线程/进程并行），分块喂给
``StreamingReceiver``，逐帧做清单核对与 CRC 校验，但不保留曲线载荷。
"""

from __future__ import annotations

import resource
import time
from pathlib import Path

from .reader import StreamingReceiver


def parse_size(text: str | int) -> int:
    if isinstance(text, int):
        return text
    s = str(text).strip().lower()
    multipliers = {"": 1, "b": 1, "k": 1 << 10, "kb": 1 << 10,
                   "m": 1 << 20, "mb": 1 << 20, "g": 1 << 30, "gb": 1 << 30}
    for suffix in ("mb", "gb", "kb", "b", "m", "g", "k"):
        if s.endswith(suffix):
            return int(float(s[: -len(suffix)] or "1") * multipliers[suffix])
    return int(s)


def rss_mib() -> float:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024.0  # kB -> MiB
    except OSError:
        pass
    return 0.0


def verify_file(path: str | Path, chunk_size: int = 1 << 20) -> dict:
    """完整读一遍并校验，返回结果字典（不做阈值判定）。"""
    return run_bench(path, chunk_size=chunk_size, verbose=False)


def run_bench(
    path: str | Path,
    chunk_size: int = 1 << 20,
    *,
    max_seconds: float | None = None,
    max_rss_mib: float | None = None,
    verbose: bool = True,
) -> dict:
    path = Path(path)
    size = path.stat().st_size
    chunk_size = parse_size(chunk_size)

    baseline_rss = rss_mib()
    receiver = StreamingReceiver()

    started = time.perf_counter()
    total_points = 0
    event_counts: dict[str, int] = {}
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            for event in receiver.feed(chunk):
                event_counts[event["type"]] = event_counts.get(event["type"], 0) + 1
                if event["type"] == "segment_complete":
                    total_points += int(event["points"])
    elapsed = time.perf_counter() - started

    peak_rss_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    after_rss_mib = rss_mib()
    rss_delta_peak = max(0.0, peak_rss_mib - baseline_rss)
    rss_delta_current = max(0.0, after_rss_mib - baseline_rss)

    time_ok = max_seconds is None or elapsed < max_seconds
    mem_ok = max_rss_mib is None or rss_delta_peak <= max_rss_mib
    ok = receiver.status == "complete" and time_ok and mem_ok

    result = {
        "path": str(path),
        "size_bytes": size,
        "size_mib": size / (1024 * 1024),
        "chunk_size": chunk_size,
        "elapsed_seconds": elapsed,
        "throughput_mib_s": (size / (1024 * 1024)) / elapsed if elapsed > 0 else float("inf"),
        "status": receiver.status,
        "error": receiver.error,
        "segments": len(receiver.completed),
        "manifest_segments": len(receiver.manifest),
        "total_points": total_points,
        "baseline_rss_mib": round(baseline_rss, 2),
        "peak_rss_mib": round(peak_rss_mib, 2),
        "after_rss_mib": round(after_rss_mib, 2),
        "rss_delta_peak_mib": round(rss_delta_peak, 2),
        "rss_delta_current_mib": round(rss_delta_current, 2),
        "time_limit_seconds": max_seconds,
        "rss_limit_mib": max_rss_mib,
        "time_ok": time_ok,
        "mem_ok": mem_ok,
        "ok": ok,
    }

    if verbose:
        print(f"试带: {path}")
        print(f"大小: {result['size_mib']:.2f} MiB ({size} B), 分块 {chunk_size} B")
        print(f"段数: {result['segments']} (清单 {result['manifest_segments']}), "
              f"采样点合计 {total_points}")
        print(f"单核读取+校验耗时: {elapsed:.3f} s "
              f"(吞吐 {result['throughput_mib_s']:.1f} MiB/s)")
        print(f"RSS 基线 {result['baseline_rss_mib']:.1f} MiB, "
              f"峰值 {result['peak_rss_mib']:.1f} MiB, "
              f"工作集增量(峰) {result['rss_delta_peak_mib']:.1f} MiB, "
              f"读完后增量 {result['rss_delta_current_mib']:.1f} MiB")
        if max_seconds is not None:
            print(f"时限 {max_seconds} s: {'通过' if time_ok else '未通过'}")
        if max_rss_mib is not None:
            print(f"工作集上限 {max_rss_mib} MiB: {'通过' if mem_ok else '未通过'}")
        print(f"结果: {'PASS' if ok else 'FAIL'} ({receiver.status})")
        if receiver.error:
            print(f"错误: {receiver.error}")

    return result
