"""ทดสอบแต่ละส่วนแยกกัน (ไม่ต้องมี SDR / อินเทอร์เน็ต / LINE จริง)"""
from __future__ import annotations

import datetime as dt
import os
import time
from pathlib import Path

import pytest
import yaml

import meteor_rx as m
from conftest import SAMPLE_TLE


def make_pass(cfg, name="METEOR-M2 3", start_min=0.0, dur_min=10.0, el=45.0):
    sat = m.find_sat(cfg, name)
    aos = m.utcnow() + dt.timedelta(minutes=start_min)
    los = aos + dt.timedelta(minutes=dur_min)
    return m.Pass(sat, aos, los, aos + (los - aos) / 2, el)


# ---------------------------------------------------------------- 1. config
class TestConfig:
    def test_load_ok(self, app):
        cfg = app.cfg()
        assert cfg["station"]["latitude"] == pytest.approx(13.7563)
        assert len(m.enabled_sats(cfg)) == 2

    def test_bad_coordinate_rejected(self, app):
        cfg = yaml.safe_load(app.config_path.read_text(encoding="utf-8"))
        cfg["station"]["latitude"] = 123.0
        app.config_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
        with pytest.raises(SystemExit):
            app.cfg()

    def test_disabled_satellite_skipped(self, app):
        cfg = app.cfg()
        cfg["satellites"][1]["enabled"] = False
        assert [s["name"] for s in m.enabled_sats(cfg)] == ["METEOR-M2 3"]

    def test_find_sat_case_insensitive(self, app):
        assert m.find_sat(app.cfg(), "meteor-m2 4")["norad_id"] == 59051
        with pytest.raises(SystemExit):
            m.find_sat(app.cfg(), "NOAA 19")


# ---------------------------------------------------------------- 2. TLE
class TestTle:
    def test_fresh_cache_not_downloaded(self, app, monkeypatch):
        monkeypatch.setattr(m, "http_get", lambda url: pytest.fail("ไม่ควรดาวน์โหลด"))
        assert m.update_tle(app.cfg()) == m.TLE_FILE

    def test_download_writes_file(self, app, monkeypatch):
        lines = SAMPLE_TLE.splitlines()
        by_id = {"57166": "\n".join(lines[0:3]), "59051": "\n".join(lines[3:6])}
        urls = []

        def fake_get(url):
            urls.append(url)
            return next(v for k, v in by_id.items() if k in url)

        monkeypatch.setattr(m, "http_get", fake_get)
        m.TLE_FILE.unlink()
        m.update_tle(app.cfg(), force=True)
        assert len(urls) == 2 and "CATNR=57166" in urls[0]
        assert set(m.load_tle(m.load.timescale())) == {57166, 59051}

    def test_network_down_uses_old_file(self, app, monkeypatch):
        def boom(url):
            raise OSError("no network")
        monkeypatch.setattr(m, "http_get", boom)
        assert m.update_tle(app.cfg(), force=True) == m.TLE_FILE
        assert m.TLE_FILE.read_text() == SAMPLE_TLE

    def test_network_down_no_file_raises(self, app, monkeypatch):
        monkeypatch.setattr(m, "http_get", lambda url: (_ for _ in ()).throw(OSError()))
        m.TLE_FILE.unlink()
        with pytest.raises(RuntimeError):
            m.update_tle(app.cfg(), force=True)


# ---------------------------------------------------------------- 3. คำนวณรอบ
class TestPredict:
    def test_passes_valid(self, app):
        cfg = app.cfg()
        cfg["passes"]["lookahead_hours"] = 48
        passes = m.predict(cfg)
        assert passes, "ควรมีรอบผ่านอย่างน้อย 1 รอบใน 48 ชม."
        for p in passes:
            assert p.aos < p.tca < p.los
            assert p.max_el >= cfg["passes"]["min_max_elevation"]
            assert 3 <= (p.los - p.aos).total_seconds() / 60 <= 20  # รอบ LEO ยาวราว 5–15 นาที
        assert passes == sorted(passes, key=lambda x: x.aos)

    def test_higher_threshold_fewer_passes(self, app):
        cfg = app.cfg()
        cfg["passes"]["lookahead_hours"] = 48
        n_low = len(m.predict(cfg))
        cfg["passes"]["min_max_elevation"] = 60
        assert len(m.predict(cfg)) <= n_low

    def test_choose_overlap_keeps_higher(self, app):
        cfg = app.cfg()
        a = make_pass(cfg, "METEOR-M2 3", 0, 10, el=30)
        b = make_pass(cfg, "METEOR-M2 4", 5, 10, el=70)   # ทับกับ a
        c = make_pass(cfg, "METEOR-M2 3", 60, 10, el=40)  # ไม่ทับ
        chosen = m.choose_passes([c, a, b], gap_s=60)
        assert [(p.sat["name"], p.max_el) for p in chosen] == [("METEOR-M2 4", 70), ("METEOR-M2 3", 40)]

    def test_choose_gap_respected(self, app):
        cfg = app.cfg()
        a = make_pass(cfg, start_min=0, dur_min=10, el=50)
        b = make_pass(cfg, start_min=10.5, dur_min=10, el=40)  # ห่าง 30 วิ < gap 60 วิ
        assert len(m.choose_passes([a, b], gap_s=60)) == 1


