"""ทดสอบระบบโดยรวม: ตัวจัดตาราง → บันทึก → ถอดรหัส → สรุปผล → แจ้ง LINE (จำลองทั้งหมด)"""
from __future__ import annotations

import datetime as dt
import json
import threading

import meteor_rx as m


def _join_decode_threads(timeout=30):
    for t in threading.enumerate():
        if t.name.startswith("decode-"):
            t.join(timeout)


def _upcoming_pass(cfg, el=55.0):
    sat = m.find_sat(cfg, "METEOR-M2 3")
    aos = m.utcnow() + dt.timedelta(seconds=5)
    los = aos + dt.timedelta(minutes=3)
    return m.Pass(sat, aos, los, aos + dt.timedelta(minutes=1.5), el)


def test_full_pass_success(app, fake_satdump, line_api):
    cfg = app.cfg()
    p = _upcoming_pass(cfg)
    m.handle_pass(cfg, p)
    _join_decode_threads()

    out = app.dir / "passes" / p.pid
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["success"] is True
    assert summary["pipeline"] == "meteor_m2-x_lrpt"
    assert summary["max_elevation_deg"] == 55.0
    assert not list(out.glob("baseband*")), "ควรลบไฟล์ IQ เมื่อสำเร็จ"

    assert [c[0] for c in fake_satdump.calls()] == ["record", "meteor_m2-x_lrpt"]
    text = line_api.requests[0]["body"]["messages"][0]["text"]
    assert "สำเร็จ" in text and "METEOR-M2 3" in text and "55.0000°" in text


def test_full_pass_fallback_80k(app, fake_satdump, line_api):
    fake_satdump.mode("ok80")
    cfg = app.cfg()
    p = _upcoming_pass(cfg)
    m.handle_pass(cfg, p)
    _join_decode_threads()
    summary = json.loads((app.dir / "passes" / p.pid / "summary.json").read_text(encoding="utf-8"))
    assert summary["success"] and summary["pipeline"] == "meteor_m2-x_lrpt_80k"
    assert len(line_api.requests) == 1


def test_full_pass_failure_keeps_iq(app, fake_satdump, line_api):
    fake_satdump.mode("fail")
    cfg = app.cfg()
    p = _upcoming_pass(cfg)
    m.handle_pass(cfg, p)
    _join_decode_threads()
    out = app.dir / "passes" / p.pid
    assert json.loads((out / "summary.json").read_text(encoding="utf-8"))["success"] is False
    assert list(out.glob("baseband*")), "ควรเก็บไฟล์ IQ ไว้ถอดซ้ำ"
    assert line_api.requests == [], "ค่าเริ่มต้นไม่แจ้งเมื่อไม่สำเร็จ"


def test_short_remaining_pass_skipped(app, fake_satdump):
    cfg = app.cfg()
    sat = m.find_sat(cfg, "METEOR-M2 3")
    now = m.utcnow()
    m.handle_pass(cfg, m.Pass(sat, now, now + dt.timedelta(seconds=30), now, 40.0))
    assert fake_satdump.calls() == []


def test_scheduler_loop_one_pass(app, fake_satdump, line_api, monkeypatch):
    """รัน cmd_run จริง ให้ตัวจัดตารางหยิบรอบถัดไป รับ ถอดรหัส แจ้งเตือน แล้วสั่งหยุด"""
    cfg = app.cfg()
    p = _upcoming_pass(cfg)
    monkeypatch.setattr(m, "predict", lambda c, start=None: [p])

    real_handle = m.handle_pass
    def handle_once(c, pp):
        real_handle(c, pp)
        _join_decode_threads()  # รอถอดรหัสเสร็จก่อน (ถ้าสั่งหยุดระหว่างถอด งานจะถูกยกเลิก)
        m.STOP.set()            # หยุดหลังรับครบหนึ่งรอบ
    monkeypatch.setattr(m, "handle_pass", handle_once)

    m.cmd_run(cfg)
    _join_decode_threads()
    summary = json.loads((app.dir / "passes" / p.pid / "summary.json").read_text(encoding="utf-8"))
    assert summary["success"]
    assert len(line_api.requests) == 1


def test_scheduler_with_real_prediction(app, fake_satdump, line_api, monkeypatch):
    """ใช้การคำนวณรอบจริงจาก TLE ตัวอย่าง แต่เลื่อนเวลาเหมือนถึงรอบแล้ว"""
    cfg = app.cfg()
    cfg["passes"]["lookahead_hours"] = 48
    first = m.predict(cfg)[0]
    shift = first.aos - m.utcnow() - dt.timedelta(seconds=2)

    real_predict = m.predict
    def shifted_predict(c, start=None):
        out = []
        for q in real_predict(c, start=m.utcnow() + shift):
            out.append(m.Pass(q.sat, q.aos - shift, q.los - shift, q.tca - shift, q.max_el))
        return out
    monkeypatch.setattr(m, "predict", shifted_predict)
    monkeypatch.setattr(m, "handle_pass", lambda c, pp: (m.STOP.set(), captured.append(pp)))
    captured = []

    m.cmd_run(cfg)
    assert captured and captured[0].sat["name"] == first.sat["name"]
    assert abs(captured[0].max_el - first.max_el) < 0.5
