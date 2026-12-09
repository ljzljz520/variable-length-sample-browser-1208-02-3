"""确定性试带生成器。

* ``demo_segments.tape``：题目指定的四种长度段 0 / 127 / 128 / 16384 点。
* ``bench_64m.tape``：精确 64 MiB（2^26 字节），开头同样是四种长度段，
  其后是约两千个 16384 点大段与一个变长度收尾段，用于单核吞吐/内存计量。

每盘带同时写出 ``*.manifest.json`` 整带清单 sidecar。
"""

from __future__ import annotations

import array
import math
import sys
from pathlib import Path
from typing import Callable

from .format import (
    CANONICAL_LENGTHS,
    FRAME_HEADER_SIZE,
    FRAME_HEADER_STRUCT,
    FRAME_TRAILER_SIZE,
    FRAME_TRAILER_STRUCT,
    HEADER_SIZE,
    MANIFEST_ENTRY_SIZE,
    FMT_INT16,
    SAMPLE_ITEMSIZE,
    SegmentSpec,
    crc32,
    pack_header,
    pack_manifest_entry,
    unpack_header,
    write_sidecar,
)

PayloadFn = Callable[[int, int], bytes]


def _clamp_i16(value: float) -> int:
    if value > 32767:
        return 32767
    if value < -32768:
        return -32768
    return int(value)


def _i16_to_bytes(values: array.array) -> bytes:
    if sys.byteorder != "little":
        values.byteswap()
    return values.tobytes()


def demo_payload(seg_id: int, points: int) -> bytes:
    """四种示范段各自的确定性波形；0 点返回空载荷。"""
    if points == 0:
        return b""

    values = array.array("h")
    if points == 127:
        for k in range(points):
            v = (
                8200.0 * math.sin(2.0 * math.pi * k / 31.0 + 0.4)
                + 1500.0 * math.sin(2.0 * math.pi * k / 7.0)
            )
            values.append(_clamp_i16(v))
    elif points == 128:
        for k in range(points):
            v = (
                9000.0 * math.sin(2.0 * math.pi * k / 16.0)
                + 1200.0 * math.cos(2.0 * math.pi * k / 64.0)
            )
            values.append(_clamp_i16(v))
    elif points == 16384:
        for k in range(points):
            envelope = 0.55 + 0.45 * math.sin(2.0 * math.pi * k / points + 1.0)
            v = envelope * (
                9000.0 * math.sin(2.0 * math.pi * k / 256.0)
                + 2600.0 * math.sin(2.0 * math.pi * k / 37.0 + 0.7)
            )
            values.append(_clamp_i16(v))
    else:
        return pattern_payload(seg_id, points)
    return _i16_to_bytes(values)


def _kernel(seg_index: int, length: int = 256) -> array.array:
    phase = (seg_index % 17) * 0.37
    kernel = array.array("h")
    for k in range(length):
        v = (
            7000.0 * math.sin(2.0 * math.pi * 4 * k / length + phase)
            + 2000.0 * math.sin(2.0 * math.pi * k / 31.0 + phase)
        )
        kernel.append(_clamp_i16(v))
    return kernel


def pattern_payload(seg_index: int, points: int,
                    sample_format: int = FMT_INT16) -> bytes:
    """用 256 点核按 C 层数组重复/旋转生成任意长度 int16 载荷（快）。"""
    if points == 0:
        return b""
    if sample_format != FMT_INT16:
        raise ValueError("pattern_payload 仅生成 int16")
    kernel = _kernel(seg_index)
    repeats = (points + len(kernel) - 1) // len(kernel)
    values = kernel * repeats
    if len(values) > points:
        del values[points:]
    shift = seg_index % len(kernel)
    if shift:
        values = values[shift:] + values[:shift]
    return _i16_to_bytes(values)


def plan_size(plan: list[tuple]) -> int:
    return (
        HEADER_SIZE
        + MANIFEST_ENTRY_SIZE * len(plan)
        + sum(
            FRAME_HEADER_SIZE
            + item[0] * SAMPLE_ITEMSIZE[item[1]]
            + FRAME_TRAILER_SIZE
            for item in plan
        )
    )


