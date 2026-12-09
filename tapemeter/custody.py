"""检定砝码交接（借出 / 归还 / 撤销）与凭证。

计量员把现场称重记录写成两盘 STAPETP1 试带，每一盘由若干“称重段”组成。
称重段承载一次交接的现场读数：帧头 ``flags`` 的高 4 位记录动作
（借出 / 归还 / 撤销），低 12 位记录砝码编号；该段载荷的最后一个采样值
即本次用量（克）。于是凭证只需指回 (盘身份, 段号) 就能从带内原始字节
重新核实砝码编号与用量。

两盘可以使用同一个旧盘号（物理盘标签被重复使用），但每盘另有持久身份
``tape_uid``。凭证、脉络与结存一律按 ``tape_uid`` 归档，因此旧盘号相同、
后半段错时到达也不会把两盘的交割串在一起。

凭证发放规则：

* 某段的载荷 CRC 与帧尾 CRC 通过后，先登记“已核实”的凭证；
* 只有整盘收齐（末字节与 ``tape_len`` 对齐）后才把该盘凭证补成“完整”，
  交接双方可领取；归还 / 撤销凭证的有效印（``stamp``）也只在此刻落印；
* 盘未完整时，归还凭证始终 ``valid=False`` 且没有印章——不会留下有效归还印。
"""

from __future__ import annotations

import array
import hashlib
import json
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .format import (
    FMT_INT16,
    SegmentSpec,
    TapeError,
    load_sidecar,
    manifest_from_sidecar,
    read_manifest,
)
from .reader import StreamingReceiver
from .tapes import write_tape

ACTION_BORROW = "borrow"
ACTION_RETURN = "return"
ACTION_REVOKE = "revoke"

ACTION_CODES = {ACTION_BORROW: 1, ACTION_RETURN: 2, ACTION_REVOKE: 3}
ACTION_NAMES = {code: name for name, code in ACTION_CODES.items()}
ACTION_LABELS = {"borrow": "借出", "return": "归还", "revoke": "撤销"}

WEIGHT_MASK = 0x0FFF
ACTION_SHIFT = 12

CLAIM_LATENCY_LIMIT_SECONDS = 0.180

# 现场交接双方（凭证两联分别交给双方）。
ISSUER = "计量室"
TEAMS = ("甲班", "乙班")


# --------------------------------------------------------------------------- codec


def pack_flags(weight_id: int, action: str) -> int:
    if not 0 <= weight_id <= WEIGHT_MASK:
        raise ValueError(f"砝码编号 {weight_id} 超出 12 位范围")
    if action not in ACTION_CODES:
        raise ValueError(f"未知交接动作: {action}")
    return (ACTION_CODES[action] << ACTION_SHIFT) | (weight_id & WEIGHT_MASK)


def unpack_flags(flags: int) -> tuple[int, str]:
    code = (flags >> ACTION_SHIFT) & 0x0F
    action = ACTION_NAMES.get(code)
    if action is None:
        raise TapeError(f"称重段标志位含未知动作码 {code}")
    return flags & WEIGHT_MASK, action


def weight_code(weight_id: int) -> str:
    return f"W-{weight_id:04d}"


def usage_from_payload(payload: bytes, sample_format: int = FMT_INT16) -> int:
    """用量 = 称重段稳定后的最后一个采样值（克）。"""
    if sample_format != FMT_INT16:
        raise TapeError("称重段只支持 int16 采样")
    if not payload:
        return 0
    value = array.array("h")
    value.frombytes(payload[-2:])
    if sys.byteorder != "little":
        value.byteswap()
    return int(value[0])


def _weighing_payload(points: int, usage: int, weight_id: int) -> bytes:
    """生成一段“上秤—稳定”的读数曲线，最后一个采样恰为用量。

    前半段带轻微过冲，后半段稳定在 ``usage``；确定性且末值可精确核实。
    """
    if points <= 0:
        return b""
    if not -32768 <= usage <= 32767:
        raise ValueError(f"用量 {usage} 超出 int16 范围")
    settle = max(1, points // 2)
    values = array.array("h")
    for k in range(points):
        if k == points - 1:
            value = usage
        elif k < settle:
            ramp = usage * (k + 1) / settle
            overshoot = usage * 0.04 * ((k % 7) - 3) / 3.0
            value = round(ramp + overshoot)
        else:
            # 稳定段：围绕用量做逐点收敛的小抖动，末点强制等于用量。
            value = usage
        values.append(max(-32768, min(32767, int(value))))
    return values.tobytes()


# --------------------------------------------------------------------------- plan


@dataclass(frozen=True)
class Handover:
    """一次交接的权威台账条目（生成器与“现场秤签”共用）。"""

    global_id: int
    tape_uid: str
    seg_id: int
    action: str
    weight_id: int
    usage: int
    party_from: str
    party_to: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "global_id": self.global_id,
            "tape_uid": self.tape_uid,
            "seg_id": self.seg_id,
            "action": self.action,
            "action_label": ACTION_LABELS[self.action],
            "weight_id": self.weight_id,
            "weight_code": weight_code(self.weight_id),
            "usage": self.usage,
            "party_from": self.party_from,
            "party_to": self.party_to,
        }


@dataclass
class CustodyTape:
    uid: str
    tape_no: str
    station: str
    slip_no: str
    path: Path | None
    transactions: list[Handover]
    receiver: StreamingReceiver
    finalized: bool = False
    finalized_at: float | None = None
    errored: bool = False
    error: str | None = None
    vouchers: list[str] = field(default_factory=list)
    last_feed_at: float | None = None

    def txn_by_seg(self, seg_id: int) -> Handover | None:
        return next((t for t in self.transactions if t.seg_id == seg_id), None)


