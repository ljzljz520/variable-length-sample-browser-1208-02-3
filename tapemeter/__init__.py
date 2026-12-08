"""变长采样段计量浏览窗（tapemeter）。

模块划分：

* :mod:`tapemeter.format` — STAPETP1 格式、整带清单与 CRC；
* :mod:`tapemeter.reader` — 任意字节边界可续的流式接收核心；
* :mod:`tapemeter.tapes` — 0/127/128/16384 四段示范带与 64MiB 性能带生成；
* :mod:`tapemeter.curves` — 采样解码与峰值保留降采样；
* :mod:`tapemeter.store` — 完成段曲线的有界 spool；
* :mod:`tapemeter.bench` — 单核耗时/工作集计量；
* :mod:`tapemeter.web` — 浏览窗 HTTP 服务与 JSON API。
"""

from .curves import decimate_pairs, decode_samples
from .format import (
    CANONICAL_LENGTHS,
    FMT_FLOAT32,
    FMT_INT16,
    MAGIC,
    SegmentSpec,
    TapeError,
    TapeHeader,
    crc32,
    read_manifest,
)
from .reader import CompletedSegment, StreamingReceiver

__version__ = "1.0.0"

__all__ = [
    "CANONICAL_LENGTHS",
    "CompletedSegment",
    "FMT_FLOAT32",
    "FMT_INT16",
    "MAGIC",
    "SegmentSpec",
    "StreamingReceiver",
    "TapeError",
    "TapeHeader",
    "crc32",
    "decimate_pairs",
    "decode_samples",
    "read_manifest",
    "__version__",
]
