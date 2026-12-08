"""变长采样段的分块流式接收器。

核心保证：

* ``feed(bytes)`` 接受任意分块，块边界可以落在头部、清单、帧头、载荷、
  CRC 或帧尾的任意字节位置；状态机只在凑齐所需字节后推进。
* 内嵌整带清单解析后成为权威目录；每帧的段号必须等于清单中“下一段”的
  ``seg_id``，点数 / 格式 / 载荷长度 / 载荷 CRC / 帧偏移逐一核对。
* 一个段只有在 帧头 + 全部采样载荷 + 帧尾 CRC 都收齐且两处 CRC 校验
  通过后才进入 ``completed``；大段收不全时快照始终是 ``receiving``。
* 内存有界：未消费字节留在一个 ``bytearray`` 中并按游标压缩；完成段的
  载荷默认直接丢弃（只做校验），也可交给 ``SpoolStore`` 落盘或保留内存。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .format import (
    FRAME_HEADER_SIZE,
    FRAME_HEADER_STRUCT,
    FRAME_TRAILER_SIZE,
    FRAME_TRAILER_STRUCT,
    HEADER_SIZE,
    SAMPLE_ITEMSIZE,
    FMT_NAMES,
    SegmentSpec,
    TapeError,
    TapeHeader,
    crc32,
    parse_manifest_bytes,
    unpack_header,
)

COMPACT_THRESHOLD = 1 << 18  # 256 KiB：单块超大时也周期性压缩缓冲


@dataclass
class CompletedSegment:
    index: int
    spec: SegmentSpec
    payload: bytes | None = None
    ref: Any = None


class StreamingReceiver:
    def __init__(
        self,
        *,
        spool: Any | None = None,
        keep_payload: bool = False,
        expected_manifest: list[SegmentSpec] | None = None,
    ) -> None:
        self._buf = bytearray()
        self._pos = 0          # 解析游标（相对 _buf）
        self._base = 0         # _buf[0] 在整带中的绝对字节偏移
        self._phase = "header"  # header | manifest | frame | payload | done

        self.header: TapeHeader | None = None
        self.manifest: list[SegmentSpec] = []
        self.completed: list[CompletedSegment] = []
        self._frame: dict[str, Any] | None = None

        self.spool = spool
        self.keep_payload = keep_payload
        self.expected_manifest = expected_manifest

        self.status = "running"  # running | complete | error
        self.error: str | None = None
        self.bytes_fed = 0
        self.event_log: list[dict[str, Any]] = []

    # ---------------------------------------------------------------- feeding

    def feed(self, data: bytes | bytearray | memoryview) -> list[dict[str, Any]]:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("feed() 只接受 bytes-like 数据")
        if len(data) == 0:
            return []  # 空块（如 EOF 后的读）是无害 no-op

        if self.status == "complete":
            raise TapeError("接收已完成；请复位后再送入")
        if self.status == "error":
            raise TapeError(f"接收器处于错误状态: {self.error}")

        self.bytes_fed += len(data)
        self._buf.extend(data)

        events: list[dict[str, Any]] = []
        try:
            while self._pump(events):
                pass
        except TapeError as exc:
            self.status = "error"
            self.error = str(exc)
            event = {"type": "error", "message": str(exc), "bytes_fed": self.bytes_fed}
            events.append(event)
            self._append_log(event)
        self._compact(after_feed=True)
        return events

    def _append_log(self, event: dict[str, Any]) -> None:
        self.event_log.append(event)
        if len(self.event_log) > 1000:
            del self.event_log[: len(self.event_log) - 1000]

    def _emit(self, events: list[dict[str, Any]], event: dict[str, Any]) -> None:
        events.append(event)
        self._append_log(event)

    def _compact(self, *, after_feed: bool = False) -> None:
        """丢弃已消费前缀，把未消费尾部移到缓冲开头。"""
        if self._pos == 0:
            return
        if after_feed or self._pos >= COMPACT_THRESHOLD:
            del self._buf[: self._pos]
            self._base += self._pos
            self._pos = 0

    # ---------------------------------------------------------------- state machine

    def _pump(self, events: list[dict[str, Any]]) -> bool:
        available = len(self._buf) - self._pos

        if self._phase == "header":
            if available < HEADER_SIZE:
                return False
            self.header = unpack_header(self._buf, self._pos)
            self._pos += HEADER_SIZE
            self._phase = "manifest"
            self._emit(events, {
                "type": "tape_header",
                "manifest_count": self.header.manifest_count,
                "manifest_len": self.header.manifest_len,
                "tape_len": self.header.tape_len,
            })
            return True

        if self._phase == "manifest":
            assert self.header is not None
            need = self.header.manifest_len
            if available < need:
                return False
            blob = bytes(self._buf[self._pos:self._pos + need])
            specs = parse_manifest_bytes(blob)
            self._validate_manifest(specs)
            if self.expected_manifest is not None:
                self._compare_expected(specs, self.expected_manifest)
            self.manifest = specs
            self._pos += need
            self._phase = "frame"
            self._emit(events, {
                "type": "manifest",
                "count": len(specs),
                "segments": [spec.to_dict() for spec in specs],
            })
            return True

        if self._phase == "frame":
            if available < FRAME_HEADER_SIZE:
                return False
            seg_id, points, fmt, flags, payload_len, payload_crc = (
                FRAME_HEADER_STRUCT.unpack_from(self._buf, self._pos)
            )
            index = len(self.completed)
            if index >= len(self.manifest):
                raise TapeError(
                    f"出现清单之外的帧（段号 {seg_id}）；清单共 {len(self.manifest)} 段"
                )
            spec = self.manifest[index]
            abs_offset = self._base + self._pos
            self._check_frame_header(
                spec, seg_id, points, fmt, flags, payload_len,
                payload_crc, abs_offset,
            )
            self._frame = {
                "index": index,
                "seg_id": seg_id,
                "points": points,
                "fmt": fmt,
                "flags": flags,
                "payload_len": payload_len,
                "payload_crc": payload_crc,
                "offset": abs_offset,
            }
            self._phase = "payload"
            self._emit(events, {
                "type": "segment_start",
                "index": index,
                "seg_id": seg_id,
                "points": points,
                "sample_format": fmt,
                "format_name": FMT_NAMES.get(fmt, f"fmt{fmt}"),
                "payload_len": payload_len,
            })
            return True

        if self._phase == "payload":
            frame = self._frame
            assert frame is not None
            frame_total = FRAME_HEADER_SIZE + frame["payload_len"] + FRAME_TRAILER_SIZE
            if available < frame_total:
                return False  # 帧尚未收全：绝不登记完成

            payload_start = self._pos + FRAME_HEADER_SIZE
            payload_end = payload_start + frame["payload_len"]
            payload_view = memoryview(self._buf)[payload_start:payload_end]

            actual_payload_crc = crc32(payload_view)
            if actual_payload_crc != frame["payload_crc"]:
                raise TapeError(
                    f"段 #{frame['seg_id']} 载荷 CRC 不符: "
                    f"清单/帧头 {frame['payload_crc']:08x}, 实算 {actual_payload_crc:08x}"
                )

            (frame_crc,) = FRAME_TRAILER_STRUCT.unpack_from(self._buf, payload_end)
            header_crc = crc32(
                memoryview(self._buf)[self._pos:self._pos + FRAME_HEADER_SIZE]
            )
            actual_frame_crc = crc32(payload_view, header_crc)
            if actual_frame_crc != frame_crc:
                raise TapeError(f"段 #{frame['seg_id']} 帧尾 CRC 不符，帧可能损坏")

            completed = CompletedSegment(
                index=frame["index"],
                spec=self.manifest[frame["index"]],
            )
            if self.spool is not None:
                completed.ref = self.spool.write(payload_view)
            elif self.keep_payload:
                completed.payload = bytes(payload_view)
            self.completed.append(completed)

            self._emit(events, {
                "type": "segment_complete",
                "index": frame["index"],
                "seg_id": frame["seg_id"],
                "points": frame["points"],
                "sample_format": frame["fmt"],
                "format_name": FMT_NAMES.get(frame["fmt"], f"fmt{frame['fmt']}"),
                "payload_len": frame["payload_len"],
                "crc32": actual_payload_crc,
                "frame_offset": frame["offset"],
            })

            self._pos += frame_total
            self._frame = None
            payload_view.release()  # 释放对 _buf 的缓冲导出，之后才能压缩/删除前缀

            if len(self.completed) == len(self.manifest):
                end_abs = self._base + self._pos
                if self.header is not None and self.header.tape_len and end_abs != self.header.tape_len:
                    raise TapeError(
                        f"整带长度对不上清单头: 头声明 {self.header.tape_len} B, "
                        f"帧流结束于 {end_abs} B"
                    )
                self._phase = "done"
                self.status = "complete"
                self._emit(events, {
                    "type": "tape_complete",
                    "segments": len(self.completed),
                    "bytes": end_abs,
                })
            else:
                self._phase = "frame"

            self._compact()
            return True

        if self._phase == "done":
            return False

        raise TapeError(f"未知接收阶段: {self._phase}")

    # ---------------------------------------------------------------- validation

    def _validate_manifest(self, specs: list[SegmentSpec]) -> None:
        assert self.header is not None
        if self.header.manifest_count != len(specs):
            raise TapeError(
                f"清单条目数 {len(specs)} 与头部计数 {self.header.manifest_count} 不一致"
            )
        manifest_end = HEADER_SIZE + self.header.manifest_len
        for i, spec in enumerate(specs):
            if spec.seg_id != i + 1:
                raise TapeError(
                    f"清单第 {i + 1} 条段号为 {spec.seg_id}，应为 {i + 1}"
                )
            if spec.sample_format not in SAMPLE_ITEMSIZE:
                raise TapeError(f"段 #{spec.seg_id} 未知采样格式 {spec.sample_format}")
            expected_len = spec.points * SAMPLE_ITEMSIZE[spec.sample_format]
            if spec.payload_len != expected_len:
                raise TapeError(
                    f"段 #{spec.seg_id} 载荷长度 {spec.payload_len} 与 "
                    f"点数 {spec.points} × 字节宽 不符（应为 {expected_len}）"
                )
            if spec.frame_offset < manifest_end:
                raise TapeError(f"段 #{spec.seg_id} 帧偏移 {spec.frame_offset} 落在清单区内")

        for i, spec in enumerate(specs):
            frame_size = FRAME_HEADER_SIZE + spec.payload_len + FRAME_TRAILER_SIZE
            if i + 1 < len(specs):
                next_offset = specs[i + 1].frame_offset
                if next_offset != spec.frame_offset + frame_size:
                    raise TapeError(
                        f"清单偏移链断裂: 段 #{spec.seg_id} 结束于 "
                        f"{spec.frame_offset + frame_size}，下一段起始 {next_offset}"
                    )
            elif self.header.tape_len and spec.frame_offset + frame_size != self.header.tape_len:
                raise TapeError(
                    f"最后一段结束位置 {spec.frame_offset + frame_size} 与整带长度 "
                    f"{self.header.tape_len} 不一致"
                )

    @staticmethod
    def _compare_expected(embedded: list[SegmentSpec],
                          expected: list[SegmentSpec]) -> None:
        if len(embedded) != len(expected):
            raise TapeError(
                f"内嵌清单 {len(embedded)} 段与外部整带清单 {len(expected)} 段不一致"
            )
        fields = ("seg_id", "points", "sample_format", "flags",
                  "payload_len", "crc32", "frame_offset")
        for i, (a, b) in enumerate(zip(embedded, expected)):
            for name in fields:
                if getattr(a, name) != getattr(b, name):
                    raise TapeError(
                        f"第 {i + 1} 段清单字段 {name} 不一致: "
                        f"带内 {getattr(a, name)!r} vs 整带清单 {getattr(b, name)!r}"
                    )

    @staticmethod
    def _check_frame_header(spec: SegmentSpec, seg_id: int, points: int,
                            fmt: int, flags: int, payload_len: int,
                            payload_crc: int, abs_offset: int) -> None:
        if seg_id != spec.seg_id:
            raise TapeError(
                f"帧段号 #{seg_id} 与清单下一段编号 #{spec.seg_id} 不符"
            )
        if points != spec.points:
            raise TapeError(
                f"段 #{spec.seg_id} 曲线点数 {points} 与清单 {spec.points} 不符"
            )
        if fmt != spec.sample_format:
            raise TapeError(f"段 #{spec.seg_id} 采样格式与清单不符")
        if flags != spec.flags:
            raise TapeError(f"段 #{spec.seg_id} 标志位与清单不符")
        if payload_len != spec.payload_len:
            raise TapeError(f"段 #{spec.seg_id} 载荷长度与清单不符")
        if payload_crc != spec.crc32:
            raise TapeError(f"段 #{spec.seg_id} 载荷 CRC 与清单不符")
        if abs_offset != spec.frame_offset:
            raise TapeError(
                f"段 #{spec.seg_id} 帧字节偏移 {abs_offset} 与清单 {spec.frame_offset} 不符"
            )

    # ---------------------------------------------------------------- inspection

    def _current_payload_received(self) -> int:
        if self._phase == "payload" and self._frame is not None:
            payload_start = self._pos + FRAME_HEADER_SIZE
            return max(
                0,
                min(self._frame["payload_len"], len(self._buf) - payload_start),
            )
        return 0

    def _current_header_received(self) -> int:
        if self._phase == "frame":
            return max(0, min(FRAME_HEADER_SIZE, len(self._buf) - self._pos))
        if self._phase == "payload":
            return FRAME_HEADER_SIZE
        return 0

    def current_payload_prefix(self) -> bytes:
        """当前接收中段已到达的载荷字节前缀（可能含半个采样）。"""
        if self._phase != "payload" or self._frame is None:
            return b""
        start = self._pos + FRAME_HEADER_SIZE
        got = self._current_payload_received()
        return bytes(memoryview(self._buf)[start:start + got])

    def get_completed_payload(self, seg_id: int) -> bytes:
        for completed in self.completed:
            if completed.spec.seg_id == seg_id:
                if completed.payload is not None:
                    return completed.payload
                if completed.ref is not None and self.spool is not None:
                    return self.spool.read(completed.ref)
        raise KeyError(f"段 #{seg_id} 尚未完成或无曲线数据")

    def snapshot(self) -> dict[str, Any]:
        completed_index = {c.index: c for c in self.completed}
        next_index = len(self.completed)
        segments: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None

        for i, spec in enumerate(self.manifest):
            done = completed_index.get(i)
            item: dict[str, Any] = {
                "index": i,
                "seg_id": spec.seg_id,
                "points": spec.points,
                "sample_format": spec.sample_format,
                "format_name": spec.format_name,
                "flags": spec.flags,
                "payload_len": spec.payload_len,
                "crc32": spec.crc32,
                "frame_offset": spec.frame_offset,
                "state": "pending",
                "payload_received": 0,
                "header_received": 0,
                "progress": 0.0,
                "curve_available": False,
            }
            if done is not None:
                item["state"] = "complete"
                item["payload_received"] = spec.payload_len
                item["progress"] = 1.0
                item["curve_available"] = True
            elif i == next_index:
                received = self._current_payload_received()
                header_got = self._current_header_received()
                item["state"] = "receiving"
                item["payload_received"] = received
                item["header_received"] = header_got
                if spec.payload_len > 0:
                    item["progress"] = received / spec.payload_len
                else:
                    item["progress"] = 1.0 if self._phase == "payload" else 0.0
                current = {
                    "index": i,
                    "seg_id": spec.seg_id,
                    "points": spec.points,
                    "sample_format": spec.sample_format,
                    "format_name": spec.format_name,
                    "payload_len": spec.payload_len,
                    "payload_received": received,
                    "header_received": header_got,
                    "header_size": FRAME_HEADER_SIZE,
                    "phase": self._phase,
                    "frame_total": FRAME_HEADER_SIZE + spec.payload_len + FRAME_TRAILER_SIZE,
                }
            segments.append(item)

        next_spec = self.manifest[next_index] if next_index < len(self.manifest) else None
        return {
            "status": self.status,
            "error": self.error,
            "phase": self._phase,
            "bytes_fed": self.bytes_fed,
            "tape_len": self.header.tape_len if self.header else 0,
            "manifest_count": (
                len(self.manifest)
                or (self.header.manifest_count if self.header else 0)
            ),
            "manifest_parsed": bool(self.manifest),
            "completed_count": len(self.completed),
            "next_index": next_index if next_spec is not None else None,
            "next_seg_id": next_spec.seg_id if next_spec is not None else None,
            "next_points": next_spec.points if next_spec is not None else None,
            "next_payload_len": next_spec.payload_len if next_spec is not None else None,
            "segments": segments,
            "current": current,
        }
