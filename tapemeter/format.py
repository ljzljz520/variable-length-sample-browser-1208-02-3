"""STAPETP1 试带二进制格式与整带清单定义。

布局（小端、紧凑、无对齐填充）::

    全局头 32B
    整带清单 manifest_count * 28B   （每段一条：段号/点数/格式/载荷长度/CRC/帧偏移）
    段帧序列，每帧 = 帧头 20B + 采样载荷 + 帧尾 CRC32 4B

清单是整带的权威目录：接收端逐帧核对段号（即“下一段编号”）、点数、
载荷长度、载荷 CRC 以及帧在带内的绝对偏移。
"""

from __future__ import annotations

import json
import struct
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

MAGIC = b"STAPETP1"
FORMAT_VERSION = 1

HEADER_STRUCT = struct.Struct("<8sHHIIQI")
HEADER_SIZE = HEADER_STRUCT.size  # 32

MANIFEST_ENTRY_STRUCT = struct.Struct("<IIHHIIQ")
MANIFEST_ENTRY_SIZE = MANIFEST_ENTRY_STRUCT.size  # 28

FRAME_HEADER_STRUCT = struct.Struct("<IIHHII")
FRAME_HEADER_SIZE = FRAME_HEADER_STRUCT.size  # 20

FRAME_TRAILER_STRUCT = struct.Struct("<I")
FRAME_TRAILER_SIZE = FRAME_TRAILER_STRUCT.size  # 4

FMT_INT16 = 0
FMT_FLOAT32 = 1
SAMPLE_ITEMSIZE = {FMT_INT16: 2, FMT_FLOAT32: 4}
FMT_NAMES = {FMT_INT16: "int16", FMT_FLOAT32: "float32"}

# 题目要求随附的四种长度试段（点数）。
CANONICAL_LENGTHS = (0, 127, 128, 16384)

TAPE_SUFFIXES = (".tape", ".stape")


class TapeError(Exception):
    """试带格式或接收状态错误。"""


class ManifestMismatch(TapeError):
    """内嵌清单与外部整带清单（sidecar）不一致。"""


def crc32(data: bytes | bytearray | memoryview, value: int = 0) -> int:
    return zlib.crc32(data, value) & 0xFFFFFFFF


@dataclass(frozen=True)
class SegmentSpec:
    """整带清单中的一条段记录。"""

    seg_id: int
    points: int
    sample_format: int
    flags: int
    payload_len: int
    crc32: int
    frame_offset: int

    @property
    def format_name(self) -> str:
        return FMT_NAMES.get(self.sample_format, f"fmt{self.sample_format}")

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["format_name"] = self.format_name
        return d


@dataclass(frozen=True)
class TapeHeader:
    version: int
    header_len: int
    manifest_count: int
    manifest_len: int
    tape_len: int
    flags: int


def pack_header(*, manifest_count: int, manifest_len: int, tape_len: int,
                flags: int = 0) -> bytes:
    return HEADER_STRUCT.pack(
        MAGIC, FORMAT_VERSION, HEADER_SIZE,
        manifest_count, manifest_len, tape_len, flags,
    )


def unpack_header(buf: bytes | bytearray | memoryview, offset: int = 0) -> TapeHeader:
    magic, version, header_len, count, manifest_len, tape_len, flags = (
        HEADER_STRUCT.unpack_from(buf, offset)
    )
    if magic != MAGIC:
        raise TapeError(f"魔数错误: 期望 {MAGIC!r}, 实际 {magic!r}")
    if version != FORMAT_VERSION:
        raise TapeError(f"不支持的格式版本: {version}")
    if header_len < HEADER_SIZE:
        raise TapeError(f"全局头长度非法: {header_len}")
    return TapeHeader(version, header_len, count, manifest_len, tape_len, flags)


def pack_manifest_entry(spec: SegmentSpec) -> bytes:
    return MANIFEST_ENTRY_STRUCT.pack(
        spec.seg_id, spec.points, spec.sample_format, spec.flags,
        spec.payload_len, spec.crc32, spec.frame_offset,
    )


def unpack_manifest_entry(buf: bytes | bytearray | memoryview,
                           offset: int = 0) -> SegmentSpec:
    seg_id, points, fmt, flags, payload_len, expected_crc, frame_offset = (
        MANIFEST_ENTRY_STRUCT.unpack_from(buf, offset)
    )
    return SegmentSpec(
        seg_id=seg_id, points=points, sample_format=fmt, flags=flags,
        payload_len=payload_len, crc32=expected_crc, frame_offset=frame_offset,
    )


def parse_manifest_bytes(blob: bytes) -> list[SegmentSpec]:
    if len(blob) % MANIFEST_ENTRY_SIZE != 0:
        raise TapeError(
            f"清单长度 {len(blob)} 不是条目大小 {MANIFEST_ENTRY_SIZE} 的整数倍"
        )
    return [
        unpack_manifest_entry(blob, i * MANIFEST_ENTRY_SIZE)
        for i in range(len(blob) // MANIFEST_ENTRY_SIZE)
    ]


def read_manifest(path: str | Path) -> tuple[TapeHeader, list[SegmentSpec]]:
    """只读试带头部与清单块（不读段载荷），用于列表展示。"""
    with open(path, "rb") as fh:
        head = fh.read(HEADER_SIZE)
        if len(head) < HEADER_SIZE:
            raise TapeError("试带短于全局头")
        header = unpack_header(head)
        blob = fh.read(header.manifest_len)
        if len(blob) < header.manifest_len:
            raise TapeError("清单块被截断")
    return header, parse_manifest_bytes(blob)


def sidecar_path(tape_path: str | Path) -> Path:
    p = Path(tape_path)
    return p.with_name(p.name + ".manifest.json")


def load_sidecar(tape_path: str | Path) -> dict[str, Any] | None:
    side = sidecar_path(tape_path)
    if side.is_file():
        return json.loads(side.read_text(encoding="utf-8"))
    return None


def manifest_from_sidecar(doc: dict[str, Any]) -> list[SegmentSpec]:
    specs: list[SegmentSpec] = []
    for entry in doc.get("segments", []):
        fmt = int(entry.get(
            "sample_format",
            entry.get("sample_format_index", FMT_INT16),
        ))
        specs.append(SegmentSpec(
            seg_id=int(entry["seg_id"]),
            points=int(entry["points"]),
            sample_format=fmt,
            flags=int(entry.get("flags", 0)),
            payload_len=int(entry["payload_len"]),
            crc32=int(entry["crc32"]),
            frame_offset=int(entry["frame_offset"]),
        ))
    return specs


def write_sidecar(tape_path: str | Path, header: TapeHeader,
                  specs: list[SegmentSpec], *,
                  extra: dict[str, Any] | None = None) -> Path:
    path = Path(tape_path)
    doc = {
        "format": "stape-manifest",
        "version": FORMAT_VERSION,
        "tape": path.name,
        "tape_len": header.tape_len,
        "manifest_count": len(specs),
        "segments": [spec.to_dict() for spec in specs],
    }
    if extra:
        doc.update(extra)
    out = sidecar_path(path)
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return out
