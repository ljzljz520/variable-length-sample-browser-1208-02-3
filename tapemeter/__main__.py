"""``python -m tapemeter`` 命令行入口。

子命令：
  gen       生成 tapes/demo_segments.tape 与 tapes/bench_64m.tape
  custody   生成两盘称重记录 + 现场秤签并逐字节交错回放验收
  serve     启动计量浏览窗（Web）
  bench     对指定试带做单核读取计时与工作集计量
  selftest  运行 unittest 套件（含任意字节边界矩阵）
"""

from __future__ import annotations

import argparse
import unittest
from pathlib import Path

from . import bench as bench_mod
from . import custody as custody_mod
from . import tapes as tapes_mod
from . import web as web_mod

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TAPES_DIR = REPO_ROOT / "tapes"
TESTS_DIR = REPO_ROOT / "tests"


def cmd_gen(args: argparse.Namespace) -> int:
    directory = Path(args.dir) if args.dir else DEFAULT_TAPES_DIR
    demo_path = tapes_mod.build_demo_tape(directory)
    print(f"已生成四段示范带: {demo_path}")
    demo_result = bench_mod.run_bench(demo_path, chunk_size=4096, verbose=True)
    if not demo_result["ok"]:
        return 1

    custody_info = custody_mod.build_custody_tapes(directory)
    print(f"已生成两盘称重记录（共用旧盘号 {custody_info['tape_no']}）：")
    for tape in custody_info["tapes"]:
        print(f"  {Path(tape['path']).name} · 盘身份 {tape['uid']} · "
              f"{tape['segments']} 段")
    print(f"现场秤签: {custody_info['slip_path']}")

    bench_path, size, count = tapes_mod.build_bench_tape(directory)
    print(f"已生成性能带: {bench_path} ({size} B, {count} 段, 精确 64 MiB)")
    bench_result = bench_mod.run_bench(
        bench_path,
        chunk_size=bench_mod.parse_size(args.chunk),
        max_seconds=args.max_seconds,
        max_rss_mib=args.max_rss_mib,
        verbose=True,
    )
    return 0 if bench_result["ok"] else 1


def cmd_bench(args: argparse.Namespace) -> int:
    result = bench_mod.run_bench(
        args.tape,
        chunk_size=bench_mod.parse_size(args.chunk),
        max_seconds=args.max_seconds,
        max_rss_mib=args.max_rss_mib,
        verbose=True,
    )
    return 0 if result["ok"] else 1


def cmd_custody(args: argparse.Namespace) -> int:
    directory = Path(args.dir) if args.dir else DEFAULT_TAPES_DIR
    info = custody_mod.build_custody_tapes(directory)
    print(f"已生成两盘共用旧盘号 {info['tape_no']} 的称重记录：")
    for tape in info["tapes"]:
        print(f"  {Path(tape['path']).name} · 盘身份 {tape['uid']} · "
              f"{tape['segments']} 段 · {tape['size']} B")
    print(f"现场秤签: {info['slip_path']}")

    descriptors, slip = custody_mod.load_custody_directory(directory)
    ledger = custody_mod.CustodyLedger()
    for descriptor in descriptors:
        ledger.load_tape(descriptor)
    blobs = {
        descriptor["custody"]["tape_uid"]: Path(descriptor["path"]).read_bytes()
        for descriptor in descriptors
    }
    mode = args.mode
    split = args.split
    if mode == "halves":
        custody_mod.replay_halves(
            ledger, blobs,
            split=split,
            order=[d["custody"]["tape_uid"] for d in descriptors],
        )
    else:
        custody_mod.replay_bytes(
            ledger, blobs,
            order=[d["custody"]["tape_uid"] for d in descriptors],
        )

    ok, diffs = ledger.matches_slip(slip)
    settlement = ledger.settlement()
    print(f"回放模式: {mode}（逐字节；两盘交错/后半段错时）")
    print(f"交接 {settlement['handovers']} 次 · 借出 {settlement['borrow_count']} / "
          f"归还 {settlement['return_count']} / 撤销 {settlement['revoke_count']}")
    print(f"用量 借出 {settlement['borrowed_usage']} g · 归还 "
          f"{settlement['returned_usage']} g · 撤销 {settlement['revoked_usage']} g · "
          f"结存 {settlement['net_outstanding_usage']} g")
    print(f"现场秤签核对: {'一致' if ok else '不一致'}")
    for diff in diffs:
        print(f"  差异: {diff}")

    worst = 0.0
    for tape in ledger.tapes.values():
        latency = None
        if tape.finalized_at and tape.last_feed_at:
            latency = (tape.finalized_at - tape.last_feed_at) * 1000
            worst = max(worst, latency)
        line = (f"  {tape.uid}: {tape.receiver.status} · 凭证 {len(tape.vouchers)} 张"
                f" · 归还印 {len(ledger.return_seals(tape.uid))} 枚")
        if latency is not None:
            line += f" · 末字节后可领 {latency:.1f} ms"
        print(line)
    print(f"最慢领取延迟 {worst:.1f} ms（上限 "
          f"{custody_mod.CLAIM_LATENCY_LIMIT_SECONDS * 1000:.0f} ms）")
    passed = ok and worst <= custody_mod.CLAIM_LATENCY_LIMIT_SECONDS * 1000
    print(f"结果: {'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


def cmd_serve(args: argparse.Namespace) -> int:
    return web_mod.main([
        "--host", args.host,
        "--port", str(args.port),
        *(["--tape-dir", args.tape_dir] if args.tape_dir else []),
    ])


def cmd_selftest(_args: argparse.Namespace) -> int:
    loader = unittest.TestLoader()
    suite = loader.discover(str(TESTS_DIR), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tapemeter",
        description="变长采样段计量浏览窗：分块送带、清单核对、曲线展开与进度计量",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("gen", help="生成内置试带（四段示范带 + 64MiB 性能带）")
    p_gen.add_argument("--dir", default=None, help="输出目录（默认 ./tapes）")
    p_gen.add_argument("--chunk", default="1M", help="生成后自检读取分块大小")
    p_gen.add_argument("--max-seconds", type=float, default=4.0)
    p_gen.add_argument("--max-rss-mib", type=float, default=40.0)
    p_gen.set_defaults(func=cmd_gen)

    p_custody = sub.add_parser("custody", help="生成两盘称重记录并逐字节交错回放验收")
    p_custody.add_argument("--dir", default=None, help="目录（默认 ./tapes）")
    p_custody.add_argument("--mode", choices=("bytes", "halves"), default="bytes",
                           help="bytes=两盘逐字节交错；halves=后半段按盘错时到达")
    p_custody.add_argument("--split", type=float, default=0.5,
                           help="halves 模式下前半段比例")
    p_custody.set_defaults(func=cmd_custody)

    p_serve = sub.add_parser("serve", help="启动浏览器计量窗")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--tape-dir", default=None)
    p_serve.set_defaults(func=cmd_serve)

    p_bench = sub.add_parser("bench", help="单核读取计时 / 工作集计量")
    p_bench.add_argument("tape", help="试带文件路径")
    p_bench.add_argument("--chunk", default="1M", help="读取分块大小，如 64K / 1M")
    p_bench.add_argument("--max-seconds", type=float, default=None)
    p_bench.add_argument("--max-rss-mib", type=float, default=None)
    p_bench.set_defaults(func=cmd_bench)

    p_test = sub.add_parser("selftest", help="运行全部单元/边界/API 测试")
    p_test.set_defaults(func=cmd_selftest)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