# ---------------------------------------------------------------- 4. บันทึก
class TestRecord:
    def test_record_command(self, app, fake_satdump, tmp_path):
        cfg = app.cfg()
        bb = m.record(cfg, m.find_sat(cfg, "METEOR-M2 3"), tmp_path / "p", 30)
        assert bb is not None and bb.suffix == ".s8"
        cmd = fake_satdump.calls()[0]
        assert cmd[0] == "record"
        assert cmd[cmd.index("--frequency") + 1] == "137900000"
        assert cmd[cmd.index("--samplerate") + 1] == "1024000"
        assert cmd[cmd.index("--timeout") + 1] == "30"
        assert "--bias" not in cmd

    def test_bias_and_extra_args(self, app, fake_satdump, tmp_path):
        cfg = app.cfg()
        cfg["sdr"]["bias_tee"] = True
        cfg["sdr"]["extra_record_args"] = ["--ppm_correction", 1]
        m.record(cfg, m.find_sat(cfg, "METEOR-M2 3"), tmp_path / "p", 30)
        cmd = fake_satdump.calls()[0]
        assert "--bias" in cmd and cmd[-2:] == ["--ppm_correction", "1"]

    def test_not_enough_disk(self, app, fake_satdump, tmp_path, monkeypatch):
        monkeypatch.setattr(m, "free_gb", lambda p: 0.5)
        cfg = app.cfg()
        cfg["storage"]["min_free_gb"] = 3
        assert m.record(cfg, m.find_sat(cfg, "METEOR-M2 3"), tmp_path / "p", 600) is None
        assert fake_satdump.calls() == []

    def test_no_output_file(self, app, fake_satdump, tmp_path):
        fake_satdump.mode("norecord")
        cfg = app.cfg()
        assert m.record(cfg, m.find_sat(cfg, "METEOR-M2 3"), tmp_path / "p", 30) is None


# ---------------------------------------------------------------- 5. ถอดรหัส
class TestDecode:
    def _bb(self, tmp_path):
        d = tmp_path / "p"
        d.mkdir()
        f = d / "baseband.s8"
        f.write_bytes(os.urandom(1024))
        return f

    def test_primary_pipeline_success(self, app, fake_satdump, tmp_path):
        bb = self._bb(tmp_path)
        cfg = app.cfg()
        pipe, _, imgs = m.decode(cfg, m.find_sat(cfg, "METEOR-M2 3"), bb, bb.parent)
        assert pipe == "meteor_m2-x_lrpt" and len(imgs) == 1
        assert len(fake_satdump.calls()) == 1   # ไม่ต้องลอง 80k

    def test_fallback_80k(self, app, fake_satdump, tmp_path):
        fake_satdump.mode("ok80")
        bb = self._bb(tmp_path)
        cfg = app.cfg()
        pipe, _, imgs = m.decode(cfg, m.find_sat(cfg, "METEOR-M2 3"), bb, bb.parent)
        assert pipe == "meteor_m2-x_lrpt_80k" and imgs
        assert [c[0] for c in fake_satdump.calls()] == ["meteor_m2-x_lrpt", "meteor_m2-x_lrpt_80k"]
        assert "--dc_block" in fake_satdump.calls()[0]

    @pytest.mark.parametrize("mode", ["fail", "crash"])
    def test_all_fail(self, app, fake_satdump, tmp_path, mode):
        fake_satdump.mode(mode)
        bb = self._bb(tmp_path)
        cfg = app.cfg()
        assert m.decode(cfg, m.find_sat(cfg, "METEOR-M2 3"), bb, bb.parent) == (None, None, [])

    def test_small_images_ignored(self, tmp_path):
        (tmp_path / "tiny.png").write_bytes(b"x" * 100)
        (tmp_path / "big.png").write_bytes(b"x" * 60000)
        assert [p.name for p in m.find_images(tmp_path, 50000)] == ["big.png"]

    def test_pick_composite_first(self, tmp_path):
        imgs = [tmp_path / "msu_mr_ch1.png", tmp_path / "msu_mr_rgb_221.png"]
        assert m.pick_best_image(imgs).name == "msu_mr_rgb_221.png"
        assert m.pick_best_image([tmp_path / "a.png"]).name == "a.png"


