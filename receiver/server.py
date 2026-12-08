#!/usr/bin/env python3
"""
ตัวรับข้อมูลภาพดาวเทียมจาก Raspberry Pi (meteor-rx) — รันบนเครื่องวิเคราะห์ข้อมูล
ใช้แค่ Python 3.9+ ไม่ต้องติดตั้งไลบรารีเพิ่ม (รันได้ทั้ง macOS / Linux / Windows)

  python3 server.py --token "รหัสลับเดียวกับใน config.yaml ของ Pi" --port 8000 --data ./received
  python3 server.py ... --on-complete "python3 analyze.py {dir}"   # สั่งวิเคราะห์ทันทีเมื่อรับครบ

API (ทุกคำขอต้องมี header  Authorization: Bearer <token>)
  GET  /api/v1/health                             → {"ok": true, "auth": true}
  POST /api/v1/passes                             body = JSON ข้อมูลรอบ (ต้องมี "pass_id")
  PUT  /api/v1/passes/<pass_id>/files/<path>      body = ไฟล์, header X-Content-SHA256 = sha256 (hex)
  POST /api/v1/passes/<pass_id>/complete          แจ้งว่าส่งครบ → เขียน COMPLETE และเรียก --on-complete

ผลลัพธ์:  <data>/<pass_id>/metadata.json, <data>/<pass_id>/<ไฟล์ตามโครงสร้างเดิม>, <data>/<pass_id>/COMPLETE
ส่งซ้ำได้: ไฟล์เดิมจะถูกเขียนทับด้วยข้อมูลที่ตรวจ sha256 แล้วเท่านั้น
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import shlex
import subprocess
import tempfile
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PASS_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_.\-/ ()]{1,300}$")
MAX_JSON = 2_000_000
MAX_FILE = 4_000_000_000
log = logging.getLogger("receiver")


def safe_name(name: str) -> str | None:
    """ชื่อไฟล์ย่อย ห้ามออกนอกโฟลเดอร์ของรอบ"""
    if not NAME_RE.match(name) or name.startswith("/") or "\\" in name:
        return None
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return name


class Handler(BaseHTTPRequestHandler):
    server_version = "meteor-receiver/1.0"
    token: str = ""
    data_dir: Path = Path("received")
    on_complete: str = ""

    # ------------------------------------------------ ตัวช่วย
    def _reply(self, code: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self) -> bool:
        got = self.headers.get("Authorization", "")
        ok = bool(self.token) and hmac.compare_digest(got.encode(), f"Bearer {self.token}".encode())
        if not ok:
            self._reply(401, {"ok": False, "error": "unauthorized"})
        return ok

    def _length(self, limit: int) -> int | None:
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._reply(411, {"ok": False, "error": "Content-Length required"})
            return None
        if n < 0 or n > limit:
            self._reply(413, {"ok": False, "error": "too large"})
            return None
        return n

    def _route(self) -> list[str]:
        path = urllib.parse.urlparse(self.path).path
        if not path.startswith("/api/v1/"):
            return []
        return [urllib.parse.unquote(p) for p in path[len("/api/v1/"):].split("/", 3)]

    def log_message(self, fmt, *args):  # noqa: D401
        log.info("%s %s", self.address_string(), fmt % args)

    # ------------------------------------------------ เส้นทาง
    def do_GET(self):  # noqa: N802
        if self._route() == ["health"]:
            if self._authorized():
                self._reply(200, {"ok": True, "auth": True})
            return
        self._reply(404, {"ok": False, "error": "not found"})

    def do_POST(self):  # noqa: N802
        r = self._route()
        if not self._authorized():
            return
        if r == ["passes"]:
            n = self._length(MAX_JSON)
            if n is None:
                return
            try:
                meta = json.loads(self.rfile.read(n))
                pid = meta["pass_id"]
            except (ValueError, KeyError, TypeError):
                return self._reply(400, {"ok": False, "error": "invalid JSON or missing pass_id"})
            if not PASS_ID_RE.match(str(pid)):
                return self._reply(400, {"ok": False, "error": "invalid pass_id"})
            d = self.data_dir / pid
            d.mkdir(parents=True, exist_ok=True)
            (d / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            (d / "COMPLETE").unlink(missing_ok=True)                    # รับรอบนี้ใหม่ → รอ complete อีกครั้ง
            log.info("รับข้อมูลรอบ %s (%d ไฟล์ที่จะตามมา)", pid, len(meta.get("files", [])))
            return self._reply(200, {"ok": True})
        if len(r) == 3 and r[0] == "passes" and r[2] == "complete":
            pid = r[1]
            d = self.data_dir / pid
            if not PASS_ID_RE.match(pid) or not (d / "metadata.json").exists():
                return self._reply(404, {"ok": False, "error": "unknown pass"})
            n = self._length(MAX_JSON)
            if n:
                self.rfile.read(n)
            meta = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
            missing = [f["name"] for f in meta.get("files", []) if not (d / f["name"]).is_file()]
            if missing:
                return self._reply(409, {"ok": False, "error": "files missing", "missing": missing[:20]})
            (d / "COMPLETE").write_text(datetime.now(timezone.utc).isoformat())
            log.info("รอบ %s ครบแล้ว → %s", pid, d)
            if self.on_complete:
                cmd = self.on_complete.replace("{dir}", shlex.quote(str(d.resolve())))
                subprocess.Popen(cmd, shell=True)                          # รันแบบไม่รอ
            return self._reply(200, {"ok": True})
        self._reply(404, {"ok": False, "error": "not found"})

    def do_PUT(self):  # noqa: N802
        r = self._route()
        if not (len(r) == 4 and r[0] == "passes" and r[2] == "files"):
            return self._reply(404, {"ok": False, "error": "not found"})
        if not self._authorized():
            return
        pid, name = r[1], safe_name(r[3])
        if not PASS_ID_RE.match(pid) or name is None:
            return self._reply(400, {"ok": False, "error": "invalid pass_id or file name"})
        want = (self.headers.get("X-Content-SHA256") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", want):
            return self._reply(400, {"ok": False, "error": "X-Content-SHA256 required"})
        n = self._length(MAX_FILE)
        if n is None:
            return
        dest = self.data_dir / pid / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256()
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".upload-")
        try:
            with os.fdopen(fd, "wb") as out:
                left = n
                while left:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        raise ConnectionError("connection closed early")
                    h.update(chunk)
                    out.write(chunk)
                    left -= len(chunk)
            if h.hexdigest() != want:
                os.unlink(tmp)
                return self._reply(422, {"ok": False, "error": "sha256 mismatch"})
            os.replace(tmp, dest)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        self._reply(200, {"ok": True, "size": n})


def make_server(host: str, port: int, token: str, data_dir: Path, on_complete: str = "") -> ThreadingHTTPServer:
    handler = type("H", (Handler,), {"token": token, "data_dir": data_dir, "on_complete": on_complete})
    data_dir.mkdir(parents=True, exist_ok=True)
    return ThreadingHTTPServer((host, port), handler)


def main() -> None:
    ap = argparse.ArgumentParser(description="รับภาพดาวเทียมจาก meteor-rx")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--token", default=os.environ.get("METEOR_RECEIVER_TOKEN", ""),
                    help="รหัสลับ (หรือตั้ง env METEOR_RECEIVER_TOKEN)")
    ap.add_argument("--data", default="received", help="โฟลเดอร์เก็บข้อมูล")
    ap.add_argument("--on-complete", default="", help='คำสั่งที่รันเมื่อรับครบ เช่น "python3 analyze.py {dir}"')
    args = ap.parse_args()
    if len(args.token) < 16:
        raise SystemExit("ต้องกำหนด --token อย่างน้อย 16 ตัวอักษร (สร้างได้ด้วย: python3 -c \"import secrets;print(secrets.token_urlsafe(32))\")")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    srv = make_server(args.host, args.port, args.token, Path(args.data), args.on_complete)
    log.info("รอรับข้อมูลที่ http://%s:%d  เก็บใน %s", args.host, args.port, Path(args.data).resolve())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
