#!/usr/bin/env python3
"""
ตรวจระบบจริงบน Raspberry Pi ทีละส่วน แล้วสรุปผล

  ./venv/bin/python selftest.py                 # ตรวจพื้นฐาน (ไม่ใช้ SDR, ไม่ส่ง LINE)
  ./venv/bin/python selftest.py --sdr           # + บันทึก 10 วินาที วัดสัญญาณ และลองถอดรหัส
  ./venv/bin/python selftest.py --send-line     # + ส่งข้อความทดสอบเข้า LINE จริง
  ./venv/bin/python selftest.py --all           # ทั้งหมดข้างบน
  ./venv/bin/python selftest.py --e2e           # ทดสอบทั้งระบบทันที: บันทึก 60 วิ → ถอด → แจ้ง LINE
  ./venv/bin/python selftest.py --e2e-pass      # ทดสอบทั้งระบบกับรอบดาวเทียมจริงรอบถัดไป

ต้องหยุด service ก่อนใช้ --sdr / --e2e / --e2e-pass:  sudo systemctl stop meteor-rx
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import numpy as np
from pathlib import Path

import meteor_rx as m

OK, WARN, FAIL, SKIP = "✅", "⚠️ ", "❌", "⏭️ "
results: list[tuple[str, str, str]] = []


def report(status: str, name: str, detail: str = "") -> None:
    results.append((status, name, detail))
    print(f"{status} {name}" + (f" — {detail}" if detail else ""), flush=True)


def sh(cmd: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr)
    except FileNotFoundError:
        return 127, f"ไม่พบคำสั่ง {cmd[0]}"
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"") + (e.stderr or b"")
        return 124, out.decode() if isinstance(out, bytes) else out


# ============================================================ 1. ซอฟต์แวร์
def check_python():
    try:
        import numpy, skyfield, yaml, PIL  # noqa: F401
        report(OK, "ไลบรารี Python", f"skyfield {skyfield.__version__}, Pillow {PIL.__version__}")
    except ImportError as e:
        report(FAIL, "ไลบรารี Python", f"{e} → ./venv/bin/pip install -r requirements.txt")


def check_config(cfg):
    st = cfg["station"]
    if (st["latitude"], st["longitude"]) == (13.7563, 100.5018):
        report(WARN, "พิกัดสถานี", "ยังเป็นค่าตัวอย่าง (กรุงเทพฯ) — แก้ station: ใน config.yaml")
    else:
        report(OK, "พิกัดสถานี", f"{st['latitude']:.4f}, {st['longitude']:.4f}")
    names = ", ".join(f"{s['name']} @ {s['frequency_hz'] / 1e6:.4f} MHz" for s in m.enabled_sats(cfg))
    report(OK if names else FAIL, "ดาวเทียมที่เปิดใช้", names or "ไม่มีเลย")


def check_time():
    c1, tz = sh(["timedatectl", "show", "-p", "Timezone", "--value"])
    c2, sync = sh(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
    if c1 or c2:
        report(WARN, "เวลาระบบ", "เรียก timedatectl ไม่ได้ ข้ามการตรวจ")
        return
    tz, sync = tz.strip(), sync.strip()
    report(OK if tz == "Asia/Bangkok" else WARN, "เขตเวลา",
           tz + ("" if tz == "Asia/Bangkok" else " → sudo timedatectl set-timezone Asia/Bangkok"))
    report(OK if sync == "yes" else FAIL, "ซิงก์เวลา (NTP)",
           "ตรงแล้ว" if sync == "yes" else "เวลายังไม่ซิงก์ — ต่ออินเทอร์เน็ต ถ้าเวลาผิดจะรับผิดรอบ")


def check_tle_and_passes(cfg):
    before = m.TLE_FILE.stat().st_mtime_ns if m.TLE_FILE.exists() else None
    try:
        m.update_tle(cfg, force=True)
        n_sats = len(m.enabled_sats(cfg))
        got = m.LAST_TLE_SOURCES
        if m.TLE_FILE.stat().st_mtime_ns != before and len(got) == n_sats:
            src = ", ".join(f"{k}: {v}" for k, v in got.items())
            backup = " (CelesTrak ไม่พร้อม จึงใช้แหล่งสำรอง)" if any(v != "CelesTrak" for v in got.values()) else ""
            report(OK, "ดาวน์โหลด TLE", f"สำเร็จ — {src}{backup}")
        else:
            age_h = (time.time() - m.TLE_FILE.stat().st_mtime) / 3600
            server_err = [e for e in m.LAST_TLE_ERRORS if isinstance(e, urllib.error.HTTPError)]
            if m.LAST_TLE_ERRORS and len(server_err) == len(m.LAST_TLE_ERRORS):
                codes = ", ".join(sorted({str(e.code) for e in server_err}))
                why = f"เซิร์ฟเวอร์ TLE ไม่พร้อมชั่วคราว (HTTP {codes}) — อินเทอร์เน็ตของ Pi ปกติ"
            else:
                why = "ต่อเซิร์ฟเวอร์ TLE ไม่ได้ — ตรวจอินเทอร์เน็ต"
            partial = f" (ได้ใหม่ {len(got)}/{n_sats} ดวง)" if got else ""
            report(OK if age_h < 72 else WARN, "ดาวน์โหลด TLE",
                   f"{why}{partial}; ใช้ไฟล์เดิมอายุ {age_h:.4f} ชม."
                   + (" ยังแม่นยำพอ" if age_h < 72 else " — ควรต่อเน็ตให้อัปเดตได้"))
    except Exception as e:  # noqa: BLE001
        report(FAIL, "ดาวน์โหลด TLE", str(e))
        return
    for sat in m.load_tle(m.load.timescale()).values():
        age_d = m.load.timescale().now() - sat.epoch
        report(OK if age_d < 7 else WARN, f"อายุ TLE {sat.name}", f"{age_d:.4f} วัน")
    passes = m.predict(cfg)
    if passes:
        p = passes[0]
        mins = (p.aos - m.utcnow()).total_seconds() / 60
        report(OK, "คำนวณรอบผ่าน", f"{len(passes)} รอบใน {cfg['passes']['lookahead_hours']} ชม. "
                                   f"ถัดไป: {p.describe()} (อีก {mins:.4f} นาที)")
    else:
        report(WARN, "คำนวณรอบผ่าน", "ไม่มีรอบที่ตรงเงื่อนไข — ลองลด min_max_elevation")


def check_satdump(cfg):
    exe = shutil.which(cfg["satdump"]["binary"])
    if not exe:
        report(FAIL, "SatDump", "ไม่พบ satdump → รัน install.sh")
        return False
    report(OK, "SatDump", exe)
    wanted = {s["pipeline"] for s in m.enabled_sats(cfg)}
    wanted |= {f for s in m.enabled_sats(cfg) for f in s.get("fallback_pipelines", [])}
    dirs = [Path("/usr/share/satdump/pipelines"), Path("/usr/local/share/satdump/pipelines")]
    text = "".join(f.read_text(errors="ignore") for d in dirs if d.is_dir() for f in d.glob("*.json"))
    if not text:
        report(WARN, "ไปป์ไลน์ SatDump", "หาโฟลเดอร์ pipelines ไม่เจอ ข้ามการตรวจ")
        return True
    missing = [w for w in sorted(wanted) if f'"{w}"' not in text]
    report(FAIL if missing else OK, "ไปป์ไลน์ SatDump",
           f"ไม่พบ: {', '.join(missing)}" if missing else ", ".join(sorted(wanted)))
    return True


def check_disk(cfg):
    root = m.resolve(cfg["storage"]["passes_dir"])
    root.mkdir(parents=True, exist_ok=True)
    free = m.free_gb(root)
    per_pass = 15 * 60 * cfg["sdr"]["samplerate"] * 2 / 1e9
    st = OK if free > per_pass * 3 + cfg["storage"]["min_free_gb"] else WARN if free > per_pass else FAIL
    report(st, "พื้นที่ดิสก์", f"เหลือ {free:.4f} GB (รอบละไม่เกิน ~{per_pass:.4f} GB)")


def check_service():
    _, active = sh(["systemctl", "is-active", "meteor-rx"])
    _, enabled = sh(["systemctl", "is-enabled", "meteor-rx"])
    first = lambda t: (t.strip().splitlines() or [""])[0]
    active, enabled = first(active), first(enabled)
    report(OK if enabled == "enabled" else WARN, "systemd เปิดตอนบูต", enabled or "ไม่พบ service")
    report(OK if active == "active" else WARN, "systemd กำลังทำงาน", active)
    return active == "active"


# ============================================================ 2. ฮาร์ดแวร์ SDR
def check_rtlsdr():
    _, lsmod = sh(["lsmod"])
    if "dvb_usb_rtl28xxu" in lsmod:
        report(FAIL, "ไดรเวอร์ DVB-T", "ยังโหลดอยู่ → sudo reboot")
    else:
        report(OK, "ไดรเวอร์ DVB-T", "ถูกปิดแล้ว")
    _, usb = sh(["lsusb"])
    if "0bda:2838" in usb or "0bda:2832" in usb:
        report(OK, "RTL-SDR ใน USB", "พบอุปกรณ์")
    else:
        report(FAIL, "RTL-SDR ใน USB", "ไม่พบ — ตรวจสายหรือลองพอร์ตอื่น")
        return False
    code, out = sh(["rtl_test", "-t"], timeout=15)
    if "usb_claim_interface" in out or "busy" in out.lower():
        report(FAIL, "rtl_test", "อุปกรณ์ถูกโปรแกรมอื่นใช้อยู่ — โปรเซสที่พบ: " + m.sdr_holders()
               + " → sudo fuser -v /dev/bus/usb/*/* เพื่อดูให้ครบ")
        return False
    if "Found" in out:
        line = next((l for l in out.splitlines() if "Found" in l), "")
        report(OK, "rtl_test", line.strip())
        return True
    report(FAIL, "rtl_test", out.strip()[-200:] or f"exit {code}")
    return False


def analyze_iq(path: Path, fmt: str) -> tuple[float, float]:
    """คืน (RMS, %ที่อิ่มตัว) ของไฟล์ IQ 8-bit"""
    import numpy as np
    dtype = np.int8 if fmt == "s8" else np.uint8
    raw = np.fromfile(path, dtype=dtype, count=20_000_000).astype(np.float32)
    if fmt == "u8":
        raw -= 127.5
    rms = float(np.sqrt(np.mean(raw ** 2)))
    clip = float(np.mean(np.abs(raw) >= 127) * 100)
    return rms, clip


def check_sdr_record_and_decode(cfg, seconds=10):
    sat = m.enabled_sats(cfg)[0]
    sdr = cfg["sdr"]
    with tempfile.TemporaryDirectory(dir=m.BASE_DIR) as tmp:
        out = Path(tmp)
        bb = m.record(cfg, sat, out, seconds)
        log = (out / "satdump.log").read_text(errors="ignore") if (out / "satdump.log").exists() else ""
        if not bb:
            report(FAIL, "บันทึก IQ ด้วย satdump record", "ไม่ได้ไฟล์ — ดู log:\n" + log[-800:])
            return
        expected = seconds * sdr["samplerate"] * 2
        ratio = bb.stat().st_size / expected
        report(OK if ratio > 0.8 else WARN, "บันทึก IQ ด้วย satdump record",
               f"{bb.stat().st_size / 1e6:.4f} MB ({ratio * 100:.4f}% ของที่คาด)")

        if sdr["baseband_format"] in ("s8", "u8"):
            rms, clip = analyze_iq(bb, sdr["baseband_format"])
            if clip > 1:
                st, hint = WARN, "อิ่มตัวมาก ลด gain"
            elif rms < 3:
                st, hint = WARN, "ต่ำ — รัน selftest.py --rf เพื่อตรวจ gain และเสาอากาศ"
            else:
                st, hint = OK, "ระดับเหมาะสม"
            report(st, "ระดับสัญญาณรบกวนพื้นหลัง", f"RMS {rms:.4f}, อิ่มตัว {clip:.4f}% — {hint}")

        pipe = sat["pipeline"]
        dec = out / "decoded"
        cmd = [cfg["satdump"]["binary"], pipe, "baseband", str(bb), str(dec),
               "--samplerate", str(int(sdr["samplerate"])),
               "--baseband_format", sdr["baseband_format"], "--dc_block",
               *[str(a) for a in sdr.get("extra_decode_args", [])]]
        code, text = sh(cmd, timeout=300)
        text = re.sub(r"\x1b\[[0-9;]*m", "", text)
        # นับเฉพาะ error จริงของ SatDump: บรรทัดระดับ (E)/(C) หรือ option/pipeline ที่ไม่รู้จัก
        bad = [l.strip() for l in text.splitlines()
               if re.search(r"\((?:E|C)\)|(?:unknown|invalid)\s+(?:option|parameter|argument|pipeline|baseband)", l, re.I)]
        if code == 0 and not bad:
            report(OK, "ทดสอบสั่งถอดรหัส", f"{pipe} รันจบปกติ (ไม่มีดาวเทียมจึงไม่ได้ภาพ เป็นเรื่องปกติ)")
        else:
            report(FAIL, "ทดสอบสั่งถอดรหัส", f"exit {code} — " + (" | ".join(bad[:3]) or text.strip()[-300:]))


# ============================================================ 2b. ตรวจ RF: gain และเสาอากาศ
RF_GAINS = [0.0, 20.7, 36.4, 49.6]


def _rf_record(cfg, freq_hz: float, gain: float, seconds: int, out: Path) -> Path | None:
    c = copy.deepcopy(cfg)
    c["sdr"]["gain"] = gain
    c["storage"]["min_free_gb"] = 0
    for f in out.glob("baseband*"):
        f.unlink()
    return m.record(c, {"name": f"RF {freq_hz / 1e6:.1f}", "frequency_hz": freq_hz}, out, seconds)


def _strongest_wideband(path: Path, fmt: str, sr: float, width_hz: float = 150e3) -> tuple[float, float]:
    """คืน (dB เหนือ noise, offset Hz) ของสัญญาณกว้างที่แรงที่สุด — ใช้หาสถานี FM"""
    import numpy as np
    raw = np.fromfile(path, dtype=np.int8 if fmt == "s8" else np.uint8, count=2 * 1_048_576).astype(np.float32)
    if fmt == "u8":
        raw -= 127.5
    nfft = 4096
    iq = (raw[0::2] + 1j * raw[1::2])[: (raw.size // 2) // nfft * nfft].reshape(-1, nfft)
    iq -= iq.mean(axis=1, keepdims=True)
    spec = np.fft.fftshift(np.mean(np.abs(np.fft.fft(iq * np.hanning(nfft), axis=1)) ** 2, axis=0)) + 1e-12
    freqs = (np.arange(nfft) - nfft // 2) * sr / nfft
    spec[np.abs(freqs) < 5e3] = np.median(spec)
    keep = np.abs(freqs) < 0.45 * sr
    w = max(1, int(width_hz / (sr / nfft)))
    sm = np.convolve(spec, np.ones(w) / w, mode="same")
    noise = np.percentile(spec[keep], 20)
    i = int(np.argmax(np.where(keep, sm, 0)))
    return float(10 * np.log10(sm[i] / noise)), float(freqs[i])


def check_rf(cfg) -> None:
    sdr = cfg["sdr"]
    fmt, sr = sdr["baseband_format"], float(sdr["samplerate"])
    sat_hz = float(m.enabled_sats(cfg)[0]["frequency_hz"])
    with tempfile.TemporaryDirectory(dir=m.BASE_DIR) as tmp:
        out = Path(tmp)

        # 1) gain sweep ที่ความถี่ดาวเทียม
        print(f"   วัดระดับสัญญาณที่ {sat_hz / 1e6:.4f} MHz ด้วย gain หลายค่า ...", flush=True)
        rows = []
        for g in RF_GAINS:
            bb = _rf_record(cfg, sat_hz, g, 3, out)
            if bb is None:
                report(FAIL, "ทดสอบ gain", f"บันทึกที่ gain {g} ไม่ได้ — ดู log")
                return
            rms, clip = analyze_iq(bb, fmt)
            rows.append((g, rms, clip))
            print(f"     gain {g:>5.1f} dB → RMS {rms:.4f}  อิ่มตัว {clip:.4f}%", flush=True)
        rms_lo, rms_hi = rows[0][1], rows[-1][1]
        if rms_hi < rms_lo * 1.5:
            report(FAIL, "gain มีผลจริงไหม", "RMS แทบไม่เปลี่ยนเมื่อเพิ่ม gain — SatDump อาจไม่ได้ตั้ง gain ให้ RTL-SDR")
        else:
            report(OK, "gain มีผลจริงไหม", f"RMS เพิ่มจาก {rms_lo:.4f} เป็น {rms_hi:.4f} ตาม gain")
            # แนะนำ gain เฉพาะเมื่อ gain มีผลจริง
            ok_gains = [g for g, _, clip in rows if clip < 0.5]
            cur = float(sdr["gain"])
            best = max(ok_gains) if ok_gains else min(RF_GAINS)
            report(OK if best <= cur else WARN, "gain ที่แนะนำ",
                   f"ไม่อิ่มตัวได้ถึง {best:.1f} dB (ตอนนี้ตั้ง {cur:.1f}) — "
                   + ("เหมาะสมแล้ว" if best <= cur else f"ลองตั้ง gain: {best} ใน config.yaml"))

        # 2) ทดสอบเสา+สายด้วยสถานี FM (แรงและมีตลอดเวลา)
        print("   สแกนสถานี FM 88–108 MHz เพื่อทดสอบเสาและสาย ...", flush=True)
        best_db, best_f = -99.0, 0.0
        for center in np.arange(88.5e6, 108e6, 1.0e6):
            bb = _rf_record(cfg, center, 20.7, 1, out)
            if bb is None:
                continue
            db, off = _strongest_wideband(bb, fmt, sr)
            if db > best_db:
                best_db, best_f = db, center + off
        if best_db >= 20:
            report(OK, "เสาและสายรับสัญญาณได้", f"สถานี FM แรงสุด {best_f / 1e6:.4f} MHz สูงกว่า noise {best_db:.4f} dB")
        elif best_db >= 8:
            report(WARN, "เสาและสายรับสัญญาณได้", f"FM แรงสุดแค่ {best_db:.4f} dB ที่ {best_f / 1e6:.4f} MHz "
                   "— รับได้อ่อน ตรวจขั้วต่อ/สาย/ตำแหน่งเสา")
        else:
            report(FAIL, "เสาและสายรับสัญญาณได้", f"แทบไม่ได้ยินสถานี FM ({best_db:.4f} dB) "
                   "— เสาอาจไม่ได้ต่อ สายขาด หรือขั้วต่อหลวม")


# ============================================================ 3. LINE
def line_get(token: str, path: str) -> tuple[int, dict]:
    req = urllib.request.Request(f"https://api.line.me/v2/bot/{path}",
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {"message": e.read().decode(errors="ignore")}
    except Exception as e:  # noqa: BLE001  เน็ตหลุด / DNS / timeout
        return 0, {"message": str(e)}


def check_line(cfg, send: bool):
    lc = cfg.get("line", {})
    if not lc.get("enabled"):
        report(SKIP, "LINE", "ปิดอยู่ใน config")
        return
    token = lc.get("channel_access_token", "")
    if not token or token.startswith("ใส่_"):
        report(FAIL, "LINE token", "ยังไม่ได้ใส่ channel_access_token")
        return
    image_ok = check_public_images(cfg)
    code, info = line_get(token, "info")   # ตรวจ token โดยไม่ใช้โควตาข้อความ
    if code == 0:
        report(FAIL, "เชื่อมต่อ LINE API", f"ติดต่อ api.line.me ไม่ได้ — {info['message']}")
        return
    if code != 200:
        report(FAIL, "LINE token", f"HTTP {code} — token ผิดหรือหมดอายุ")
        return
    report(OK, "LINE token", f"OA: {info.get('displayName')} ({info.get('basicId')})")
    quota = m.line_quota_remaining(cfg)
    if quota:
        used, total = quota
        left = total - used
        reserve = m.upcoming_cfg(cfg)["reserve_messages"]
        report(OK if left >= reserve else WARN, "โควตาข้อความเดือนนี้",
               f"ใช้ไป {used} จาก {total} (เหลือ {left})"
               + ("" if left >= reserve else f" — ต่ำกว่า {reserve} ระบบจะหยุดแจ้งรอบถัดไปเพื่อเก็บไว้ส่งผลการรับภาพ"))
    else:
        report(OK, "โควตาข้อความเดือนนี้", "ไม่จำกัด หรือเช็กไม่ได้")

    if lc.get("mode", "push") == "push":
        to = lc.get("to", "")
        if not to.startswith("U"):
            report(FAIL, "LINE ผู้รับ (to)", "ต้องเป็น User ID ขึ้นต้นด้วย U")
            return
        code, prof = line_get(token, f"profile/{to}")
        if code == 200:
            report(OK, "LINE ผู้รับ (to)", f"{prof.get('displayName')} เป็นเพื่อนกับ OA แล้ว")
        else:
            report(FAIL, "LINE ผู้รับ (to)", f"HTTP {code} — User ID ผิด หรือยังไม่ได้เพิ่ม OA เป็นเพื่อน")
            return

    if send:
        msgs = [{"type": "text", "text": f"✅ selftest จาก Raspberry Pi\n"
                                         f"{m.local(m.utcnow()):%d/%m/%Y %H:%M:%S}"}]
        if image_ok:
            img = m.publish_image(cfg, make_test_image(m.DATA_DIR / "selftest_src.png"), "SELFTEST")
            if img:
                msgs.append(img)
        ok = m.line_send(cfg, msgs)
        what = "ข้อความ + ภาพ" if len(msgs) > 1 else "ข้อความ"
        report(OK if ok else FAIL, f"ส่ง{what}ทดสอบเข้า LINE", "ตรวจในแอป LINE" if ok else "ดู log")
    else:
        report(SKIP, "ส่งข้อความทดสอบ LINE", "ใช้ --send-line เพื่อส่งจริง")


def make_test_image(path: Path) -> Path:
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.radial_gradient("L").resize((512, 512)).convert("RGB").save(path)
    return path


def check_public_images(cfg) -> bool:
    """ตรวจการส่งภาพเข้า LINE: URL, Tailscale Funnel และการดึงภาพผ่าน HTTPS"""
    lc = cfg["line"]
    base = (lc.get("public_base_url") or "").rstrip("/")
    if not base:
        report(SKIP, "ส่งภาพเข้า LINE", "ยังไม่ได้ตั้ง public_base_url (จะส่งเฉพาะข้อความ)")
        return False
    if not base.startswith("https://"):
        report(FAIL, "public_base_url", f"ต้องขึ้นต้นด้วย https:// (ตอนนี้: {base})")
        return False

    pub = m.resolve(lc.get("public_dir", "public")).resolve()
    try:
        pub.mkdir(parents=True, exist_ok=True)
        probe = pub / "selftest_probe.jpg"
        from PIL import Image
        Image.new("RGB", (64, 64), (20, 120, 220)).save(probe, "JPEG")
    except Exception as e:  # noqa: BLE001
        report(FAIL, "โฟลเดอร์ public", f"เขียนไฟล์ไม่ได้: {e}")
        return False
    report(OK, "โฟลเดอร์ public", str(pub))

    if shutil.which("tailscale"):
        _, st = sh(["tailscale", "funnel", "status"])
        if str(pub) in st:
            report(OK, "Tailscale Funnel", "แชร์โฟลเดอร์ public อยู่")
        else:
            report(FAIL, "Tailscale Funnel", "ไม่พบโฟลเดอร์ public ใน funnel status → "
                   f"sudo tailscale funnel --bg --set-path=/img {pub}")

    url = f"{base}/{probe.name}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "meteor-rx-selftest"})
        with urllib.request.urlopen(req, timeout=20) as r:
            ctype = r.headers.get("Content-Type", "")
            ok = r.status == 200 and "image" in ctype
        report(OK if ok else FAIL, "ดึงภาพผ่าน URL", f"{url} → HTTP {r.status} {ctype}")
    except Exception as e:  # noqa: BLE001
        report(FAIL, "ดึงภาพผ่าน URL", f"{url} → {e} — ตรวจว่า URL ลงท้ายด้วย /img และ Funnel เปิดอยู่")
        ok = False
    finally:
        probe.unlink(missing_ok=True)
    if ok:
        print(f"   (ยืนยันการเข้าถึงจากภายนอกครั้งเดียวด้วยการเปิด {base}/ ในมือถือที่ปิด Wi-Fi)")
    return ok


# ============================================================ 4. ทั้งระบบ
def e2e_now(cfg, seconds=60):
    """บันทึกทันที → ถอด → สรุป → แจ้ง LINE (บังคับแจ้งแม้ไม่สำเร็จ)"""
    c = copy.deepcopy(cfg)
    c["line"]["notify_on_failure"] = True
    sat = m.enabled_sats(c)[0]
    now = m.utcnow()
    p = m.Pass(sat, now, now + dt.timedelta(seconds=seconds), now, 0.0)
    out = m.resolve(c["storage"]["passes_dir"]) / f"E2E_{p.pid}"
    print(f"\n▶ ทดสอบทั้งระบบ: บันทึก {sat['name']} {seconds} วินาที ...", flush=True)
    bb = m.record(c, sat, out, seconds)
    m.post_process(c, p, bb, out)
    summary = out / "summary.json"
    if summary.exists():
        s = json.loads(summary.read_text(encoding="utf-8"))
        report(OK, "ทั้งระบบ (ทันที)",
               f"ทำงานครบทุกขั้น ผลถอดรหัส: {'ได้ภาพ' if s['success'] else 'ไม่ได้ภาพ (ปกติ ถ้าไม่มีดาวเทียมผ่าน)'} "
               f"— ตรวจข้อความใน LINE, ผลอยู่ที่ {out}")
    else:
        report(FAIL, "ทั้งระบบ (ทันที)", f"ไม่มี summary.json — ดู {out / 'satdump.log'}")


def e2e_next_pass(cfg):
    """รอรอบดาวเทียมจริงรอบถัดไป แล้วรับเหมือนตอนทำงานอัตโนมัติ"""
    c = copy.deepcopy(cfg)
    c["line"]["notify_on_failure"] = True
    m.update_tle(c)
    passes = [p for p in m.predict(c) if p.los - m.utcnow() > dt.timedelta(minutes=2)]
    if not passes:
        report(FAIL, "ทั้งระบบ (รอบจริง)", "ไม่มีรอบใน 24 ชม.")
        return
    p = passes[0]
    start = p.aos - dt.timedelta(seconds=c["passes"]["prestart_seconds"])
    print(f"\n▶ รอรอบจริง: {p.describe()}  (กด Ctrl+C เพื่อยกเลิก)", flush=True)
    while (left := (start - m.utcnow()).total_seconds()) > 0:
        print(f"\r  เริ่มในอีก {left / 60:.4f} นาที   ", end="", flush=True)
        time.sleep(min(30, left))
    print()
    out = m.resolve(c["storage"]["passes_dir"]) / p.pid
    seconds = int((p.los - m.utcnow()).total_seconds()) + c["passes"]["postpad_seconds"]
    bb = m.record(c, p.sat, out, seconds)
    m.post_process(c, p, bb, out)
    s = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    report(OK if s["success"] else FAIL, "ทั้งระบบ (รอบจริง)",
           f"{'ได้ ' + str(len(s['images'])) + ' ภาพ' if s['success'] else 'ไม่ได้ภาพ — ดู satdump.log และไฟล์ IQ ที่เก็บไว้'} ({out})")


# ============================================================ 3b. เว็บ + ส่งข้อมูล
def check_web_and_export(cfg) -> None:
    if m.web_enabled(cfg):
        site = m.resolve((cfg.get("web") or {}).get("site_dir", "site"))
        if (site / "index.html").exists():
            report(OK, "หน้าเว็บแกลเลอรี", f"{site}/index.html")
        else:
            report(WARN, "หน้าเว็บแกลเลอรี", "ยังไม่ได้สร้าง → ./venv/bin/python meteor_rx.py gallery")
        _, active = sh(["systemctl", "is-active", "nginx"])
        if active.strip() != "active":
            report(SKIP, "nginx", "ยังไม่ได้ติดตั้ง/ไม่ทำงาน → bash setup_web.sh")
        else:
            try:
                urllib.request.urlopen("http://127.0.0.1:8080/", timeout=5)
                report(FAIL, "nginx รหัสผ่าน", "เข้าเว็บได้โดยไม่ต้องใส่รหัสผ่าน → รัน bash setup_web.sh ใหม่")
            except urllib.error.HTTPError as e:
                report(OK if e.code == 401 else WARN, "nginx รหัสผ่าน",
                       "เปิดอยู่ และต้องใส่รหัสผ่าน" if e.code == 401 else f"HTTP {e.code}")
            except Exception as e:  # noqa: BLE001
                report(FAIL, "nginx", f"ต่อ 127.0.0.1:8080 ไม่ได้: {e}")
            _, fs = sh(["tailscale", "funnel", "status"])
            report(OK if "127.0.0.1:8080" in fs else WARN, "เว็บสาธารณะ (Funnel)",
                   "เปิดอยู่" if "127.0.0.1:8080" in fs
                   else "ยังไม่ได้เปิด → sudo tailscale funnel --bg --set-path=/ http://127.0.0.1:8080")
    import export
    e = export.export_cfg(cfg)
    if not e["enabled"]:
        report(SKIP, "ส่งข้อมูลไประบบวิเคราะห์", "ปิดอยู่ (export.enabled: false)")
        return
    ok, msg = export.health(cfg)
    report(OK if ok else FAIL, "ระบบวิเคราะห์ (ตัวรับ)", f"{e['url']} — " + ("เชื่อมต่อได้" if ok else msg))
    jobs = list(export.outbox().glob("*.json")) if export.outbox().exists() else []
    if jobs:
        report(WARN, "งานส่งที่ค้างในคิว", f"{len(jobs)} รอบ → ส่งทันที: ./venv/bin/python meteor_rx.py export")


# ============================================================ 4. โปรแกรมที่อาจขัดขวาง
def check_conflicts(allow_sudo: bool) -> None:
    import conflicts
    findings, notes = conflicts.find_conflicts(allow_sudo=allow_sudo)
    if not findings:
        report(OK, "โปรแกรมที่ขัดขวาง", "ไม่พบโปรแกรมหรือการตั้งค่าที่แย่ง RTL-SDR หรือรบกวน meteor-rx")
    for f in findings:
        report(FAIL if f.level == "FAIL" else WARN, f.title, f.detail + (f"\n      แก้: {f.fix}" if f.fix else ""))
    for n in notes:
        report(SKIP, "ตรวจไม่ครบ", n)


def print_summary() -> None:
    n_ok = sum(r[0] == OK for r in results)
    n_warn = sum(r[0] == WARN for r in results)
    fails = [r for r in results if r[0] == FAIL]
    print(f"\n=== สรุป: ผ่าน {n_ok}  เตือน {n_warn}  ไม่ผ่าน {len(fails)} ===")
    for _, name, detail in fails:
        print(f"  {FAIL} {name}: {detail}")
    if fails:
        print("\n👉 ยังไม่พร้อม — แก้ข้อที่ ❌ ตามคำแนะนำ แล้วรันใหม่")
    elif n_warn:
        print("\n👉 ใช้งานได้ แต่มีข้อที่ควรดู (⚠️)")
    else:
        print("\n👉 พร้อมใช้งานทั้งหมด 🎉")
    sys.exit(1 if fails else 0)


# ============================================================ main
def main():
    ap = argparse.ArgumentParser(description="ตรวจระบบรับภาพ METEOR บน Pi")
    ap.add_argument("-c", "--config", default=str(m.BASE_DIR / "config.yaml"))
    ap.add_argument("--sdr", action="store_true", help="ทดสอบบันทึกด้วย SDR จริง 10 วินาที")
    ap.add_argument("--send-line", action="store_true", help="ส่งข้อความทดสอบเข้า LINE จริง")
    ap.add_argument("--rf", action="store_true", help="ทดสอบ gain หลายค่า + ทดสอบเสาด้วยสถานี FM (~1 นาที)")
    ap.add_argument("--all", action="store_true", help="--sdr และ --send-line")
    ap.add_argument("--e2e", action="store_true", help="ทดสอบทั้งระบบทันที (บันทึก 60 วิ)")
    ap.add_argument("--e2e-pass", action="store_true", help="ทดสอบทั้งระบบกับรอบดาวเทียมจริงถัดไป")
    ap.add_argument("--conflicts", action="store_true",
                    help="ตรวจเฉพาะโปรแกรมที่อาจขัดขวาง meteor-rx (อ่านอย่างเดียว รันได้ทุกเมื่อ)")
    args = ap.parse_args()
    if args.all:
        args.sdr = args.send_line = True

    m.setup_logging()
    cfg = m.load_config(Path(args.config))

    if args.conflicts:
        allow_sudo = False
        if sys.stdin.isatty():
            print("อาจถามรหัสผ่าน sudo เพื่อตรวจโปรแกรมของ root ให้ครบ (กด Ctrl+C เพื่อข้าม)")
            try:
                allow_sudo = subprocess.run(["sudo", "-v"]).returncode == 0
            except KeyboardInterrupt:
                print()
        print("\n=== โปรแกรมที่อาจขัดขวาง meteor-rx ===")
        check_conflicts(allow_sudo)
        print_summary()

    print("\n=== 1. ซอฟต์แวร์และการตั้งค่า ===")
    check_python()
    check_config(cfg)
    check_time()
    check_tle_and_passes(cfg)
    has_satdump = check_satdump(cfg)
    check_disk(cfg)
    service_running = check_service()

    print("\n=== 2. ฮาร์ดแวร์ SDR ===")
    needs_sdr = args.sdr or args.rf or args.e2e or args.e2e_pass
    if needs_sdr and service_running:
        report(FAIL, "SDR ว่างหรือไม่", "service กำลังใช้ SDR อยู่ → sudo systemctl stop meteor-rx แล้วรันใหม่")
        sdr_ok = False
    else:
        sdr_ok = check_rtlsdr() if not service_running else None
        if service_running:
            report(SKIP, "rtl_test", "service ใช้ SDR อยู่ (ปกติ)")
    if args.sdr and sdr_ok and has_satdump:
        check_sdr_record_and_decode(cfg)
    elif not args.sdr:
        report(SKIP, "บันทึก/ถอดรหัสจริง", "ใช้ --sdr เพื่อทดสอบ")
    if args.rf and sdr_ok and has_satdump:
        check_rf(cfg)

    print("\n=== 3. LINE Official Account ===")
    check_line(cfg, args.send_line)

    print("\n=== เว็บและการส่งข้อมูล ===")
    check_web_and_export(cfg)

    print("\n=== 4. โปรแกรมที่อาจขัดขวาง ===")
    check_conflicts(allow_sudo=False)

    if (args.e2e or args.e2e_pass) and sdr_ok and has_satdump:
        print("\n=== 5. ทดสอบทั้งระบบ ===")
        try:
            if args.e2e:
                e2e_now(cfg)
            if args.e2e_pass:
                e2e_next_pass(cfg)
        except KeyboardInterrupt:
            m.STOP.set()
            report(SKIP, "ทั้งระบบ", "ยกเลิกโดยผู้ใช้")

    print_summary()


if __name__ == "__main__":
    main()