# ---------------------------------------------------------------- 6. LINE
class TestLine:
    MSG = [{"type": "text", "text": "ทดสอบ"}]

    def test_push_payload(self, app, line_api):
        assert m.line_send(app.cfg(), self.MSG)
        r = line_api.requests[0]
        assert r["url"].endswith("/v2/bot/message/push")
        assert r["headers"]["Authorization"] == "Bearer TEST_TOKEN"
        assert r["body"] == {"to": "U0123456789abcdef", "messages": self.MSG}

    def test_broadcast_payload(self, app, line_api):
        cfg = app.cfg()
        cfg["line"]["mode"] = "broadcast"
        assert m.line_send(cfg, self.MSG)
        assert line_api.requests[0]["url"].endswith("/broadcast")
        assert "to" not in line_api.requests[0]["body"]

    def test_max_five_messages(self, app, line_api):
        m.line_send(app.cfg(), self.MSG * 8)
        assert len(line_api.requests[0]["body"]["messages"]) == 5

    @pytest.mark.parametrize("field", ["channel_access_token", "to"])
    def test_placeholder_not_sent(self, app, line_api, field):
        cfg = app.cfg()
        cfg["line"][field] = "ใส่_xxx"
        assert not m.line_send(cfg, self.MSG)
        assert line_api.requests == []

    def test_disabled(self, app, line_api):
        cfg = app.cfg()
        cfg["line"]["enabled"] = False
        assert not m.line_send(cfg, self.MSG) and line_api.requests == []

    def test_401_no_retry(self, app, line_api):
        line_api.responses = [401]
        assert not m.line_send(app.cfg(), self.MSG)
        assert len(line_api.requests) == 1

    def test_500_retry_then_ok(self, app, line_api):
        line_api.responses = [500, 429, 200]
        assert m.line_send(app.cfg(), self.MSG)
        assert len(line_api.requests) == 3

    def test_publish_image(self, app, tmp_path):
        from PIL import Image
        src = tmp_path / "img.png"
        Image.new("RGB", (3000, 1500), (10, 80, 200)).save(src)
        cfg = app.cfg()
        cfg["line"]["public_base_url"] = "https://example.com/img/"
        msg = m.publish_image(cfg, src, "pid1")
        assert msg == {"type": "image",
                       "originalContentUrl": "https://example.com/img/pid1.jpg",
                       "previewImageUrl": "https://example.com/img/pid1_preview.jpg"}
        full = app.dir / "public" / "pid1.jpg"
        prev = app.dir / "public" / "pid1_preview.jpg"
        assert max(Image.open(full).size) <= 2048 and full.stat().st_size < 10_000_000
        assert max(Image.open(prev).size) <= 480 and prev.stat().st_size < 1_000_000

    def test_publish_image_requires_https(self, app, tmp_path):
        cfg = app.cfg()
        cfg["line"]["public_base_url"] = "http://insecure.local"
        assert m.publish_image(cfg, tmp_path / "x.png", "p") is None

    def test_notify_failure_respects_flag(self, app, line_api, tmp_path):
        cfg = app.cfg()
        p = make_pass(cfg)
        m.notify(cfg, p, False, None, [], tmp_path)
        assert line_api.requests == []
        cfg["line"]["notify_on_failure"] = True
        m.notify(cfg, p, False, None, [], tmp_path)
        assert "ไม่สำเร็จ" in line_api.requests[0]["body"]["messages"][0]["text"]


# ---------------------------------------------------------------- 7. จัดการพื้นที่
class TestCleanup:
    def _age(self, path: Path, days: float):
        t = time.time() - days * 86400
        os.utime(path, (t, t))

    def test_old_baseband_and_old_pass_removed(self, app):
        cfg = app.cfg()
        root = app.dir / "passes"
        recent, failed, ancient = root / "recent", root / "failed", root / "ancient"
        for d in (recent, failed, ancient):
            d.mkdir(parents=True)
            (d / "baseband.s8").write_bytes(b"x")
            (d / "summary.json").write_text("{}")
        self._age(failed, 5)     # > keep_failed_baseband_days (3)
        self._age(ancient, 40)   # > keep_passes_days (30)
        m.cleanup(cfg)
        assert (recent / "baseband.s8").exists()
        assert not (failed / "baseband.s8").exists() and (failed / "summary.json").exists()
        assert not ancient.exists()
