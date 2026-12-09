"""计量浏览窗的本地 HTTP 服务（仅标准库）。

两种送带方式：

* ``step`` 会话：服务端持有试带文件，``POST /api/sessions/<id>/step``
  每次读取一个用户选定大小的字节块喂入接收器——天然在字节边界停/续。
* ``push`` 会话：浏览器用 File.slice 把本地试带切成任意大小的块，
  ``POST /api/sessions/<id>/push`` 以原始字节体送入，边界完全由用户决定。

页面静态资源在仓库 ``web/`` 目录；试带默认在仓库 ``tapes/`` 目录。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .curves import decimate_pairs, decode_samples, payload_complete_prefix
from .custody import (
    CustodyService,
    build_custody_tapes,
    load_custody_directory,
    usage_from_payload,
)
from .format import (
    TAPE_SUFFIXES,
    TapeError,
    load_sidecar,
    manifest_from_sidecar,
    read_manifest,
)
from .reader import StreamingReceiver
from .store import SpoolStore

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WEB_DIR = REPO_ROOT / "web"
DEFAULT_TAPES_DIR = Path(os.environ.get("TAPEMETER_TAPES_DIR", REPO_ROOT / "tapes"))

SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
MAX_CHUNK = 16 * 1024 * 1024
MAX_CURVE_LIMIT = 20000


class Session:
    def __init__(
        self,
        sid: str,
        kind: str,
        chunk_size: int,
        *,
        tape_path: Path | None = None,
        expected_manifest=None,
    ) -> None:
        self.id = sid
        self.kind = kind  # "step" | "push"
        self.chunk_size = chunk_size
        self.tape_path = tape_path
        self.lock = threading.Lock()
        self.created = time.time()
        self.log: list[dict] = []
        self.spool = SpoolStore()
        self.receiver = StreamingReceiver(
            spool=self.spool,
            expected_manifest=expected_manifest,
        )
        self.fh = tape_path.open("rb") if tape_path is not None else None

    def append_log(self, events: list[dict]) -> None:
        self.log.extend(events)
        if len(self.log) > 300:
            del self.log[: len(self.log) - 300]

    def reset(self, expected_manifest=None) -> None:
        if self.fh is not None:
            self.fh.close()
            self.fh = self.tape_path.open("rb") if self.tape_path is not None else None
        self.spool.close()
        self.spool = SpoolStore()
        self.receiver = StreamingReceiver(
            spool=self.spool,
            expected_manifest=expected_manifest,
        )
        self.log.clear()

    def close(self) -> None:
        if self.fh is not None:
            self.fh.close()
            self.fh = None
        self.spool.close()


class SessionManager:
    def __init__(self, tape_dir: Path) -> None:
        self.tape_dir = tape_dir
        self._sessions: dict[str, Session] = {}
        self._dict_lock = threading.Lock()

    def create(self, kind: str, chunk_size: int, **kwargs) -> Session:
        sid = secrets.token_hex(8)
        session = Session(sid, kind, chunk_size, **kwargs)
        with self._dict_lock:
            self._sessions[sid] = session
        return session

    def get(self, sid: str) -> Session | None:
        with self._dict_lock:
            return self._sessions.get(sid)

    def delete(self, sid: str) -> bool:
        with self._dict_lock:
            session = self._sessions.pop(sid, None)
        if session is not None:
            session.close()
            return True
        return False

    def close_all(self) -> None:
        with self._dict_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close()

    def list_tapes(self) -> list[dict]:
        tapes = []
        if not self.tape_dir.is_dir():
            return tapes
        for path in sorted(self.tape_dir.iterdir()):
            if not path.is_file() or path.suffix not in TAPE_SUFFIXES:
                continue
            entry: dict = {
                "name": path.name,
                "size": path.stat().st_size,
                "manifest_count": None,
                "segments": [],
                "manifest_error": None,
                "has_sidecar": load_sidecar(path) is not None,
            }
            try:
                _header, specs = read_manifest(path)
                entry["manifest_count"] = len(specs)
                entry["segments"] = [
                    {
                        "seg_id": s.seg_id,
                        "points": s.points,
                        "format_name": s.format_name,
                        "payload_len": s.payload_len,
                    }
                    for s in specs
                ]
            except Exception as exc:  # 列表接口不应因单个坏带失败
                entry["manifest_error"] = str(exc)
            tapes.append(entry)
        return tapes


def create_handler(manager: SessionManager, web_dir: Path,
                   custody: CustodyService | None = None):
    custody = custody or CustodyService(manager.tape_dir)
    class TapemeterHandler(BaseHTTPRequestHandler):
        server_version = "Tapemeter/1.0"

        def log_message(self, fmt: str, *args) -> None:  # 安静一点
            if os.environ.get("TAPEMETER_ACCESS_LOG"):
                super().log_message(fmt, *args)

        # ------------------------------------------------------------ helpers

        def _send_bytes(self, body: bytes, status: int = 200,
                        content_type: str = "application/json; charset=utf-8",
                        extra_headers=None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (extra_headers or []):
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def send_json(self, obj, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(body, status=status)

        def send_error_json(self, status: int, message: str) -> None:
            self.send_json({"error": message}, status=status)

        def read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            if length > 64 * 1024 * 1024:
                raise ValueError("JSON 请求体过大")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8")) if raw else {}

        def read_raw_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return b""
            return self.rfile.read(length)

        def _static(self, rel_path: str, content_type: str) -> bool:
            if rel_path in ("", "/"):
                rel_path = "index.html"
            rel_path = rel_path.lstrip("/")
            target = (web_dir / rel_path).resolve()
            try:
                target.relative_to(web_dir.resolve())
            except ValueError:
                self.send_error_json(403, "路径越界")
                return True
            if not target.is_file():
                return False
            self._send_bytes(target.read_bytes(), content_type=content_type,
                             extra_headers=[("Cache-Control", "no-cache")])
            return True

        def _session_or_404(self, sid: str) -> Session | None:
            session = manager.get(sid)
            if session is None:
                self.send_error_json(404, f"会话不存在或已关闭: {sid}")
                return None
            return session

        def _step_response(self, session: Session, chunk: bytes,
                           *, eof: bool = False) -> None:
            events = session.receiver.feed(chunk) if chunk else []
            session.append_log(events)
            self.send_json({
                "events": events,
                "eof": eof,
                "snapshot": session.receiver.snapshot(),
                "log": session.log[-80:],
            })

        # ------------------------------------------------------------ GET

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_query(parsed.query)

            if path in ("/", "/index.html"):
                self._static("index.html", "text/html; charset=utf-8")
                return
            if path == "/app.js":
                self._static("app.js", "application/javascript; charset=utf-8")
                return
            if path == "/styles.css":
                self._static("styles.css", "text/css; charset=utf-8")
                return
            if path == "/api/health":
                self.send_json({"ok": True, "service": "tapemeter"})
                return
            if path == "/api/tapes":
                self.send_json({"tapes": manager.list_tapes()})
                return

            if path == "/api/custody":
                self.send_json(self._custody_catalog())
                return

            if path.startswith("/tapes/"):
                self._serve_tape_file(path[len("/tapes/"):])
                return

            parts = path.strip("/").split("/")
            if parts[:2] == ["api", "custody"] and len(parts) >= 3:
                self._custody_get(parts[2:], query)
                return
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "sessions":
                sid = parts[2]
                session = self._session_or_404(sid)
                if session is None:
                    return
                with session.lock:
                    self.send_json({
                        "snapshot": session.receiver.snapshot(),
                        "kind": session.kind,
                        "chunk_size": session.chunk_size,
                        "log": session.log[-120:],
                    })
                return

            if len(parts) == 5 and parts[0] == "api" and parts[1] == "sessions" \
                    and parts[3] == "curve":
                self._serve_curve(parts[2], int(parts[4]), query)
                return

            if len(parts) == 4 and parts[0] == "api" and parts[1] == "sessions" \
                    and parts[3] == "partial-curve":
                self._serve_partial_curve(parts[2], query)
                return

            self.send_error_json(404, f"未知路径: {path}")

        def _serve_tape_file(self, name: str) -> None:
            if not SAFE_NAME.match(name) or Path(name).suffix not in TAPE_SUFFIXES:
                self.send_error_json(400, "非法试带文件名")
                return
            target = (manager.tape_dir / name)
            if not target.is_file():
                self.send_error_json(404, f"试带不存在: {name}")
                return
            self._send_bytes(
                target.read_bytes(),
                content_type="application/octet-stream",
                extra_headers=[("Content-Disposition", f'attachment; filename="{name}"')],
            )

        def _serve_curve(self, sid: str, seg_id: int, query: dict) -> None:
            session = self._session_or_404(sid)
            if session is None:
                return
            try:
                limit = min(int(query.get("limit", ["2400"])[0]), MAX_CURVE_LIMIT)
            except ValueError:
                limit = 2400
            with session.lock:
                receiver = session.receiver
                spec = next((s for s in receiver.manifest if s.seg_id == seg_id), None)
                if spec is None:
                    self.send_error_json(404, f"清单中没有段 #{seg_id}")
                    return
                try:
                    payload = receiver.get_completed_payload(seg_id)
                except KeyError:
                    self.send_error_json(409, f"段 #{seg_id} 尚未登记完成")
                    return
                values = decode_samples(payload, spec.sample_format)
                curve = decimate_pairs(values, limit=limit)
                self.send_json({
                    "seg_id": seg_id,
                    "index": spec.seg_id - 1,
                    "points": spec.points,
                    "format_name": spec.format_name,
                    "decoded_points": len(values),
                    "decimated": len(values) > limit,
                    "limit": limit,
                    "curve": curve,
                })

        def _serve_partial_curve(self, sid: str, query: dict) -> None:
            session = self._session_or_404(sid)
            if session is None:
                return
            try:
                limit = min(int(query.get("limit", ["1200"])[0]), MAX_CURVE_LIMIT)
            except ValueError:
                limit = 1200
            with session.lock:
                receiver = session.receiver
                current = receiver.snapshot().get("current")
                if current is None:
                    self.send_json({"seg_id": None, "curve": [], "points_received": 0})
                    return
                raw = payload_complete_prefix(
                    receiver.current_payload_prefix(), current["sample_format"]
                )
                values = decode_samples(raw, current["sample_format"])
                self.send_json({
                    "seg_id": current["seg_id"],
                    "points_total": current["points"],
                    "points_received": len(values),
                    "format_name": current["format_name"],
                    "curve": decimate_pairs(values, limit=limit),
                })

        # ------------------------------------------------------------ POST / DELETE

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                if path == "/api/custody/sessions":
                    self._custody_create()
                    return
                parts = path.strip("/").split("/")
                if parts[:2] == ["api", "custody"]:
                    self._custody_post(parts[2:])
                    return
                if path == "/api/sessions":
                    self._create_session()
                    return
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "sessions":
                    sid, action = parts[2], parts[3]
                    session = self._session_or_404(sid)
                    if session is None:
                        return
                    if action == "step":
                        self._step_action(session)
                    elif action == "push":
                        self._push_action(session)
                    elif action == "reset":
                        self._reset_action(session)
                    elif action == "config":
                        self._config_action(session)
                    else:
                        self.send_error_json(404, f"未知会话动作: {action}")
                    return
                self.send_error_json(404, f"未知路径: {path}")
            except (ValueError, json.JSONDecodeError) as exc:
                self.send_error_json(400, f"请求无效: {exc}")
            except Exception as exc:  # 服务端兜底，不让连接挂死
                self.send_error_json(500, f"服务器内部错误: {exc}")

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "custody" \
                    and parts[2] == "sessions":
                if custody.delete(parts[3]):
                    self.send_json({"ok": True})
                else:
                    self.send_error_json(404, "交接会话不存在")
                return
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "sessions":
                if manager.delete(parts[2]):
                    self.send_json({"ok": True})
                else:
                    self.send_error_json(404, "会话不存在")
                return
            self.send_error_json(404, f"未知路径: {path}")

        # ------------------------------------------------------------ custody

        def _custody_catalog(self) -> dict:
            descriptors, slip = load_custody_directory(manager.tape_dir)
            return {
                "tape_dir": str(manager.tape_dir),
                "tapes": descriptors,
                "slip": slip,
                "latency_limit_ms": 180,
            }

        def _custody_get(self, rest: list[str], query: dict) -> None:
            # /api/custody/sessions/<sid>[/<voucher_id>]
            if len(rest) == 2 and rest[0] == "sessions":
                party = query.get("party", [None])[0]
                try:
                    state = custody.state(rest[1], party=party)
                except KeyError as exc:
                    self.send_error_json(404, str(exc.args[0]))
                    return
                self.send_json(state)
                return
            if len(rest) == 3 and rest[0] == "sessions":
                try:
                    payload = custody.verify(rest[1], rest[2])
                except KeyError as exc:
                    self.send_error_json(404, str(exc.args[0]))
                    return
                self.send_json(payload)
                return
            if len(rest) == 4 and rest[0] == "sessions" and rest[3] == "curve":
                self._custody_curve(rest[1], rest[2], query)
                return
            self.send_error_json(404, "未知交接接口")

        def _custody_curve(self, sid: str, voucher_id: str, query: dict) -> None:
            ledger = custody.get(sid)
            if ledger is None:
                self.send_error_json(404, f"交接会话不存在: {sid}")
                return
            voucher = ledger.vouchers.get(voucher_id)
            if voucher is None:
                self.send_error_json(404, f"凭证不存在: {voucher_id}")
                return
            try:
                limit = min(int(query.get("limit", ["2400"])[0]), MAX_CURVE_LIMIT)
            except ValueError:
                limit = 2400
            tape = ledger.tapes[voucher.tape_uid]
            spec = next(
                s for s in tape.receiver.manifest if s.seg_id == voucher.seg_id
            )
            try:
                payload = tape.receiver.get_completed_payload(voucher.seg_id)
            except KeyError:
                self.send_error_json(409, f"段 #{voucher.seg_id} 尚未登记完成")
                return
            values = decode_samples(payload, spec.sample_format)
            settled = usage_from_payload(payload, spec.sample_format)
            self.send_json({
                "voucher_id": voucher_id,
                "tape_uid": voucher.tape_uid,
                "seg_id": voucher.seg_id,
                "action": voucher.action,
                "action_label": voucher.action_label,
                "weight_id": voucher.weight_id,
                "weight_code": voucher.weight_code,
                "usage": voucher.usage,
                "settled_usage": settled,
                "points": spec.points,
                "frame_offset": spec.frame_offset,
                "crc32": spec.crc32,
                "decimated": len(values) > limit,
                "curve": decimate_pairs(values, limit=limit),
            })

        def _custody_create(self) -> None:
            body = self.read_json_body()
            generate = bool(body.get("generate"))
            if generate:
                stage_dir = tempfile.mkdtemp(prefix="tapemeter-custody-")
                build_custody_tapes(stage_dir)
                descriptors, slip = load_custody_directory(stage_dir)
            else:
                descriptors, slip = load_custody_directory(manager.tape_dir)
            if not descriptors:
                self.send_error_json(
                    404, "未找到带 custody 元数据的称重记录；可请求 generate 现场生成"
                )
                return
            sid = custody.create(descriptors, slip)
            self.send_json({
                "sid": sid,
                "tapes": descriptors,
                "slip": slip,
                "state": custody.state(sid),
            })

        def _custody_post(self, rest: list[str]) -> None:
            if not rest or rest[0] != "sessions":
                self.send_error_json(404, "未知交接接口")
                return
            if len(rest) == 3 and rest[1] != "" and rest[2] == "replay":
                self._custody_replay(rest[1])
                return
            if len(rest) == 3 and rest[2] == "feed":
                self._custody_feed(rest[1])
                return
            if len(rest) == 3 and rest[2] == "claim":
                self._custody_claim(rest[1])
                return
            if len(rest) == 3 and rest[2] == "reduce":
                try:
                    self.send_json(custody.reduce_session(rest[1]))
                except KeyError as exc:
                    self.send_error_json(404, str(exc.args[0]))
                return
            self.send_error_json(404, "未知交接动作")

        def _custody_replay(self, sid: str) -> None:
            body = self.read_json_body()
            try:
                result = custody.replay(
                    sid,
                    mode=body.get("mode", "bytes"),
                    split=float(body.get("split", 0.5)),
                    step_bytes=int(body.get("step_bytes", 1)),
                    pace=body.get("pace", "interleave"),
                )
            except KeyError as exc:
                self.send_error_json(404, str(exc.args[0]))
                return
            self.send_json({
                "replay": result,
                "state": custody.state(sid),
            })

        def _custody_feed(self, sid: str) -> None:
            body = self.read_json_body()
            uid = body.get("tape_uid")
            ledger = custody.get(sid)
            if ledger is None:
                self.send_error_json(404, f"交接会话不存在: {sid}")
                return
            source = ledger.tapes.get(uid)
            if source is None:
                self.send_error_json(404, f"盘身份未登记: {uid}")
                return
            if body.get("data_b64") is not None:
                import base64
                chunk = base64.b64decode(body["data_b64"])
            else:
                if source.path is None:
                    self.send_error_json(404, f"盘没有源文件: {uid}")
                    return
                index = max(0, int(body.get("offset", 0)))
                length = min(int(body.get("length", 1)), MAX_CHUNK)
                with source.path.open("rb") as fh:
                    fh.seek(index)
                    chunk = fh.read(length)
            try:
                ledger.feed(uid, chunk)
            except (TapeError, ValueError, KeyError) as exc:
                self.send_error_json(409, str(exc))
                return
            self.send_json({"state": custody.state(sid)})

        def _custody_claim(self, sid: str) -> None:
            body = self.read_json_body()
            party = body.get("party")
            if not party:
                self.send_error_json(400, "缺少领取方 party")
                return
            try:
                payload = custody.claim(sid, party,
                                        tape_uid=body.get("tape_uid"))
            except KeyError as exc:
                self.send_error_json(404, str(exc.args[0]))
                return
            self.send_json(payload)

        def _create_session(self) -> None:
            body = self.read_json_body()
            chunk_size = int(body.get("chunk_size", 65536))
            chunk_size = max(1, min(chunk_size, MAX_CHUNK))
            tape_name = body.get("tape")
            mode = body.get("mode", "step" if tape_name else "push")

            expected = None
            tape_path = None
            if tape_name:
                if not SAFE_NAME.match(tape_name) or Path(tape_name).suffix not in TAPE_SUFFIXES:
                    self.send_error_json(400, "非法试带名")
                    return
                tape_path = manager.tape_dir / tape_name
                if not tape_path.is_file():
                    self.send_error_json(404, f"试带不存在: {tape_name}")
                    return
                sidecar = load_sidecar(tape_path)
                if sidecar is not None:
                    expected = manifest_from_sidecar(sidecar)
                mode = "step"
            elif mode != "push":
                self.send_error_json(400, "必须指定 tape，或使用 push 模式送入上传块")
                return

            session = manager.create(
                mode, chunk_size, tape_path=tape_path, expected_manifest=expected
            )
            with session.lock:
                self.send_json({
                    "sid": session.id,
                    "kind": session.kind,
                    "chunk_size": session.chunk_size,
                    "tape": tape_name,
                    "snapshot": session.receiver.snapshot(),
                })

        def _step_action(self, session: Session) -> None:
            if session.kind != "step" or session.fh is None:
                self.send_error_json(409, "该会话不是服务端步进模式")
                return
            with session.lock:
                if session.receiver.status == "error":
                    self.send_json({"events": [], "eof": False,
                                    "snapshot": session.receiver.snapshot(),
                                    "log": session.log[-80:]}, status=409)
                    return
                if session.receiver.status == "complete":
                    self.send_json({"events": [], "eof": True,
                                    "snapshot": session.receiver.snapshot(),
                                    "log": session.log[-80:]})
                    return
                chunk = session.fh.read(session.chunk_size)
                if not chunk:
                    self.send_json({"events": [], "eof": True,
                                    "snapshot": session.receiver.snapshot(),
                                    "log": session.log[-80:]})
                    return
                self._step_response(session, chunk)

        def _push_action(self, session: Session) -> None:
            if session.kind != "push":
                self.send_error_json(409, "该会话不是客户端推送模式")
                return
            chunk = self.read_raw_body()
            if not chunk:
                self.send_error_json(400, "推送块为空")
                return
            with session.lock:
                if session.receiver.status == "error":
                    self.send_json({"events": [], "eof": False,
                                    "snapshot": session.receiver.snapshot(),
                                    "log": session.log[-80:]}, status=409)
                    return
                self._step_response(session, chunk)

        def _reset_action(self, session: Session) -> None:
            with session.lock:
                expected = session.receiver.expected_manifest
                session.reset(expected_manifest=expected)
                self.send_json({
                    "ok": True,
                    "snapshot": session.receiver.snapshot(),
                    "log": [],
                })

        def _config_action(self, session: Session) -> None:
            body = self.read_json_body()
            chunk_size = int(body.get("chunk_size", session.chunk_size))
            session.chunk_size = max(1, min(chunk_size, MAX_CHUNK))
            self.send_json({"ok": True, "chunk_size": session.chunk_size})

    return TapemeterHandler


def parse_query(query: str) -> dict[str, list[str]]:
    from urllib.parse import parse_qs
    return parse_qs(query)


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    tape_dir: str | Path | None = None,
    web_dir: str | Path | None = None,
) -> ThreadingHTTPServer:
    tape_dir = Path(tape_dir) if tape_dir else DEFAULT_TAPES_DIR
    web_dir = Path(web_dir) if web_dir else DEFAULT_WEB_DIR
    manager = SessionManager(tape_dir)
    custody_service = CustodyService(tape_dir)
    handler = create_handler(manager, web_dir, custody_service)

    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.tapemeter_manager = manager  # type: ignore[attr-defined]
    httpd.tapemeter_custody = custody_service  # type: ignore[attr-defined]
    httpd.tapemeter_web_dir = web_dir  # type: ignore[attr-defined]
    httpd.tapemeter_tape_dir = tape_dir  # type: ignore[attr-defined]

    import atexit
    atexit.register(manager.close_all)
    return httpd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tapemeter serve")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    parser.add_argument("--tape-dir", default=None)
    parser.add_argument("--open", action="store_true", help="尝试打开浏览器")
    args = parser.parse_args(argv)

    httpd = create_server(args.host, args.port, tape_dir=args.tape_dir)
    url = f"http://{args.host}:{httpd.server_address[1]}/"
    print("=" * 64)
    print("  变长采样段 · 计量浏览窗 (tapemeter)")
    print(f"  浏览窗地址: {url}")
    print(f"  试带目录:   {httpd.tapemeter_tape_dir}")
    print("  Ctrl+C 停止服务")
    print("=" * 64)

    if args.open:
        import webbrowser
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭…")
    finally:
        httpd.tapemeter_manager.close_all()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