@dataclass
class Voucher:
    """一张交接凭证。两联分别给 ``party_from`` 与 ``party_to``。"""

    voucher_id: str
    tape_uid: str
    tape_no: str
    station: str
    slip_no: str
    global_id: int
    seg_id: int
    action: str
    weight_id: int
    usage: int
    party_from: str
    party_to: str
    frame_offset: int
    points: int
    crc32: int
    verified: bool = False
    complete: bool = False
    valid: bool = False
    stamp: str | None = None
    claimable: bool = False

    @property
    def recipients(self) -> tuple[str, str]:
        return (self.party_from, self.party_to)

    @property
    def action_label(self) -> str:
        return ACTION_LABELS[self.action]

    @property
    def weight_code(self) -> str:
        return weight_code(self.weight_id)

    @property
    def curve_ref(self) -> dict[str, Any]:
        return {"tape_uid": self.tape_uid, "seg_id": self.seg_id}

    def to_dict(self, *, party: str | None = None) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "tape_uid": self.tape_uid,
            "tape_no": self.tape_no,
            "station": self.station,
            "slip_no": self.slip_no,
            "global_id": self.global_id,
            "seg_id": self.seg_id,
            "action": self.action,
            "action_label": ACTION_LABELS[self.action],
            "weight_id": self.weight_id,
            "weight_code": weight_code(self.weight_id),
            "usage": self.usage,
            "party_from": self.party_from,
            "party_to": self.party_to,
            "recipients": list(self.recipients),
            "frame_offset": self.frame_offset,
            "points": self.points,
            "crc32": self.crc32,
            "verified": self.verified,
            "complete": self.complete,
            "valid": self.valid,
            "stamp": self.stamp,
            "claimable": self.claimable,
            "claimable_by": list(self.recipients) if self.claimable else [],
            "claimed_by": party,
            "curve_ref": self.curve_ref,
        }


# --------------------------------------------------------------------------- demo plan

DEMO_TAPE_NO = "R-2019-017"   # 两盘共用的旧盘号
DEMO_STATION = "B1 电子秤"
DEMO_SLIP_NO = "C-2026-1208-07"

# 十个砝码各自的用量（克），借出、归还、撤销都按此读数。
_DEMO_USAGE = {
    1001: 200,
    1002: 500,
    1003: 1000,
    1004: 250,
    1005: 750,
    1006: 1500,
    1007: 300,
    1008: 800,
    1009: 1200,
    1010: 600,
}

# 20 次交接，含 2 次撤销；A/B 两盘交替（全局序号 1..20）。
# 借出 10 / 归还 8 / 撤销 2；结存 = 0，与现场秤签一致。
_DEMO_EVENTS: list[tuple[str, str, int, int]] = [
    # (tape_side, action, weight_id, global_id)
    ("A", ACTION_BORROW, 1001, 1),
    ("B", ACTION_BORROW, 1002, 2),
    ("A", ACTION_BORROW, 1003, 3),
    ("B", ACTION_BORROW, 1004, 4),
    ("A", ACTION_BORROW, 1005, 5),
    ("B", ACTION_BORROW, 1006, 6),
    ("A", ACTION_BORROW, 1007, 7),
    ("B", ACTION_BORROW, 1008, 8),
    ("A", ACTION_BORROW, 1009, 9),
    ("B", ACTION_BORROW, 1010, 10),
    ("A", ACTION_RETURN, 1001, 11),
    ("B", ACTION_RETURN, 1002, 12),
    ("A", ACTION_RETURN, 1003, 13),
    ("B", ACTION_RETURN, 1004, 14),
    ("A", ACTION_RETURN, 1005, 15),
    ("B", ACTION_RETURN, 1006, 16),
    ("A", ACTION_RETURN, 1007, 17),
    ("B", ACTION_RETURN, 1008, 18),
    ("A", ACTION_REVOKE, 1009, 19),
    ("B", ACTION_REVOKE, 1010, 20),
]


def _team_for(weight_id: int) -> str:
    return TEAMS[(weight_id - 1001) % 2]


def _parties(action: str, weight_id: int) -> tuple[str, str]:
    team = _team_for(weight_id)
    if action == ACTION_BORROW:
        return ISSUER, team
    if action == ACTION_RETURN:
        return team, ISSUER
    return ISSUER, team  # 撤销：由计量室撤销该班的领用


def demo_handovers() -> list[Handover]:
    """按盘分组之前的一次完整交接计划。"""
    items: list[Handover] = []
    seg_counters = {"A": 0, "B": 0}
    for side, action, weight_id, global_id in _DEMO_EVENTS:
        seg_counters[side] += 1
        party_from, party_to = _parties(action, weight_id)
        items.append(Handover(
            global_id=global_id,
            tape_uid=f"reel-{side}-0713",
            seg_id=seg_counters[side],
            action=action,
            weight_id=weight_id,
            usage=_DEMO_USAGE[weight_id],
            party_from=party_from,
            party_to=party_to,
        ))
    return items


def _tape_points(global_id: int) -> int:
    return 48 + (global_id % 7) * 8