def write_tape(
    path: str | Path,
    plan: list[tuple],
    *,
    sidecar: bool = True,
    sidecar_extra: dict | None = None,
) -> tuple[Path, int, list[SegmentSpec]]:
    """按计划写带。计划项为 ``(点数, 采样格式, 载荷生成函数[, 标志位])``。

    两次调用载荷函数：第一遍算 CRC 与布局，第二遍落盘（生成是确定性的）。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    specs: list[SegmentSpec] = []
    offset = HEADER_SIZE + MANIFEST_ENTRY_SIZE * len(plan)
    for i, item in enumerate(plan):
        points, fmt, _fn = item[0], item[1], item[2]
        flags = int(item[3]) if len(item) > 3 else 0
        seg_id = i + 1
        payload = _fn(seg_id, points)
        payload_len = len(payload)
        expected_len = points * SAMPLE_ITEMSIZE[fmt]
        if payload_len != expected_len:
            raise ValueError(
                f"段 #{seg_id}: 载荷 {payload_len}B 与 {points} 点 "
                f"× {SAMPLE_ITEMSIZE[fmt]}B 不符"
            )
        specs.append(SegmentSpec(
            seg_id=seg_id,
            points=points,
            sample_format=fmt,
            flags=flags,
            payload_len=payload_len,
            crc32=crc32(payload),
            frame_offset=offset,
        ))
        offset += FRAME_HEADER_SIZE + payload_len + FRAME_TRAILER_SIZE

    tape_len = offset
    manifest_blob = b"".join(pack_manifest_entry(spec) for spec in specs)
    header = pack_header(
        manifest_count=len(plan),
        manifest_len=len(manifest_blob),
        tape_len=tape_len,
    )

    with path.open("wb") as fh:
        fh.write(header)
        fh.write(manifest_blob)
        for i, item in enumerate(plan):
            points, fmt, fn = item[0], item[1], item[2]
            spec = specs[i]
            payload = fn(spec.seg_id, points)
            frame_header = FRAME_HEADER_STRUCT.pack(
                spec.seg_id, spec.points, spec.sample_format, spec.flags,
                spec.payload_len, spec.crc32,
            )
            fh.write(frame_header)
            fh.write(payload)
            frame_crc = crc32(payload, crc32(frame_header))
            fh.write(FRAME_TRAILER_STRUCT.pack(frame_crc))

    if sidecar:
        header_obj = unpack_header(header)
        write_sidecar(path, header_obj, specs, extra=sidecar_extra)

    return path, tape_len, specs


def build_demo_tape(directory: str | Path) -> Path:
    directory = Path(directory)
    plan = [(n, FMT_INT16, demo_payload) for n in CANONICAL_LENGTHS]
    path, _size, _specs = write_tape(directory / "demo_segments.tape", plan)
    return path


def build_bench_tape(
    directory: str | Path,
    target_size: int = 64 * 1024 * 1024,
    bulk_points: int = 16384,
) -> tuple[Path, int, int]:
    """构造精确 ``target_size`` 字节的性能带，返回 (路径, 大小, 段数)。"""
    directory = Path(directory)
    plan: list[tuple[int, int, PayloadFn]] = [
        (n, FMT_INT16, demo_payload) for n in CANONICAL_LENGTHS
    ]

    canonical_size = plan_size(plan)
    bulk_add = (
        MANIFEST_ENTRY_SIZE
        + FRAME_HEADER_SIZE
        + bulk_points * SAMPLE_ITEMSIZE[FMT_INT16]
        + FRAME_TRAILER_SIZE
    )
    tail_fixed = MANIFEST_ENTRY_SIZE + FRAME_HEADER_SIZE + FRAME_TRAILER_SIZE
    sample_bytes = SAMPLE_ITEMSIZE[FMT_INT16]

    # 新增段预算 = 若干整大段 + 一个变长度收尾段；收尾段代价为
    # tail_fixed + tail_points * sample_bytes。
    room = target_size - canonical_size
    if room < tail_fixed:
        raise ValueError("目标尺寸过小，放不下四种示范段与收尾段")
    bulk_count = room // bulk_add
    tail_room = room - bulk_count * bulk_add
    while tail_room < tail_fixed:
        bulk_count -= 1
        tail_room += bulk_add
    tail_points = (tail_room - tail_fixed) // sample_bytes
    if (tail_room - tail_fixed) % sample_bytes != 0:
        raise RuntimeError("收尾段无法按整采样点配平到目标尺寸")

    for _ in range(bulk_count):
        plan.append((bulk_points, FMT_INT16, pattern_payload))
    plan.append((tail_points, FMT_INT16, pattern_payload))

    actual = plan_size(plan)
    if actual != target_size:
        raise RuntimeError(f"性能带尺寸 {actual} != 目标 {target_size}")

    path, size, specs = write_tape(directory / "bench_64m.tape", plan)
    return path, size, len(specs)
