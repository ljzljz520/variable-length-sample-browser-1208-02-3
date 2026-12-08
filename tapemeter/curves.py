"""采样载荷解码与浏览用降采样（纯标准库）。"""

from __future__ import annotations

import array
import sys

from .format import FMT_FLOAT32, FMT_INT16, SAMPLE_ITEMSIZE, TapeError


def decode_samples(payload: bytes, sample_format: int) -> array.array:
    if sample_format == FMT_INT16:
        values = array.array("h")
    elif sample_format == FMT_FLOAT32:
        values = array.array("f")
    else:
        raise TapeError(f"未知采样格式: {sample_format}")
    if payload:
        values.frombytes(payload)
        if sys.byteorder != "little":
            values.byteswap()
    return values


def payload_complete_prefix(payload: bytes, sample_format: int) -> bytes:
    """截掉末尾不足一个采样的字节（接收中的部分曲线用）。"""
    item = SAMPLE_ITEMSIZE[sample_format]
    return payload[: len(payload) - (len(payload) % item)]


def decimate_pairs(values, limit: int = 2400) -> list[list[float]]:
    """把序列降为 ``[下标, 值]`` 点对。

    点数不超过 ``limit`` 时原样返回；否则按桶取最小/最大峰值并按原始
    下标顺序输出，保证 16384 点大段在画布上的峰形不被步长抽样抹平。
    """
    n = len(values)
    if n == 0:
        return []
    if n <= limit:
        return [[i, values[i]] for i in range(n)]

    bucket = (n + limit - 1) // limit
    out: list[list[float]] = []
    for start in range(0, n, bucket):
        end = min(n, start + bucket)
        imin = imax = start
        vmin = vmax = values[start]
        for i in range(start + 1, end):
            v = values[i]
            if v < vmin:
                vmin, imin = v, i
            elif v > vmax:
                vmax, imax = v, i
        if imin <= imax:
            out.append([imin, vmin])
            out.append([imax, vmax])
        else:
            out.append([imax, vmax])
            out.append([imin, vmin])
    return out
