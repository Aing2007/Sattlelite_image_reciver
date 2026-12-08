"""
Fixtures ที่ใช้ร่วมกันในชุดทดสอบ
- app        : โฟลเดอร์โปรแกรมจำลอง + config ที่ชี้ไปยัง SatDump ปลอม
- fake_satdump: สคริปต์แทน satdump จริง ควบคุมผลลัพธ์ด้วย env FAKE_SATDUMP_MODE
- line_api   : ดักการเรียก LINE API ไม่ส่งออกเน็ตจริง
"""
from __future__ import annotations

import io
import json
import os
import shutil
import stat
import sys
import urllib.error
from pathlib import Path

import pytest
import yaml

APP_SRC = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_SRC))
import meteor_rx as m  # noqa: E402

FAKE_SATDUMP = r'''#!/usr/bin/env python3
"""SatDump ปลอม: บันทึกอาร์กิวเมนต์ลง calls.jsonl แล้วจำลองผลลัพธ์"""
import json, os, sys, pathlib
a = sys.argv[1:]
log = pathlib.Path(os.environ["FAKE_SATDUMP_LOG"])
with open(log, "a") as f:
    f.write(json.dumps(a) + "\n")
mode = os.environ.get("FAKE_SATDUMP_MODE", "ok72")

def make_image(folder):
    from PIL import Image
    folder.mkdir(parents=True, exist_ok=True)
    img = Image.frombytes("RGB", (300, 300), os.urandom(300 * 300 * 3))  # ภาพสุ่ม ไฟล์ใหญ่พอผ่านเกณฑ์
    img.save(folder / "msu_mr_rgb_221.png")

if a[0] == "record":
    if mode != "norecord":
        pathlib.Path(a[1] + ".s8").write_bytes(os.urandom(4096))
    sys.exit(0)

pipeline, out = a[0], pathlib.Path(a[3])
if mode == "ok72" and not pipeline.endswith("_80k"):
    make_image(out / "MSU-MR")
elif mode == "ok80" and pipeline.endswith("_80k"):
    make_image(out / "MSU-MR")
elif mode == "crash":
    sys.exit(1)
sys.exit(0)
'''

# TLE ตัวอย่าง (วงโคจร sun-synchronous ใกล้เคียง METEOR) — checksum คำนวณให้ถูกต้อง
def _cs(line: str) -> str:
    s = sum(int(c) if c.isdigit() else (1 if c == "-" else 0) for c in line[:68])
    return line[:68] + str(s % 10)


SAMPLE_TLE = "\n".join([
    "METEOR-M2 3",
    _cs("1 57166U 23091A   26326.50000000  .00000100  00000-0  60000-4 0  9990"),
    _cs("2 57166  98.7000 300.0000 0004000  90.0000 270.0000 14.23900000 70000"),
    "METEOR-M2 4",
    _cs("1 59051U 24039A   26326.50000000  .00000100  00000-0  60000-4 0  9990"),
    _cs("2 59051  98.7000 330.0000 0004000  90.0000 270.0000 14.22000000 50000"),
]) + "\n"


@pytest.fixture
def fake_satdump(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "satdump"
    exe.write_text(FAKE_SATDUMP)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_SATDUMP_LOG", str(calls))
    monkeypatch.setenv("FAKE_SATDUMP_MODE", "ok72")

    class Fake:
        path = exe

        @staticmethod
        def mode(value: str):
            monkeypatch.setenv("FAKE_SATDUMP_MODE", value)

        @staticmethod
        def calls() -> list[list[str]]:
            if not calls.exists():
                return []
            return [json.loads(l) for l in calls.read_text().splitlines()]

    return Fake


@pytest.fixture
def app(tmp_path, monkeypatch, fake_satdump):
    """สร้างโฟลเดอร์โปรแกรมจำลองใน tmp แล้วชี้ตัวแปรของโมดูลไปที่นั่น"""
    base = tmp_path / "app"
    data = base / "data"
    data.mkdir(parents=True)
    (data / "tle.txt").write_text(SAMPLE_TLE)

    monkeypatch.setattr(m, "BASE_DIR", base)
    monkeypatch.setattr(m, "DATA_DIR", data)
    monkeypatch.setattr(m, "TLE_FILE", data / "tle.txt")
    monkeypatch.setattr(m, "LOG_FILE", data / "meteor-rx.log")
    monkeypatch.setattr(m.time, "sleep", lambda s: None)  # ไม่ต้องรอจริงตอน retry
    m.STOP.clear()
    m.setup_logging()

    cfg = yaml.safe_load((APP_SRC / "config.yaml").read_text(encoding="utf-8"))
    cfg["satdump"]["binary"] = str(fake_satdump.path)
    cfg["storage"]["min_free_gb"] = 0
    cfg["line"]["channel_access_token"] = "TEST_TOKEN"
    cfg["line"]["to"] = "U0123456789abcdef"
    cfg_path = base / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    class App:
        dir = base
        config_path = cfg_path

        @staticmethod
        def cfg() -> dict:
            return m.load_config(cfg_path)

    yield App
    m.STOP.set()   # ให้เธรดที่ค้างอยู่หยุด
    m.STOP.clear()


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def line_api(monkeypatch):
    """ดักทุกการเรียก urlopen: บันทึก request และตอบตามที่กำหนด"""
    class Line:
        requests: list[dict] = []
        responses: list[int] = []   # รหัส HTTP ที่จะตอบตามลำดับ ว่าง = 200

    Line.requests = []
    Line.responses = []

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode()) if req.data else None
        Line.requests.append({"url": req.full_url, "headers": dict(req.header_items()), "body": body})
        code = Line.responses.pop(0) if Line.responses else 200
        if code != 200:
            raise urllib.error.HTTPError(req.full_url, code, "err", {}, io.BytesIO(b'{"message":"test"}'))
        return _Resp(b"{}")

    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    return Line
