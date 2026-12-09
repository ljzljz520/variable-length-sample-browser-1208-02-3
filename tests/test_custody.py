"""检定砝码交接验收：两盘归属、凭证、撤销、印章与 180 ms 可领。"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tapemeter.custody import (
    ACTION_BORROW,
    ACTION_RETURN,
    ACTION_REVOKE,
    CLAIM_LATENCY_LIMIT_SECONDS,
    CustodyLedger,
    build_custody_tapes,
    build_scale_slip,
    demo_handovers,
    load_custody_directory,
    pack_flags,
    unpack_flags,
    usage_from_payload,
    verify_voucher_against_ledger,
    verify_voucher_against_tape,
)
from tapemeter.format import read_manifest
from tapemeter.web import create_server

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"


def http_request(base: str, method: str, path: str, body=None):
    url = base + path
    data = None
    headers = {}
    if body is not None:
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


class CustodyFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="tapemeter-custody-"))
        cls.info = build_custody_tapes(cls.tmp)
        cls.descriptors, cls.slip = load_custody_directory(cls.tmp)
        cls.blobs = {
            d["custody"]["tape_uid"]: Path(d["path"]).read_bytes()
            for d in cls.descriptors
        }
        cls.uids = [d["custody"]["tape_uid"] for d in cls.descriptors]
        cls.tape_paths = {
            d["custody"]["tape_uid"]: d["path"] for d in cls.descriptors
        }

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def make_ledger(self):
        ledger = CustodyLedger()
        for descriptor in self.descriptors:
            ledger.load_tape(descriptor)
        return ledger

    def feed_all(self, ledger, *, order=None, step=1):
        order = order or self.uids
        cursors = {uid: 0 for uid in order}
        total = max(len(self.blobs[uid]) for uid in order)
        for i in range(0, total, step):
            for uid in order:
                if cursors[uid] < len(self.blobs[uid]):
                    end = min(len(self.blobs[uid]), cursors[uid] + step)
                    ledger.feed(uid, self.blobs[uid][cursors[uid]:end])
                    cursors[uid] = end


class CustodyPlanTests(CustodyFixture):
    def test_01_plan_is_twenty_handovers_with_two_revokes(self):
        handovers = demo_handovers()
        self.assertEqual(len(handovers), 20)
        counts = {ACTION_BORROW: 0, ACTION_RETURN: 0, ACTION_REVOKE: 0}
        for h in handovers:
            counts[h.action] += 1
        self.assertEqual(counts[ACTION_BORROW], 10)
        self.assertEqual(counts[ACTION_RETURN], 8)
        self.assertEqual(counts[ACTION_REVOKE], 2)
        slip = build_scale_slip(handovers)
        self.assertEqual(slip["handovers"], 20)
        self.assertEqual(slip["revoke_count"], 2)
        self.assertEqual(slip["net_outstanding_usage"], 0)
        for entry in slip["by_weight"]:
            self.assertEqual(entry["outstanding"], 0)

    def test_02_two_tapes_share_legacy_number_but_distinct_uids(self):
        self.assertEqual(self.info["tape_no"], "R-2019-017")
        self.assertEqual(len(self.uids), 2)
        self.assertEqual(
            {d["custody"]["tape_no"] for d in self.descriptors}, {"R-2019-017"}
        )
        self.assertEqual(self.uids, sorted(self.uids))
        self.assertNotEqual(self.uids[0], self.uids[1])

    def test_03_flags_roundtrip_weight_number_and_action(self):
        for weight in (1001, 2048, 4095):
            for action in (ACTION_BORROW, ACTION_RETURN, ACTION_REVOKE):
                flags = pack_flags(weight, action)
                self.assertEqual(unpack_flags(flags), (weight, action))
                self.assertLess(flags, 1 << 16)

    def test_04_usage_is_last_settled_sample(self):
        ledger = self.make_ledger()
        self.feed_all(ledger, step=7)
        for tape in ledger.tapes.values():
            for txn in tape.transactions:
                payload = tape.receiver.get_completed_payload(txn.seg_id)
                self.assertEqual(usage_from_payload(payload), txn.usage)


class CustodyReplayTests(CustodyFixture):
    def test_05_byte_interleaved_replay_completes_both(self):
        ledger = self.make_ledger()
        started = time.perf_counter()
        self.feed_all(ledger, step=1)  # 两盘逐字节交错
        elapsed = time.perf_counter() - started
        for uid in self.uids:
            tape = ledger.tapes[uid]
            self.assertEqual(tape.receiver.status, "complete", msg=tape.error)
            self.assertTrue(tape.finalized)
            self.assertEqual(len(tape.vouchers), len(tape.transactions))
        ok, diffs = ledger.matches_slip(self.slip)
        self.assertTrue(ok, msg=diffs)
        self.assertEqual(ledger.settlement()["handovers"], 20)
        self.assertEqual(ledger.settlement()["net_outstanding_usage"], 0)
        self.assertLess(elapsed, 5.0)

    def test_06_late_second_half_still_belongs_to_its_reel(self):
        """后半段按盘错时到达：A 先收齐，B 的后半段晚到。"""
        ledger = self.make_ledger()
        a, b = self.uids
        cut_a = len(self.blobs[a]) // 2
        cut_b = len(self.blobs[b]) // 2
        # 前半段交错逐字节（两盘各推进到各自 cut）
        for i in range(max(cut_a, cut_b)):
            if i < cut_a:
                ledger.feed(a, self.blobs[a][i:i + 1])
            if i < cut_b:
                ledger.feed(b, self.blobs[b][i:i + 1])
        # A 的后半段先到，B 的后半段尚未到达
        for i in range(cut_a, len(self.blobs[a])):
            ledger.feed(a, self.blobs[a][i:i + 1])
        self.assertEqual(ledger.tapes[a].receiver.status, "complete")
        # B 仍缺后半段，未完整且无有效印
        self.assertEqual(ledger.tapes[b].receiver.status, "running")
        self.assertEqual(ledger.return_seals(b), [])
        for v in ledger.vouchers_for_uid(b):
            self.assertFalse(v.claimable)
        # B 后半段错时到达
        for i in range(cut_b, len(self.blobs[b])):
            ledger.feed(b, self.blobs[b][i:i + 1])
        self.assertEqual(ledger.tapes[b].receiver.status, "complete")
        # 两盘凭证各自归属，旧盘号相同也不串
        for uid in self.uids:
            voucher_uids = {v.tape_uid for v in ledger.vouchers_for_uid(uid)}
            self.assertEqual(voucher_uids, {uid})
        self.assertEqual(len(ledger.vouchers_for_tape_no("R-2019-017")), 20)
        ok, diffs = ledger.matches_slip(self.slip)
        self.assertTrue(ok, msg=diffs)

    def test_07_feeding_one_reel_twice_before_other_still_correct(self):
        """极端错时：先完整喂 A，再完整喂 B；归属仍按 uid。"""
        ledger = self.make_ledger()
        a, b = self.uids
        for i in range(len(self.blobs[a])):
            ledger.feed(a, self.blobs[a][i:i + 1])
        for i in range(len(self.blobs[b])):
            ledger.feed(b, self.blobs[b][i:i + 1])
        self.assertTrue(ledger.tapes[a].finalized)
        self.assertTrue(ledger.tapes[b].finalized)
        self.assertTrue(ledger.matches_slip(self.slip)[0])

    def test_08_incomplete_reel_has_no_valid_return_seal(self):
        ledger = self.make_ledger()
        a, b = self.uids
        # B 完整，A 缺末尾 8 字节（末段帧尾 CRC 未到）
        for i in range(len(self.blobs[b])):
            ledger.feed(b, self.blobs[b][i:i + 1])
        for i in range(len(self.blobs[a]) - 8):
            ledger.feed(a, self.blobs[a][i:i + 1])
        self.assertEqual(ledger.tapes[a].receiver.status, "running")
        self.assertFalse(ledger.tapes[a].finalized)
        self.assertEqual(ledger.return_seals(a), [])
        claims = ledger.claim("计量室", tape_uid=a)
        self.assertEqual(claims, [])
        for v in ledger.vouchers_for_uid(a):
            self.assertFalse(v.claimable)
            if v.action in (ACTION_RETURN, ACTION_REVOKE):
                self.assertFalse(v.valid)
                self.assertIsNone(v.stamp)
        # B 的归还印不受 A 未完整影响
        self.assertGreater(len(ledger.return_seals(b)), 0)
        # A 末字节到达后才有有效归还印
        for i in range(len(self.blobs[a]) - 8, len(self.blobs[a])):
            ledger.feed(a, self.blobs[a][i:i + 1])
        self.assertTrue(ledger.tapes[a].finalized)
        self.assertEqual(len(ledger.return_seals(a)), 5)
        self.assertEqual(len(ledger.claim("计量室", tape_uid=a)), 10)

    def test_09_corrupt_reel_keeps_no_return_seal(self):
        ledger = self.make_ledger()
        a, b = self.uids
        for i in range(len(self.blobs[b])):
            ledger.feed(b, self.blobs[b][i:i + 1])
        corrupt = bytearray(self.blobs[a])
        corrupt[342] ^= 0xFF  # 段 #1 载荷内 -> 载荷 CRC 失败
        for i in range(len(corrupt)):
            ledger.feed(a, bytes(corrupt[i:i + 1]))
            if ledger.tapes[a].receiver.status == "error":
                break
        self.assertEqual(ledger.tapes[a].receiver.status, "error")
        self.assertEqual(ledger.return_seals(a), [])
        self.assertEqual(ledger.claim("计量室", tape_uid=a), [])

    def test_09b_cross_feeding_one_reel_into_the_other_is_rejected(self):
        """旧盘号相同，但把 B 的字节喂进 A 必须失败——身份不按旧盘号合并。"""
        ledger = self.make_ledger()
        a, b = self.uids
        for i in range(len(self.blobs[b])):
            try:
                ledger.feed(a, self.blobs[b][i:i + 1])
            except Exception:
                break
            if ledger.tapes[a].receiver.status == "error":
                break
        self.assertEqual(ledger.tapes[a].receiver.status, "error")
        self.assertEqual(ledger.return_seals(a), [])
        self.assertEqual(ledger.claim("计量室", tape_uid=a), [])

    def test_09c_claims_stay_partitioned_by_uid_not_legacy_number(self):
        ledger = self.make_ledger()
        self.feed_all(ledger)
        for uid in self.uids:
            for party in ("计量室", "甲班", "乙班"):
                items = ledger.claim(party, tape_uid=uid)
                self.assertTrue(all(v["tape_uid"] == uid for v in items))
                self.assertTrue(all(v["tape_no"] == "R-2019-017" for v in items))
        # 全量领取时两盘都在，各自凭证只带自己的 uid
        all_items = ledger.claim("计量室")
        self.assertEqual({v["tape_uid"] for v in all_items}, set(self.uids))


class CustodyVoucherTests(CustodyFixture):
    def setUp(self):
        self.ledger = self.make_ledger()
        self.feed_all(self.ledger)

    def test_10_vouchers_claimable_by_both_parties(self):
        party_counts = {}
        for party in ("计量室", "甲班", "乙班"):
            party_counts[party] = len(self.ledger.claim(party))
        self.assertEqual(party_counts["计量室"], 20)
        self.assertEqual(party_counts["甲班"] + party_counts["乙班"], 20)
        for voucher in self.ledger.all_vouchers():
            self.assertTrue(voucher.claimable)
            self.assertTrue(voucher.valid)
            self.assertIn(voucher.party_from, voucher.recipients)
            self.assertIn(voucher.party_to, voucher.recipients)

    def test_11_voucher_points_back_to_weighing_segment(self):
        for voucher in self.ledger.all_vouchers():
            check = verify_voucher_against_ledger(voucher, self.ledger)
            self.assertTrue(check["ok"], msg=check)
            self.assertEqual(check["weight_id"], voucher.weight_id)
            self.assertEqual(check["usage"], voucher.usage)
            file_check = verify_voucher_against_tape(
                voucher, self.tape_paths[voucher.tape_uid]
            )
            self.assertTrue(file_check["ok"], msg=file_check)
            self.assertEqual(file_check["weight_code"], voucher.weight_code)

    def test_12_curve_ref_matches_manifest(self):
        _header, specs = read_manifest(self.tape_paths[self.uids[0]])
        for voucher in self.ledger.vouchers_for_uid(self.uids[0]):
            spec = specs[voucher.seg_id - 1]
            self.assertEqual(voucher.seg_id, spec.seg_id)
            self.assertEqual(voucher.frame_offset, spec.frame_offset)
            self.assertEqual(voucher.points, spec.points)
            self.assertEqual(voucher.crc32, spec.crc32)

    def test_13_return_and_revoke_carry_seals_borrow_does_not(self):
        for voucher in self.ledger.all_vouchers():
            if voucher.action in (ACTION_RETURN, ACTION_REVOKE):
                self.assertIsNotNone(voucher.stamp)
            else:
                self.assertIsNone(voucher.stamp)
        revokes = [v for v in self.ledger.all_vouchers() if v.action == ACTION_REVOKE]
        self.assertEqual(len(revokes), 2)
        for v in revokes:
            self.assertIsNotNone(v.stamp)

    def test_14_settlement_matches_scale_slip(self):
        ok, diffs = self.ledger.matches_slip(self.slip)
        self.assertTrue(ok, msg=diffs)
        settlement = self.ledger.settlement()
        self.assertEqual(settlement["handovers"], 20)
        self.assertEqual(settlement["borrow_count"], 10)
        self.assertEqual(settlement["return_count"], 8)
        self.assertEqual(settlement["revoke_count"], 2)
        self.assertEqual(settlement["net_outstanding_usage"], 0)

    def test_15_claimable_within_180ms_after_last_byte(self):
        ledger = self.make_ledger()
        a = self.uids[0]
        # 停在该盘末字节之前一字节
        last_index = len(self.blobs[a]) - 1
        for i in range(last_index):
            ledger.feed(a, self.blobs[a][i:i + 1])
        self.assertFalse(ledger.tapes[a].finalized)
        start = time.perf_counter()
        ledger.feed(a, self.blobs[a][last_index:])
        self.assertTrue(ledger.tapes[a].finalized)
        ready_at = time.perf_counter()
        # 完成时刻应紧随末字节；领取总额自 complete 起算
        latency = ready_at - ledger.tapes[a].last_feed_at
        self.assertLess(latency, CLAIM_LATENCY_LIMIT_SECONDS,
                        msg=f"凭证可领耗时 {latency * 1000:.1f} ms")
        claims = ledger.claim("计量室", tape_uid=a)
        self.assertEqual(len(claims), len(ledger.tapes[a].transactions))
        for voucher in claims:
            self.assertTrue(voucher["claimable"])
        # 模拟测量：末字节前 1 ms 与完成时刻对比，避免对真实等待过度敏感
        self.assertLess((ready_at - start), 0.05)


class CustodyApiTests(CustodyFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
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
        super().tearDownClass()

    def _new_session(self):
        status, data = http_request(self.base, "POST", "/api/custody/sessions",
                                    {"generate": True})
        self.assertEqual(status, 200, msg=data)
        self.assertEqual(len(data["tapes"]), 2)
        self.assertEqual({t["custody"]["tape_no"] for t in data["tapes"]},
                         {"R-2019-017"})
        return data["sid"]

    def test_16_catalog_lists_two_reels_with_shared_tape_no(self):
        status, data = http_request(self.base, "GET", "/api/custody")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["tapes"]), 2)
        self.assertIsNotNone(data["slip"])
        self.assertEqual(data["latency_limit_ms"], 180)

    def test_17_replay_then_claim_and_verify(self):
        sid = self._new_session()
        status, data = http_request(
            self.base, "POST", f"/api/custody/sessions/{sid}/replay",
            {"mode": "bytes", "step_bytes": 1},
        )
        self.assertEqual(status, 200, msg=data)
        for tape in data["replay"]["tapes"].values():
            self.assertEqual(tape["status"], "complete")
            self.assertLess(tape["latency_ms"],
                            CLAIM_LATENCY_LIMIT_SECONDS * 1000)
        self.assertTrue(data["replay"]["slip_match"]["ok"])
        state = data["state"]
        self.assertEqual(state["settlement"]["handovers"], 20)
        self.assertEqual(state["settlement"]["revoke_count"], 2)

        status, claim = http_request(
            self.base, "POST", f"/api/custody/sessions/{sid}/claim",
            {"party": "甲班"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(claim["count"], 10)
        for voucher in claim["vouchers"]:
            self.assertIn("甲班", voucher["recipients"])
            self.assertTrue(voucher["claimable"])
            self.assertIsNotNone(voucher["curve_ref"]["seg_id"])

        voucher_id = state["vouchers"][0]["voucher_id"]
        status, verify = http_request(
            self.base, "GET", f"/api/custody/sessions/{sid}/{voucher_id}"
        )
        self.assertEqual(status, 200)
        self.assertTrue(verify["ledger_check"]["ok"])
        self.assertTrue(verify["file_check"]["ok"])
        status, curve = http_request(
            self.base, "GET",
            f"/api/custody/sessions/{sid}/{voucher_id}/curve?limit=300",
        )
        self.assertEqual(status, 200)
        self.assertEqual(curve["usage"], curve["settled_usage"])
        self.assertEqual(curve["weight_id"], state["vouchers"][0]["weight_id"])

    def test_18_incomplete_feed_not_claimable_via_api(self):
        sid = self._new_session()
        data = http_request(self.base, "POST", "/api/custody/sessions",
                            {"generate": True})[1]
        tape = data["tapes"][0]
        uid = tape["custody"]["tape_uid"]
        size = tape["size"]
        status, resp = http_request(
            self.base, "POST", f"/api/custody/sessions/{sid}/feed",
            {"tape_uid": uid, "offset": 0, "length": size - 6},
        )
        self.assertEqual(status, 200, msg=resp)
        state = resp["state"]
        row = next(t for t in state["tapes"] if t["uid"] == uid)
        self.assertEqual(row["status"], "running")
        self.assertEqual(state["return_seals"][uid], [])
        status, claim = http_request(
            self.base, "POST", f"/api/custody/sessions/{sid}/claim",
            {"party": "计量室", "tape_uid": uid},
        )
        self.assertEqual(claim["count"], 0)

        status, resp = http_request(
            self.base, "POST", f"/api/custody/sessions/{sid}/feed",
            {"tape_uid": uid, "offset": size - 6, "length": 6},
        )
        state = resp["state"]
        row = next(t for t in state["tapes"] if t["uid"] == uid)
        self.assertEqual(row["status"], "complete")
        self.assertGreater(len(state["return_seals"][uid]), 0)

    def test_19_reduce_gives_each_party_their_vouchers(self):
        sid = self._new_session()
        http_request(self.base, "POST",
                     f"/api/custody/sessions/{sid}/replay", {"mode": "halves"})
        status, data = http_request(
            self.base, "POST", f"/api/custody/sessions/{sid}/reduce", {}
        )
        self.assertEqual(status, 200)
        counts = {p: d["count"] for p, d in data["parties"].items()}
        self.assertEqual(counts["计量室"], 20)
        self.assertEqual(counts["甲班"] + counts["乙班"], 20)
        self.assertTrue(data["slip_match"]["ok"])

    def test_20_static_page_exposes_custody_panel(self):
        status, html = http_request(self.base, "GET", "/")
        self.assertEqual(status, 200)
        text = html.decode("utf-8")
        self.assertIn("检定砝码交接", text)
        self.assertIn("custodyReplayBtn", text)
        status, js = http_request(self.base, "GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn("custodyReplay", js.decode("utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