def build_custody_tapes(directory: str | Path) -> dict[str, Any]:
    """生成两盘共用旧盘号的称重记录与现场秤签，返回盘描述。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)

    handovers = demo_handovers()
    tapes: list[dict[str, Any]] = []
    for side in ("A", "B"):
        side_handovers = [h for h in handovers if h.tape_uid == f"reel-{side}-0713"]
        uid = f"reel-{side}-0713"
        plan = []
        for h in side_handovers:
            points = _tape_points(h.global_id)
            usage = h.usage
            weight_id = h.weight_id
            fn = lambda _seg, pts, _u=usage, _w=weight_id: _weighing_payload(
                pts, _u, _w
            )
            plan.append((points, FMT_INT16, fn, pack_flags(weight_id, h.action)))
        custody = {
            "version": 1,
            "tape_uid": uid,
            "tape_no": DEMO_TAPE_NO,
            "station": DEMO_STATION,
            "slip_no": DEMO_SLIP_NO,
            "transactions": [
                {
                    "seg_id": h.seg_id,
                    "global_id": h.global_id,
                    "action": h.action,
                    "weight_id": h.weight_id,
                    "usage": h.usage,
                    "party_from": h.party_from,
                    "party_to": h.party_to,
                }
                for h in side_handovers
            ],
        }
        path = directory / f"custody_reel_{side.lower()}.tape"
        _p, size, specs = write_tape(
            path, plan, sidecar_extra={"custody": custody}
        )
        tapes.append({
            "uid": uid,
            "tape_no": DEMO_TAPE_NO,
            "station": DEMO_STATION,
            "slip_no": DEMO_SLIP_NO,
            "side": side,
            "path": str(path),
            "size": size,
            "segments": len(specs),
            "transactions": [h.to_dict() for h in side_handovers],
        })

    slip = build_scale_slip(handovers, tapes)
    slip_path = directory / "custody_scale_slip.json"
    slip_path.write_text(json.dumps(slip, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    return {
        "tape_no": DEMO_TAPE_NO,
        "station": DEMO_STATION,
        "slip_no": DEMO_SLIP_NO,
        "tapes": tapes,
        "slip": slip,
        "slip_path": str(slip_path),
        "handovers": [h.to_dict() for h in handovers],
    }


def build_scale_slip(handovers: Iterable[Handover],
                     tapes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """现场秤签：独立于凭证台账的权威合计。"""
    items = list(handovers)
    counts = {ACTION_BORROW: 0, ACTION_RETURN: 0, ACTION_REVOKE: 0}
    totals = {ACTION_BORROW: 0, ACTION_RETURN: 0, ACTION_REVOKE: 0}
    by_weight: dict[int, dict[str, int]] = {}
    for h in items:
        counts[h.action] += 1
        totals[h.action] += h.usage
        entry = by_weight.setdefault(h.weight_id, {
            "weight_id": h.weight_id,
            "weight_code": weight_code(h.weight_id),
            "borrowed": 0, "returned": 0, "revoked": 0, "outstanding": 0,
        })
        key = {"borrow": "borrowed", "return": "returned", "revoke": "revoked"}[h.action]
        entry[key] += h.usage
    for entry in by_weight.values():
        entry["outstanding"] = (
            entry["borrowed"] - entry["returned"] - entry["revoked"]
        )
    return {
        "format": "custody-scale-slip",
        "version": 1,
        "station": DEMO_STATION if not tapes else tapes[0]["station"],
        "slip_no": DEMO_SLIP_NO if not tapes else tapes[0]["slip_no"],
        "tape_no": DEMO_TAPE_NO if not tapes else tapes[0]["tape_no"],
        "handovers": len(items),
        "borrow_count": counts[ACTION_BORROW],
        "return_count": counts[ACTION_RETURN],
        "revoke_count": counts[ACTION_REVOKE],
        "borrowed_usage": totals[ACTION_BORROW],
        "returned_usage": totals[ACTION_RETURN],
        "revoked_usage": totals[ACTION_REVOKE],
        "net_outstanding_usage": (
            totals[ACTION_BORROW] - totals[ACTION_RETURN] - totals[ACTION_REVOKE]
        ),
        "by_weight": sorted(by_weight.values(), key=lambda e: e["weight_id"]),
        "transactions": [h.to_dict() for h in items],
    }


# --------------------------------------------------------------------------- ledger


class CustodyLedger:
    """按 ``tape_uid`` 归档两盘称重记录，发放并结算交接凭证。"""

    def __init__(self) -> None:
        self.tapes: dict[str, CustodyTape] = {}
        self.vouchers: dict[str, Voucher] = {}
        self.voucher_order: list[str] = []
        self._stamp_salt = "custody-stamp-v1"

    # ---------------------------------------------------------------- loading

    def load_tape(
        self,
        descriptor: dict[str, Any],
        *,
        expected_manifest: list[SegmentSpec] | None = None,
        receiver: StreamingReceiver | None = None,
    ) -> CustodyTape:
        custody = descriptor.get("custody")
        if custody is None:
            if descriptor.get("path"):
                sidecar = load_sidecar(descriptor["path"])
                if sidecar:
                    custody = sidecar.get("custody")
            if custody is None:
                raise TapeError("盘描述缺少 custody 元数据")
        if expected_manifest is None and descriptor.get("path"):
            sidecar = load_sidecar(descriptor["path"])
            if sidecar is not None:
                expected_manifest = manifest_from_sidecar(sidecar)
        txn_map = {int(t["seg_id"]): t for t in custody["transactions"]}
        transactions = [
            Handover(
                global_id=int(t["global_id"]),
                tape_uid=custody["tape_uid"],
                seg_id=int(t["seg_id"]),
                action=t["action"],
                weight_id=int(t["weight_id"]),
                usage=int(t["usage"]),
                party_from=t["party_from"],
                party_to=t["party_to"],
            )
            for t in sorted(txn_map.values(), key=lambda t: int(t["seg_id"]))
        ]
        if receiver is None:
            receiver = StreamingReceiver(
                keep_payload=True, expected_manifest=expected_manifest
            )
        tape = CustodyTape(
            uid=custody["tape_uid"],
            tape_no=custody["tape_no"],
            station=custody.get("station", ""),
            slip_no=custody.get("slip_no", ""),
            path=Path(descriptor["path"]) if descriptor.get("path") else None,
            transactions=transactions,
            receiver=receiver,
        )
        self.tapes[tape.uid] = tape
        return tape

    def tape(self, uid: str) -> CustodyTape:
        try:
            return self.tapes[uid]
        except KeyError:
            raise KeyError(f"未登记的盘身份: {uid}") from None

    # ---------------------------------------------------------------- feeding

    def feed(self, uid: str, data: bytes | bytearray | memoryview) -> list[dict]:
        tape = self.tape(uid)
        tape.last_feed_at = time.perf_counter()
        events = tape.receiver.feed(data)
        for event in events:
            if event["type"] == "segment_complete":
                self._ingest_segment(tape, event)
            elif event["type"] == "error":
                tape.errored = True
                tape.error = event.get("message")
                self._revoke_seals(tape)
        if tape.receiver.status == "complete" and not tape.finalized:
            self._finalize_tape(tape)
        elif tape.receiver.status == "error":
            tape.errored = True
            tape.error = tape.receiver.error
            self._revoke_seals(tape)
        return events

    def feed_path(self, uid: str, chunk_size: int = 4096) -> list[dict]:
        tape = self.tape(uid)
        if tape.path is None:
            raise TapeError(f"盘 {uid} 没有可读取的文件")
        events: list[dict] = []
        with tape.path.open("rb") as fh:
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                events.extend(self.feed(uid, chunk))
                if tape.receiver.status != "running":
                    break
        return events

    # ---------------------------------------------------------------- vouchers

    def _ingest_segment(self, tape: CustodyTape, event: dict) -> None:
        seg_id = int(event["seg_id"])
        txn = tape.txn_by_seg(seg_id)
        if txn is None:
            return
        spec = next(
            s for s in tape.receiver.manifest if s.seg_id == seg_id
        )
        weight_id, action = unpack_flags(spec.flags)
        payload = tape.receiver.get_completed_payload(seg_id)
        usage = usage_from_payload(payload, spec.sample_format)
        if action != txn.action:
            raise TapeError(
                f"盘 {tape.uid} 段 #{seg_id} 带内动作 {action} 与台账 "
                f"{txn.action} 不符"
            )
        if weight_id != txn.weight_id:
            raise TapeError(
                f"盘 {tape.uid} 段 #{seg_id} 砝码编号 {weight_id} 与台账 "
                f"{txn.weight_id} 不符"
            )
        if usage != txn.usage:
            raise TapeError(
                f"盘 {tape.uid} 段 #{seg_id} 用量 {usage} 与台账 {txn.usage} 不符"
            )
        voucher = self._new_voucher(tape, txn, spec, usage)
        voucher.verified = True
        tape.vouchers.append(voucher.voucher_id)

    def _new_voucher(self, tape: CustodyTape, txn: Handover,
                     spec: SegmentSpec, usage: int) -> Voucher:
        digest = hashlib.sha256(
            f"{tape.uid}|{txn.seg_id}|{txn.action}|{txn.weight_id}|{usage}".encode()
        ).hexdigest()[:16]
        voucher = Voucher(
            voucher_id=digest,
            tape_uid=tape.uid,
            tape_no=tape.tape_no,
            station=tape.station,
            slip_no=tape.slip_no,
            global_id=txn.global_id,
            seg_id=txn.seg_id,
            action=txn.action,
            weight_id=txn.weight_id,
            usage=usage,
            party_from=txn.party_from,
            party_to=txn.party_to,
            frame_offset=spec.frame_offset,
            points=spec.points,
            crc32=spec.crc32,
        )
        if voucher.voucher_id in self.vouchers:
            return self.vouchers[voucher.voucher_id]
        self.vouchers[voucher.voucher_id] = voucher
        self.voucher_order.append(voucher.voucher_id)
        return voucher

    def _finalize_tape(self, tape: CustodyTape) -> None:
        tape.finalized = True
        tape.finalized_at = time.perf_counter()
        for voucher_id in tape.vouchers:
            voucher = self.vouchers[voucher_id]
            if not voucher.verified:
                continue
            voucher.complete = True
            voucher.claimable = True
            voucher.valid = True
            if voucher.action in (ACTION_RETURN, ACTION_REVOKE):
                voucher.stamp = self._seal(voucher)
            else:
                voucher.stamp = None

    def _revoke_seals(self, tape: CustodyTape) -> None:
        """盘出错/未完整：任何归还印都不得保持有效。"""
        for voucher_id in tape.vouchers:
            voucher = self.vouchers[voucher_id]
            if voucher.action in (ACTION_RETURN, ACTION_REVOKE):
                voucher.valid = False
                voucher.stamp = None
            voucher.complete = False
            voucher.claimable = False

    def _seal(self, voucher: Voucher) -> str:
        raw = (
            f"{self._stamp_salt}|{voucher.tape_uid}|{voucher.seg_id}|"
            f"{voucher.action}|{voucher.weight_id}|{voucher.usage}|"
            f"{voucher.slip_no}"
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:20]

    # ---------------------------------------------------------------- queries

    def all_vouchers(self) -> list[Voucher]:
        return [self.vouchers[vid] for vid in self.voucher_order]

    def vouchers_for_uid(self, uid: str, *, claimable_only: bool = False) -> list[Voucher]:
        items = [v for v in self.all_vouchers() if v.tape_uid == uid]
        if claimable_only:
            items = [v for v in items if v.claimable]
        return items

    def vouchers_for_tape_no(self, tape_no: str) -> list[Voucher]:
        """旧盘号可能对应多盘；仅供审计，不用于交割归属。"""
        return [v for v in self.all_vouchers() if v.tape_no == tape_no]

    def claim(self, party: str, *, tape_uid: str | None = None) -> list[dict]:
        """交接双方领取凭证；只发完整凭证。"""
        out: list[dict] = []
        for voucher in self.all_vouchers():
            if not voucher.claimable:
                continue
            if tape_uid is not None and voucher.tape_uid != tape_uid:
                continue
            if party not in voucher.recipients:
                continue
            out.append(voucher.to_dict(party=party))
        return out

    def return_seals(self, uid: str) -> list[dict]:
        """该盘当前有效的归还/撤销印。未完整盘应为空。"""
        return [
            {"voucher_id": v.voucher_id, "seg_id": v.seg_id, "stamp": v.stamp}
            for v in self.vouchers_for_uid(uid)
            if v.action in (ACTION_RETURN, ACTION_REVOKE) and v.valid and v.stamp
        ]

    def settlement(self) -> dict[str, Any]:
        """由凭证台账结算，与现场秤签的字段同构。"""
        vouchers = [v for v in self.all_vouchers() if v.complete]
        counts = {ACTION_BORROW: 0, ACTION_RETURN: 0, ACTION_REVOKE: 0}
        totals = {ACTION_BORROW: 0, ACTION_RETURN: 0, ACTION_REVOKE: 0}
        by_weight: dict[int, dict[str, Any]] = {}
        for v in vouchers:
            counts[v.action] += 1
            totals[v.action] += v.usage
            entry = by_weight.setdefault(v.weight_id, {
                "weight_id": v.weight_id,
                "weight_code": weight_code(v.weight_id),
                "borrowed": 0, "returned": 0, "revoked": 0, "outstanding": 0,
            })
            key = {"borrow": "borrowed", "return": "returned",
                   "revoke": "revoked"}[v.action]
            entry[key] += v.usage
        for entry in by_weight.values():
            entry["outstanding"] = (
                entry["borrowed"] - entry["returned"] - entry["revoked"]
            )
        return {
            "handovers": len(vouchers),
            "borrow_count": counts[ACTION_BORROW],
            "return_count": counts[ACTION_RETURN],
            "revoke_count": counts[ACTION_REVOKE],
            "borrowed_usage": totals[ACTION_BORROW],
            "returned_usage": totals[ACTION_RETURN],
            "revoked_usage": totals[ACTION_REVOKE],
            "net_outstanding_usage": (
                totals[ACTION_BORROW] - totals[ACTION_RETURN] - totals[ACTION_REVOKE]
            ),
            "by_weight": sorted(by_weight.values(), key=lambda e: e["weight_id"]),
        }

    def matches_slip(self, slip: dict[str, Any]) -> tuple[bool, list[str]]:
        """逐字段对照现场秤签，返回 (一致?, 差异列表)。"""
        mine = self.settlement()
        fields = (
            "handovers", "borrow_count", "return_count", "revoke_count",
            "borrowed_usage", "returned_usage", "revoked_usage",
            "net_outstanding_usage",
        )
        diffs = [
            f"{name}: 台账 {mine[name]} vs 秤签 {slip[name]}"
            for name in fields if mine[name] != slip.get(name)
        ]
        slip_by_weight = {e["weight_id"]: e for e in slip.get("by_weight", [])}
        for entry in mine["by_weight"]:
            other = slip_by_weight.get(entry["weight_id"])
            if other is None:
                diffs.append(f"秤签缺少砝码 {weight_code(entry['weight_id'])}")
                continue
            for key in ("borrowed", "returned", "revoked", "outstanding"):
                if entry[key] != other.get(key):
                    diffs.append(
                        f"{entry['weight_code']} {key}: 台账 {entry[key]} "
                        f"vs 秤签 {other.get(key)}"
                    )
        return (not diffs), diffs

    def summary(self) -> dict[str, Any]:
        return {
            "tapes": [
                {
                    "uid": t.uid,
                    "tape_no": t.tape_no,
                    "station": t.station,
                    "slip_no": t.slip_no,
                    "status": t.receiver.status,
                    "segments": len(t.receiver.manifest),
                    "completed": len(t.receiver.completed),
                    "finalized": t.finalized,
                    "errored": t.errored,
                    "error": t.error,
                    "vouchers": len(t.vouchers),
                }
                for t in self.tapes.values()
            ],
            "vouchers": [v.to_dict() for v in self.all_vouchers()],
            "settlement": self.settlement(),
            "return_seals": {
                t.uid: self.return_seals(t.uid) for t in self.tapes.values()
            },
        }


# --------------------------------------------------------------------------- replay


def replay_bytes(ledger: CustodyLedger, blobs: dict[str, bytes],
                 *, order: Iterable[str] | None = None) -> dict[str, int]:
    """把每盘拆成单字节、按轮转顺序交错送入各自的接收器。

    “计数头拆成单字节”即最严格的字节边界：每盘一次只推进 1 字节；两盘
    交错只影响相对到达时刻，不改变每盘内部的字节顺序。
    """
    uids = list(order or blobs.keys())
    for uid in uids:
        if uid not in ledger.tapes:
            raise KeyError(f"未登记的盘身份: {uid}")
    feeds = {uid: 0 for uid in uids}
    max_len = max((len(blobs[uid]) for uid in uids), default=0)
    for i in range(max_len):
        for uid in uids:
            data = blobs[uid]
            if i < len(data):
                ledger.feed(uid, data[i:i + 1])
                feeds[uid] += 1
    return feeds


def replay_halves(ledger: CustodyLedger, blobs: dict[str, bytes],
                  *, split: float = 0.5,
                  order: Iterable[str] | None = None) -> dict[str, int]:
    """前半段两盘交错、单字节推进；后半段错时到达（按盘序逐盘补齐）。

    后半段故意不交错，模拟某一盘的后半段晚到；归属仍按 ``tape_uid`` 判定。
    """
    uids = list(order or blobs.keys())
    cuts = {uid: int(len(blobs[uid]) * split) for uid in uids}
    feeds = {uid: 0 for uid in uids}
    for i in range(max(cuts.values(), default=0)):
        for uid in uids:
            if i < cuts[uid]:
                ledger.feed(uid, blobs[uid][i:i + 1])
                feeds[uid] += 1
    for uid in uids:
        for i in range(cuts[uid], len(blobs[uid])):
            ledger.feed(uid, blobs[uid][i:i + 1])
            feeds[uid] += 1
    return feeds


def replay_interleaved(descriptors: list[dict[str, Any]],
                       *, mode: str = "bytes",
                       split: float = 0.5) -> CustodyLedger:
    """加载并回放两盘（默认逐字节交错），返回完成后的台账。"""
    ledger = CustodyLedger()
    blobs: dict[str, bytes] = {}
    order: list[str] = []
    for descriptor in descriptors:
        tape = ledger.load_tape(descriptor)
        blobs[tape.uid] = Path(descriptor["path"]).read_bytes()
        order.append(tape.uid)
    if mode == "halves":
        replay_halves(ledger, blobs, split=split, order=order)
    elif mode == "bytes":
        replay_bytes(ledger, blobs, order=order)
    else:
        raise ValueError(f"未知回放模式: {mode}")
    return ledger


# --------------------------------------------------------------------------- verify


def verify_voucher_against_tape(voucher: Voucher,
                                tape_path: str | Path) -> dict[str, Any]:
    """从原始带字节重新核实凭证所指称重段的砝码编号与用量。"""
    from .format import (
        FRAME_HEADER_SIZE,
        FRAME_HEADER_STRUCT,
        FRAME_TRAILER_SIZE,
        FRAME_TRAILER_STRUCT,
        crc32,
    )

    _header, specs = read_manifest(tape_path)
    if not 1 <= voucher.seg_id <= len(specs):
        return {"ok": False, "reason": f"段号 {voucher.seg_id} 超出清单"}
    spec = specs[voucher.seg_id - 1]
    with open(tape_path, "rb") as fh:
        fh.seek(spec.frame_offset)
        raw = fh.read(FRAME_HEADER_SIZE + spec.payload_len + FRAME_TRAILER_SIZE)
    if len(raw) < FRAME_HEADER_SIZE + spec.payload_len + FRAME_TRAILER_SIZE:
        return {"ok": False, "reason": "帧不完整"}
    seg_id, points, fmt, flags, payload_len, payload_crc = (
        FRAME_HEADER_STRUCT.unpack_from(raw, 0)
    )
    payload = raw[FRAME_HEADER_SIZE:FRAME_HEADER_SIZE + payload_len]
    (frame_crc,) = FRAME_TRAILER_STRUCT.unpack_from(
        raw, FRAME_HEADER_SIZE + payload_len
    )
    checks = {
        "seg_id": seg_id == spec.seg_id == voucher.seg_id,
        "points": points == spec.points == voucher.points,
        "flags": flags == spec.flags,
        "payload_len": payload_len == spec.payload_len,
        "payload_crc": crc32(payload) == spec.crc32 == payload_crc,
        "frame_crc": crc32(payload, crc32(raw[:FRAME_HEADER_SIZE])) == frame_crc,
    }
    weight_id, action = unpack_flags(flags)
    usage = usage_from_payload(payload, fmt)
    checks["weight_id"] = weight_id == voucher.weight_id
    checks["action"] = action == voucher.action
    checks["usage"] = usage == voucher.usage
    checks["offset"] = spec.frame_offset == voucher.frame_offset
    ok = all(checks.values())
    return {
        "ok": ok,
        "checks": checks,
        "weight_id": weight_id,
        "weight_code": weight_code(weight_id),
        "action": action,
        "usage": usage,
        "points": points,
        "crc32": crc32(payload),
        "frame_offset": spec.frame_offset,
    }


def load_custody_directory(directory: str | Path) -> tuple[list[dict[str, Any]],
                                                          dict[str, Any] | None]:
    """扫描目录内带 ``custody`` 元数据的试带及现场秤签。

    返回 (盘描述列表, 秤签 dict 或 None)。盘描述按 ``tape_uid`` 排序。
    """
    directory = Path(directory)
    descriptors: list[dict[str, Any]] = []
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            if path.suffix not in (".tape", ".stape"):
                continue
            sidecar = load_sidecar(path)
            custody = sidecar.get("custody") if sidecar else None
            if not custody:
                continue
            descriptors.append({
                "path": str(path),
                "size": path.stat().st_size,
                "segments": sidecar.get("manifest_count"),
                "custody": custody,
            })
    slip: dict[str, Any] | None = None
    slip_path = directory / "custody_scale_slip.json"
    if slip_path.is_file():
        slip = json.loads(slip_path.read_text(encoding="utf-8"))
    descriptors.sort(key=lambda d: d["custody"]["tape_uid"])
    return descriptors, slip


def descriptor_from_sidecar(path: str | Path) -> dict[str, Any] | None:
    sidecar = load_sidecar(path)
    custody = sidecar.get("custody") if sidecar else None
    if not custody:
        return None
    return {
        "path": str(path),
        "size": Path(path).stat().st_size,
        "segments": sidecar.get("manifest_count"),
        "custody": custody,
    }


def verify_voucher_against_ledger(voucher: Voucher,
                                  ledger: CustodyLedger) -> dict[str, Any]:
    """用接收器已核验的帧（内存/ spool 载荷）复核凭证所指称重段。"""
    tape = ledger.tape(voucher.tape_uid)
    spec = next(
        (s for s in tape.receiver.manifest if s.seg_id == voucher.seg_id), None
    )
    if spec is None:
        return {"ok": False, "reason": f"盘 {voucher.tape_uid} 清单无段 #{voucher.seg_id}"}
    try:
        payload = tape.receiver.get_completed_payload(voucher.seg_id)
    except KeyError:
        return {"ok": False, "reason": f"段 #{voucher.seg_id} 尚未登记完成"}
    weight_id, action = unpack_flags(spec.flags)
    usage = usage_from_payload(payload, spec.sample_format)
    checks = {
        "seg_id": spec.seg_id == voucher.seg_id,
        "points": spec.points == voucher.points,
        "action": action == voucher.action,
        "weight_id": weight_id == voucher.weight_id,
        "usage": usage == voucher.usage,
        "offset": spec.frame_offset == voucher.frame_offset,
        "crc32": spec.crc32 == voucher.crc32,
    }
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "tape_uid": voucher.tape_uid,
        "seg_id": voucher.seg_id,
        "weight_id": weight_id,
        "weight_code": weight_code(weight_id),
        "action": action,
        "usage": usage,
        "points": spec.points,
        "crc32": spec.crc32,
        "frame_offset": spec.frame_offset,
    }


def vouchers_available_within(ledger: CustodyLedger, uid: str,
                              last_feed_at: float,
                              party: str | None = None) -> dict[str, Any]:
    """末字节送入后，完整凭证是否在 180 毫秒内可领。"""
    tape = ledger.tape(uid)
    if tape.finalized_at is None:
        return {"available": False, "latency_ms": None,
                "vouchers": []}
    latency = tape.finalized_at - last_feed_at
    claim_party = party or ISSUER
    items = ledger.claim(claim_party, tape_uid=uid)
    return {
        "available": bool(items),
        "latency_ms": round(latency * 1000, 3),
        "limit_ms": CLAIM_LATENCY_LIMIT_SECONDS * 1000,
        "within_limit": latency <= CLAIM_LATENCY_LIMIT_SECONDS,
        "vouchers": items,
    }


# --------------------------------------------------------------------------- service


class CustodyService:
    """把 ``CustodyLedger`` 包装成可在多个 HTTP 会话间共享的交接台。

    一个会话 = 现场的两盘称重记录。会话可以：

    * ``replay``：服务端按选定节拍把两盘逐字节交错回放（默认每步 1 字节、
      两盘轮转），便于直观看到两盘同刻到达；
    * ``feed``：外部按 ``tape_uid`` 精确送入任意块，块边界即到达边界；
    * 随时查询凭证、领取、点回曲线与复核。

    同一旧盘号可以对应多个 ``tape_uid``；所有归属、结存与印章都按
    ``tape_uid`` 结算，绝不按旧盘号合并。
    """

    def __init__(self, tape_dir: str | Path | None = None) -> None:
        self.tape_dir = Path(tape_dir) if tape_dir else None
        self._ledgers: dict[str, CustodyLedger] = {}
        self._descriptors: dict[str, list[dict[str, Any]]] = {}
        self._slips: dict[str, dict[str, Any] | None] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- sessions

    def create(self, descriptors: list[dict[str, Any]],
               slip: dict[str, Any] | None = None) -> str:
        sid = secrets.token_hex(8)
        ledger = self._build_ledger(descriptors, slip)
        with self._lock:
            self._ledgers[sid] = ledger
            self._descriptors[sid] = descriptors
            self._slips[sid] = slip
        return sid

    def _build_ledger(self, descriptors: list[dict[str, Any]],
                      slip: dict[str, Any] | None) -> CustodyLedger:
        ledger = CustodyLedger()
        for descriptor in descriptors:
            ledger.load_tape(descriptor)
        ledger.slip = slip  # type: ignore[attr-defined]
        return ledger

    def reset(self, sid: str) -> CustodyLedger:
        """回到送带前的空台账，便于反复回放。"""
        with self._lock:
            descriptors = self._descriptors[sid]
            slip = self._slips[sid]
            ledger = self._build_ledger(descriptors, slip)
            self._ledgers[sid] = ledger
            return ledger

    def get(self, sid: str) -> CustodyLedger | None:
        with self._lock:
            return self._ledgers.get(sid)

    def delete(self, sid: str) -> bool:
        with self._lock:
            existing = self._ledgers.pop(sid, None)
            self._descriptors.pop(sid, None)
            self._slips.pop(sid, None)
            return existing is not None

    # ---------------------------------------------------------------- replay

    def replay(self, sid: str, *, mode: str = "bytes",
               split: float = 0.5,
               step_bytes: int = 1,
               pace: str = "interleave") -> dict[str, Any]:
        """把两盘按 ``tape_uid`` 交错回放；返回每盘送入字节数与末字节时刻。"""
        ledger = self.reset(sid)
        blobs: dict[str, bytes] = {}
        order: list[str] = []
        for tape in ledger.tapes.values():
            if tape.path is None:
                raise TapeError(f"盘 {tape.uid} 没有可回放的源文件")
            blobs[tape.uid] = tape.path.read_bytes()
            order.append(tape.uid)
        step = max(1, int(step_bytes))
        last: dict[str, float | None] = {uid: None for uid in order}

        def push(uid: str, index: int) -> int:
            data = blobs[uid]
            end = min(len(data), index + step)
            if end <= index:
                return index
            ledger.feed(uid, data[index:end])  # feed() 记下本次到达时刻
            last[uid] = ledger.tapes[uid].last_feed_at
            return end

        if mode == "bytes":
            cursor = {uid: 0 for uid in order}
            total = max(len(b) for b in blobs.values())
            for i in range(0, total, step):
                for uid in order:
                    if cursor[uid] < len(blobs[uid]):
                        cursor[uid] = push(uid, cursor[uid])
                if pace == "tick":
                    time.sleep(0)
        elif mode == "halves":
            cuts = {uid: int(len(blobs[uid]) * split) for uid in order}
            cursor = {uid: 0 for uid in order}
            for i in range(0, max(cuts.values(), default=0), step):
                for uid in order:
                    if cursor[uid] < cuts[uid]:
                        cursor[uid] = push(uid, cursor[uid])
            # 后半段按盘序逐盘补齐（错时到达）：先 A 后半、再 B 后半。
            for uid in order:
                while cursor[uid] < len(blobs[uid]):
                    cursor[uid] = push(uid, cursor[uid])
        else:
            raise ValueError(f"未知回放模式: {mode}")

        result: dict[str, Any] = {"tapes": {}}
        for uid in order:
            tape = ledger.tapes[uid]
            tape.last_feed_at = last[uid]
            result["tapes"][uid] = {
                "tape_uid": uid,
                "bytes": len(blobs[uid]),
                "status": tape.receiver.status,
                "finalized": tape.finalized,
                "latency_ms": (
                    round((tape.finalized_at - last[uid]) * 1000, 3)
                    if tape.finalized_at and last[uid] else None
                ),
                "vouchers": len(tape.vouchers),
            }
        result["order"] = order
        result["slip_match"] = self.slip_match(ledger)
        return result

    def slip_match(self, ledger: CustodyLedger) -> dict[str, Any] | None:
        slip = getattr(ledger, "slip", None)
        if slip is None:
            return None
        ok, diffs = ledger.matches_slip(slip)
        return {"ok": ok, "diffs": diffs}

    def _require(self, sid: str) -> CustodyLedger:
        ledger = self.get(sid)
        if ledger is None:
            raise KeyError(f"交接会话不存在: {sid}")
        return ledger

    # ---------------------------------------------------------------- queries

    def state(self, sid: str,
              *, party: str | None = None) -> dict[str, Any]:
        ledger = self._require(sid)
        snap = ledger.summary()
        snap["slip_match"] = self.slip_match(ledger)
        snap["claims"] = (
            ledger.claim(party) if party else []
        )
        snap["parties"] = sorted({
            p for v in ledger.all_vouchers() for p in v.recipients
        })
        return snap

    def claim(self, sid: str, party: str,
              *, tape_uid: str | None = None) -> dict[str, Any]:
        ledger = self._require(sid)
        items = ledger.claim(party, tape_uid=tape_uid)
        return {"party": party, "count": len(items), "vouchers": items}

    def verify(self, sid: str, voucher_id: str) -> dict[str, Any]:
        ledger = self._require(sid)
        voucher = ledger.vouchers.get(voucher_id)
        if voucher is None:
            raise KeyError(f"凭证不存在: {voucher_id}")
        ledger_check = verify_voucher_against_ledger(voucher, ledger)
        file_check = None
        tape = ledger.tapes[voucher.tape_uid]
        if tape.path is not None and tape.path.is_file():
            file_check = verify_voucher_against_tape(voucher, tape.path)
        return {
            "voucher": voucher.to_dict(),
            "ledger_check": ledger_check,
            "file_check": file_check,
        }

    def reduce_session(self, sid: str) -> dict[str, Any]:
        """按两个交接方分别发放一次，返回两方各自可领的凭证清单。"""
        ledger = self._require(sid)
        parties = sorted({p for v in ledger.all_vouchers() for p in v.recipients})
        return {
            "parties": {
                party: {"count": len(ledger.claim(party)),
                        "vouchers": ledger.claim(party)}
                for party in parties
            },
            "slip_match": self.slip_match(ledger),
        }
