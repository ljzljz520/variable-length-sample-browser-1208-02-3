"""已完成段曲线的有界落盘存储。

浏览会话可能分块送入整条 64MiB 试带；曲线载荷不全部留在进程内存里，
而是追加到会话专属的单个 spool 文件，按需按偏移读回解码。
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CurveRef:
    spool: str
    offset: int
    length: int


class SpoolStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="tapemeter-spool-", dir=root))
        self.path = self.dir / "curves.bin"
        self._fh = self.path.open("wb+")

    def write(self, payload: bytes | bytearray | memoryview) -> CurveRef:
        offset = self._fh.tell()
        self._fh.write(payload)
        self._fh.flush()  # 立即落到内核文件，保证按偏移另开句柄可读
        return CurveRef(spool=str(self.path), offset=offset, length=len(payload))

    def read(self, ref: CurveRef) -> bytes:
        with open(ref.spool, "rb") as fh:
            fh.seek(ref.offset)
            return fh.read(ref.length)

    def close(self) -> None:
        try:
            self._fh.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)
