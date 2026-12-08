"""tapemeter 验收测试：格式/边界/清单/完成语义/性能/Web API。

运行：python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import random
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tapemeter.bench import run_bench
from tapemeter.curves import decimate_pairs, decode_samples
from tapemeter.format import (
    CANONICAL_LENGTHS,
    FMT_INT16,
    FRAME_HEADER_SIZE,
    load_sidecar,
    manifest_from_sidecar,
    read_manifest,
)
from tapemeter.reader import StreamingReceiver
from tapemeter.tapes import build_bench_tape, build_demo_tape, demo_payload, write_tape
from tapemeter.web import create_server

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"


def feed_file(path: Path, chunk_size: int, receiver: StreamingReceiver | None = None):
    receiver = receiver or StreamingReceiver()
    events = []
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            events.extend(receiver.feed(chunk))
            if receiver.status != "running":
                break
    return receiver, events


def http_request(base: str, method: str, path: str, body=None,
                 content_type: str = "application/json"):
    url = base + path
    data = None
    headers = {}
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
            headers["Content-Type"] = content_type
        else:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "json" in ctype:
                return resp.status, json.loads(raw.decode("utf-8"))
            return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return exc.code, raw


class TapeCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="tapemeter-test-"))
        cls.demo = build_demo_tape(cls.tmp)
        cls.demo_bytes = cls.demo.read_bytes()
        cls.header, cls.specs = read_manifest(cls.demo)
        # 不含 16384 大段的小带，用于穷举所有二分边界
        cls.small = write_tape(
            cls.tmp / "small_0_127_128.tape",
            [(0, FMT_INT16, demo_payload),
             (127, FMT_INT16, demo_payload),
             (128, FMT_INT16, demo_payload)],
        )[0]
        cls.small_bytes = cls.small.read_bytes()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ---------------------------------------------------------- 清单形状

    def test_01_canonical_four_lengths_and_manifest(self):
        self.assertEqual(CANONICAL_LENGTHS, (0, 127, 128, 16384))
        self.assertEqual([s.points for s in self.specs], [0, 127, 128, 16384])
        self.assertEqual([s.seg_id for s in self.specs], [1, 2, 3, 4])
        self.assertEqual([s.payload_len for s in self.specs], [0, 254, 256, 32768])
        self.assertEqual(self.header.tape_len, len(self.demo_bytes))
        # 清单偏移链连续且末段对齐整带长度
        for i, spec in enumerate(self.specs):
            frame_size = FRAME_HEADER_SIZE + spec.payload_len + 4
            self.assertEqual(
                spec.frame_offset + frame_size,
                self.specs[i + 1].frame_offset if i + 1 < len(self.specs)
                else self.header.tape_len,
            )
        # sidecar 清单存在且可回填
        sidecar = load_sidecar(self.demo)
        self.assertIsNotNone(sidecar)
        self.assertEqual(len(manifest_from_sidecar(sidecar)), 4)

    def test_02_full_pass_across_chunk_sizes(self):
        for chunk in [1, 2, 3, 7, 16, 63, 127, 128, 129, 255, 256, 257,
                      1024, 4096, 65536, 1 << 20]:
            with self.subTest(chunk=chunk):
                r, events = feed_file(self.demo, chunk)
                self.assertEqual(r.status, "complete", msg=r.error)
                self.assertEqual(len(r.completed), 4)
                self.assertEqual([c.spec.points for c in r.completed],
                                 [0, 127, 128, 16384])
                self.assertEqual([c.spec.seg_id for c in r.completed], [1, 2, 3, 4])
                snap = r.snapshot()
                self.assertIsNone(snap["next_seg_id"])
                self.assertEqual(snap["completed_count"], 4)
                self.assertEqual(snap["bytes_fed"], len(self.demo_bytes))
                self.assertTrue(any(e["type"] == "tape_complete" for e in events))
                big = [e for e in events if e["type"] == "segment_complete"
                       and e["seg_id"] == 4][0]
                self.assertEqual(big["points"], 16384)
                self.assertRegex(f"{big['crc32']:08x}", r"^[0-9a-f]{8}$")

    def test_03_byte_by_byte_stop_and_continue(self):
        """逐字节喂入 = 在每一个字节边界停下再继续；重点核对大段中途状态。"""
        big_off = self.specs[3].frame_offset
        prefix_end = big_off + FRAME_HEADER_SIZE + 1000  # 大段载荷收到 1000 B

        r = StreamingReceiver()
        for i in range(prefix_end):
            r.feed(self.demo_bytes[i:i + 1])
        self.assertEqual(r.status, "running")
        self.assertEqual(len(r.completed), 3, "大段未收全时前三段可登记")
        snap = r.snapshot()
        self.assertEqual(snap["next_seg_id"], 4)
        self.assertEqual(snap["next_points"], 16384)
        cur = snap["current"]
        self.assertEqual(cur["seg_id"], 4)
        self.assertEqual(cur["payload_received"], 1000)
        row = snap["segments"][3]
        self.assertEqual(row["state"], "receiving")
        self.assertLess(row["progress"], 1.0)
        self.assertFalse(any(
            e["type"] == "segment_complete" and e["seg_id"] == 4
            for e in r.event_log
        ))

        # 从该字节边界继续，仍逐字节
        for i in range(prefix_end, len(self.demo_bytes)):
            r.feed(self.demo_bytes[i:i + 1])
        self.assertEqual(r.status, "complete", msg=r.error)
        self.assertEqual(len(r.completed), 4)
        self.assertEqual(r.completed[3].spec.points, 16384)

    def test_04_exhaustive_single_split_every_boundary_small_tape(self):
        data = self.small_bytes
        for k in range(len(data) + 1):
            with self.subTest(split=k):
                r = StreamingReceiver()
                r.feed(data[:k])
                r.feed(data[k:])
                self.assertEqual(r.status, "complete", msg=f"split={k}: {r.error}")
                self.assertEqual([c.spec.points for c in r.completed],
                                 [0, 127, 128])
                self.assertEqual(r.snapshot()["next_seg_id"], None)

    def test_05_targeted_splits_inside_big_segment(self):
        data = self.demo_bytes
        big = self.specs[3]
        end = big.frame_offset + FRAME_HEADER_SIZE + big.payload_len + 4
        positions = {big.frame_offset, big.frame_offset + 1,
                     big.frame_offset + 19, big.frame_offset + 20,
                     big.frame_offset + 21, big.frame_offset + 20 + 127,
                     big.frame_offset + 20 + 128, big.frame_offset + 20 + 129,
                     big.frame_offset + 20 + 1000,
                     big.frame_offset + 20 + big.payload_len - 1,
                     big.frame_offset + 20 + big.payload_len,
                     big.frame_offset + 20 + big.payload_len + 1,
                     big.frame_offset + 20 + big.payload_len + 3,
                     end}
        rng = random.Random(20261208)
        for _ in range(48):
            positions.add(rng.randrange(big.frame_offset, end + 1))
        for k in sorted(positions):
            with self.subTest(split=k):
                r = StreamingReceiver()
                r.feed(data[:k])
                r.feed(data[k:])
                self.assertEqual(r.status, "complete", msg=f"split={k}: {r.error}")
                self.assertEqual(r.completed[3].spec.points, 16384)

    def test_06_pause_then_resume_same_receiver(self):
        r = StreamingReceiver()
        data = self.demo_bytes
        for i in range(0, 7000, 37):
            r.feed(data[i:min(i + 37, 7000)])
        self.assertEqual(r.status, "running")
        mid_snap = r.snapshot()
        self.assertGreaterEqual(mid_snap["completed_count"], 0)
        # 模拟用户暂停：一段时间不喂；状态无任何时间相关依赖
        for i in range(7000, len(data), 512):
            r.feed(data[i:i + 512])
        self.assertEqual(r.status, "complete", msg=r.error)
        self.assertEqual(len(r.completed), 4)

    def test_07_sidecar_manifest_mismatch_is_rejected(self):
        sidecar = load_sidecar(self.demo)
        good = manifest_from_sidecar(sidecar)
        r = StreamingReceiver(expected_manifest=good)
        r.feed(self.demo_bytes)
        self.assertEqual(r.status, "complete", msg=r.error)

        bad_doc = json.loads(json.dumps(sidecar))
        bad_doc["segments"][3]["points"] = 16383  # 与带内 16384 不一致
        bad = manifest_from_sidecar(bad_doc)
        r2 = StreamingReceiver(expected_manifest=bad)
        events = r2.feed(self.demo_bytes)
        self.assertEqual(r2.status, "error")
        self.assertIn("不一致", r2.error)
        self.assertTrue(any(e["type"] == "error" for e in events))

    def test_08_crc_and_header_tampering_rejected(self):
        # 翻转大段载荷中的一个字节 -> 载荷 CRC 失败
        corrupt = bytearray(self.demo_bytes)
        big_off = self.specs[3].frame_offset
        corrupt[big_off + FRAME_HEADER_SIZE + 500] ^= 0xFF
        p = self.tmp / "corrupt_payload.tape"
        p.write_bytes(corrupt)
        r, _ = feed_file(p, 4096)
        self.assertEqual(r.status, "error")
        self.assertIn("CRC", r.error)
        self.assertEqual(len(r.completed), 3)  # 大段不能登记

        # 翻转大段帧头里的点数字段 -> 与清单点数对不上
        corrupt2 = bytearray(self.demo_bytes)
        corrupt2[big_off + 4] ^= 0x01  # frame header: seg_id u32 @0, points u32 @4
        p2 = self.tmp / "corrupt_header.tape"
        p2.write_bytes(corrupt2)
        r2, _ = feed_file(p2, 4096)
        self.assertEqual(r2.status, "error")
        self.assertIn("点数", r2.error)

    def test_09_zero_point_segment_is_registered(self):
        r = StreamingReceiver(keep_payload=True)
        first_frame_end = self.specs[0].frame_offset + FRAME_HEADER_SIZE + 0 + 4
        r.feed(self.demo_bytes[:first_frame_end])
        self.assertEqual(len(r.completed), 1)
        self.assertEqual(r.completed[0].spec.points, 0)
        self.assertEqual(r.get_completed_payload(1), b"")
        values = decode_samples(b"", FMT_INT16)
        self.assertEqual(len(values), 0)
        self.assertEqual(decimate_pairs(values), [])

    def test_10_curve_decode_and_peak_decimation(self):
        r = StreamingReceiver(keep_payload=True)
        r.feed(self.demo_bytes)
        payload = r.get_completed_payload(4)
        self.assertEqual(len(payload), 16384 * 2)
        values = decode_samples(payload, FMT_INT16)
        self.assertEqual(len(values), 16384)
        pairs = decimate_pairs(values, limit=2400)
        self.assertLessEqual(len(pairs), 2 * 2400)
        self.assertEqual(pairs[0][0], 0)
        self.assertEqual(pairs[-1][0], 16384 - 1)
        # 峰值降采样保留了全局最大/最小值
        ys = [y for _x, y in pairs]
        self.assertEqual(max(ys), max(values))
        self.assertEqual(min(ys), min(values))


class BenchmarkTests(unittest.TestCase):
    def test_11_bench_tape_exact_64m_and_perf_limits(self):
        tmp = Path(tempfile.mkdtemp(prefix="tapemeter-bench-"))
        try:
            path, size, count = build_bench_tape(tmp)
            self.assertEqual(size, 64 * 1024 * 1024)
            self.assertEqual(path.stat().st_size, 64 * 1024 * 1024)
            self.assertEqual(count, 2048)
            _h, specs = read_manifest(path)
            self.assertEqual([s.points for s in specs[:4]],
                             [0, 127, 128, 16384])
            self.assertEqual(specs[0].points, 0)
            result = run_bench(path, chunk_size=1 << 20,
                               max_seconds=4.0, max_rss_mib=40.0, verbose=False)
            self.assertTrue(result["ok"], msg=json.dumps(result, indent=2))
            self.assertLess(result["elapsed_seconds"], 4.0)
            self.assertLessEqual(result["rss_delta_peak_mib"], 40.0)
            self.assertEqual(result["segments"], 2048)
            self.assertGreater(result["throughput_mib_s"], 16.0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_12_shipped_bench_tape_if_present(self):
        shipped = REPO_ROOT / "tapes" / "bench_64m.tape"
        if not shipped.exists():
            self.skipTest("tapes/bench_64m.tape 尚未生成（运行 python -m tapemeter gen）")
        result = run_bench(shipped, chunk_size=1 << 20,
                           max_seconds=4.0, max_rss_mib=40.0, verbose=False)
        self.assertTrue(result["ok"], msg=json.dumps(result, indent=2))


class WebApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="tapemeter-web-"))
        cls.demo = build_demo_tape(cls.tmp)
        cls.demo_bytes = cls.demo.read_bytes()
        _h, cls.specs = read_manifest(cls.demo)
        cls.small = write_tape(
            cls.tmp / "small.tape",
            [(0, FMT_INT16, demo_payload),
             (127, FMT_INT16, demo_payload),
             (128, FMT_INT16, demo_payload)],
        )[0]
        cls.httpd = create_server("127.0.0.1", 0, tape_dir=cls.tmp, web_dir=WEB_DIR)
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.tapemeter_manager.close_all()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_13_static_window_and_tape_list(self):
        status, html = http_request(self.base, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("计量浏览窗", html.decode("utf-8"))
        for asset, needle in (("/app.js", "drawCurve"), ("/styles.css", "progress-fill")):
            status, body = http_request(self.base, "GET", asset)
            self.assertEqual(status, 200, msg=asset)
            self.assertIn(needle, body.decode("utf-8"))
        status, data = http_request(self.base, "GET", "/api/tapes")
        self.assertEqual(status, 200)
        names = {t["name"] for t in data["tapes"]}
        self.assertIn("demo_segments.tape", names)
        demo = next(t for t in data["tapes"] if t["name"] == "demo_segments.tape")
        self.assertEqual([s["points"] for s in demo["segments"]],
                         [0, 127, 128, 16384])

    def test_14_step_session_full_flow_and_curves(self):
        status, data = http_request(self.base, "POST", "/api/sessions",
                                    {"tape": "demo_segments.tape", "chunk_size": 1024})
        self.assertEqual(status, 200, msg=data)
        sid = data["sid"]
        self.assertEqual(data["snapshot"]["status"], "running")
        self.assertEqual(data["snapshot"]["manifest_count"], 0)  # 尚未喂字节

        resp = None
        for _ in range(64):
            status, resp = http_request(self.base, "POST",
                                        f"/api/sessions/{sid}/step", {})
            self.assertEqual(status, 200, msg=resp)
            snap = resp["snapshot"]
            if snap["status"] == "complete" or resp.get("eof"):
                break
        snap = resp["snapshot"]
        self.assertEqual(snap["manifest_count"], 4)
        self.assertEqual(snap["status"], "complete", msg=snap.get("error"))
        self.assertEqual(snap["completed_count"], 4)
        self.assertIsNone(snap["next_seg_id"])

        status, curve4 = http_request(
            self.base, "GET", f"/api/sessions/{sid}/curve/4?limit=2400")
        self.assertEqual(status, 200, msg=curve4)
        self.assertEqual(curve4["points"], 16384)
        self.assertGreater(len(curve4["curve"]), 1000)
        self.assertTrue(curve4["decimated"])

        status, curve1 = http_request(self.base, "GET",
                                      f"/api/sessions/{sid}/curve/1")
        self.assertEqual(status, 200)
        self.assertEqual(curve1["points"], 0)
        self.assertEqual(curve1["curve"], [])

        status, missing = http_request(self.base, "GET",
                                       f"/api/sessions/{sid}/curve/99")
        self.assertEqual(status, 404)

        # 配置分块 + 复位
        status, cfg = http_request(self.base, "POST",
                                   f"/api/sessions/{sid}/config",
                                   {"chunk_size": 512})
        self.assertEqual(status, 200)
        self.assertEqual(cfg["chunk_size"], 512)
        status, reset = http_request(self.base, "POST",
                                     f"/api/sessions/{sid}/reset", {})
        self.assertEqual(status, 200)
        self.assertEqual(reset["snapshot"]["completed_count"], 0)
        status, step = http_request(self.base, "POST",
                                    f"/api/sessions/{sid}/step", {})
        self.assertEqual(status, 200)
        self.assertEqual(step["snapshot"]["bytes_fed"], 512)

        status, deleted = http_request(self.base, "DELETE",
                                       f"/api/sessions/{sid}")
        self.assertEqual(status, 200)
        status, _ = http_request(self.base, "GET", f"/api/sessions/{sid}")
        self.assertEqual(status, 404)

    def test_15_push_session_byte_by_byte(self):
        status, data = http_request(self.base, "POST", "/api/sessions",
                                   {"mode": "push", "chunk_size": 1})
        self.assertEqual(status, 200, msg=data)
        sid = data["sid"]
        blob = self.small.read_bytes()
        for i in range(len(blob)):
            status, resp = http_request(
                self.base, "POST", f"/api/sessions/{sid}/push",
                blob[i:i + 1], content_type="application/octet-stream")
            self.assertEqual(status, 200, msg=resp)
        self.assertEqual(resp["snapshot"]["status"], "complete",
                         msg=resp["snapshot"].get("error"))
        self.assertEqual(
            [s["points"] for s in resp["snapshot"]["segments"]], [0, 127, 128])
        status, curve2 = http_request(self.base, "GET",
                                      f"/api/sessions/{sid}/curve/2")
        self.assertEqual(status, 200)
        self.assertEqual(curve2["points"], 127)
        self.assertEqual(len(curve2["curve"]), 127)
        http_request(self.base, "DELETE", f"/api/sessions/{sid}")

    def test_16_push_large_segment_incomplete_not_complete(self):
        status, data = http_request(self.base, "POST", "/api/sessions",
                                   {"mode": "push"})
        sid = data["sid"]
        blob = self.demo_bytes
        big_off = self.specs[3].frame_offset
        cut = big_off + FRAME_HEADER_SIZE + 4096
        # 用 4096 字节块把前缀精确推到 cut（最后一块截断，不越界）
        resp = None
        off = 0
        while off < cut:
            chunk = blob[off:min(off + 4096, cut)]
            status, resp = http_request(
                self.base, "POST", f"/api/sessions/{sid}/push",
                chunk, content_type="application/octet-stream")
            self.assertEqual(status, 200, msg=resp)
            off += len(chunk)
        snap = resp["snapshot"]
        self.assertEqual(snap["status"], "running")
        self.assertEqual(snap["completed_count"], 3)
        self.assertEqual(snap["next_seg_id"], 4)
        self.assertEqual(snap["segments"][3]["state"], "receiving")
        self.assertEqual(snap["segments"][3]["payload_received"], 4096)
        # 从精确字节边界继续推送剩余部分
        for off in range(cut, len(blob), 8192):
            status, resp = http_request(
                self.base, "POST", f"/api/sessions/{sid}/push",
                blob[off:off + 8192], content_type="application/octet-stream")
            self.assertEqual(status, 200, msg=resp)
        self.assertEqual(resp["snapshot"]["status"], "complete",
                         msg=resp["snapshot"].get("error"))
        http_request(self.base, "DELETE", f"/api/sessions/{sid}")

    def test_17_illegal_tape_name_rejected(self):
        status, data = http_request(self.base, "POST", "/api/sessions",
                                    {"tape": "../app.py"})
        self.assertEqual(status, 400)
        status, _ = http_request(self.base, "GET", "/tapes/evil%20name.tape")
        self.assertIn(status, (400, 404))


if __name__ == "__main__":
    unittest.main(verbosity=2)
