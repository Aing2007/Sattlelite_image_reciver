#!/usr/bin/env python3
"""
วิเคราะห์ว่าทำไมรอบนั้นรับภาพไม่สำเร็จ (หรือดูคุณภาพของรอบที่สำเร็จ)

  ./venv/bin/python diagnose.py                     # วิเคราะห์รอบล่าสุด
  ./venv/bin/python diagnose.py passes/<โฟลเดอร์>    # วิเคราะห์รอบที่ระบุ
  ./venv/bin/python diagnose.py --all               # ตารางสรุปทุกรอบ
  ./venv/bin/python diagnose.py --send-line         # ส่งผลวิเคราะห์ + ภาพ waterfall เข้า LINE

ผลลัพธ์ถูกบันทึกเป็น diagnosis.txt และ waterfall.png ในโฟลเดอร์ของรอบนั้น
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path

import numpy as np

import meteor_rx as m

ANSI = re.compile(r"\x1b\[[0-9;]*m")
NUM = r"(-?\d+(?:\.\d+)?)"
LRPT_HALF_BW = 60e3      # LRPT กว้างราว 120–150 kHz
DC_EXCLUDE = 5e3         # ตัดยอด DC ของ RTL-SDR ตรงกลางออก
NOISE_LO = 150e3         # ช่วงอ้างอิง noise (ห่างจากกลาง)
SIG_WEAK_DB = 1.5        # ต่ำกว่านี้ = ไม่พบสัญญาณ (อยู่ในระดับความแปรปรวนของ noise)
SIG_FOUND_DB = 4.0       # สูงกว่านี้ = พบสัญญาณชัด
MAX_OFFSET_HZ = 60e3     # RTL-SDR ทั่วไปคลาดไม่เกิน ~100 ppm (≈14 kHz) — เกิน 60 kHz ไม่ใช่ METEOR แน่นอน


# ============================================================ อ่าน log ของ SatDump
def parse_log(text: str) -> list[dict]:
    text = ANSI.sub("", text)
    out = []
    for chunk in re.split(r"\n\$ ", "\n" + text):
        chunk = chunk.strip()
        if not chunk:
            continue
        cmd, _, body = chunk.partition("\n")
        out.append(parse_section(cmd, body))
    return out


def _floats(pattern: str, text: str) -> list[float]:
    return [float(x) for x in re.findall(pattern, text)]


OPTION_ERR = r"(?:unknown|invalid|unrecognized)\s+(?:option|argument|parameter|pipeline|value)"


def _is_error(line: str) -> bool:
    if re.search(r"\((?:E|C)\)", line):
        return True
    if re.search(r"\((?:I|D|W|T)\)", line):      # ข้อความสถานะปกติของ SatDump
        return False
    return bool(re.search(r"usb_claim|could not open|failed to open|no device|traceback|exception|"
                          + OPTION_ERR, line, re.I))


def parse_section(cmd: str, body: str) -> dict:
    parts = cmd.split()
    kind = "record" if len(parts) > 1 and parts[1] == "record" else "decode"
    peak = _floats(rf"Peak SNR\s*(?:\(dB\))?\s*:?\s*{NUM}", body)
    snr = _floats(rf"(?<!Peak )(?<!Avg )SNR\s*(?:\(dB\))?\s*:?\s*{NUM}", body)
    vit = re.findall(r"Viterbi\s*:\s*([A-Z]+)", body)
    dfr = re.findall(r"Deframer\s*:\s*([A-Z]+)", body)
    ber = _floats(rf"BER\s*:?\s*{NUM}", body)
    errors = [l.strip() for l in body.splitlines() if _is_error(l)]
    return {
        "cmd": cmd, "kind": kind,
        "pipeline": parts[1] if kind == "decode" and len(parts) > 1 else None,
        "peak_snr": max(peak) if peak else None,
        "max_snr": max(snr) if snr else None,
        "vit_sync": vit.count("SYNCED") / len(vit) if vit else None,
        "dfr_sync": dfr.count("SYNCED") / len(dfr) if dfr else None,
        "min_ber": min(ber) if ber else None,
        "errors": list(dict.fromkeys(errors))[:8],
        "pll_unlocked": len(re.findall(r"PLL not locked", body)),
        "lines": len(body.splitlines()),
    }


# ============================================================ วิเคราะห์ไฟล์ IQ
def analyze_iq(path: Path, fmt: str, sr: float, slice_s: float = 2.0,
               nfft: int = 4096, blocks: int = 16) -> dict | None:
    dtype = {"s8": np.int8, "u8": np.uint8}.get(fmt)
    if dtype is None:
        return None
    raw = np.memmap(path, dtype=dtype, mode="r")
    n = raw.size // 2
    need = nfft * blocks
    if n < need:
        return None
    win = np.hanning(nfft).astype(np.float32)
    step = max(int(slice_s * sr), need)
    rows, times = [], []
    for start in range(0, n - need + 1, step):
        seg = np.asarray(raw[2 * start: 2 * (start + need)], dtype=np.float32)
        if fmt == "u8":
            seg -= 127.5
        iq = (seg[0::2] + 1j * seg[1::2]).reshape(blocks, nfft)
        iq -= iq.mean(axis=1, keepdims=True)
        spec = np.mean(np.abs(np.fft.fft(iq * win, axis=1)) ** 2, axis=0)
        rows.append(np.fft.fftshift(spec) + 1e-12)
        times.append(start / sr)
    P = np.array(rows)
    freqs = (np.arange(nfft) - nfft // 2) * sr / nfft
    af = np.abs(freqs)

    # ระดับ noise อ้างอิงต่อแถวเวลา
    noise_hi = 0.45 * sr
    noise_mask = (af > NOISE_LO) & (af < noise_hi)
    if not noise_mask.any():
        noise_mask = af > 0.6 * (sr / 2)
    noise = np.median(P[:, noise_mask], axis=1)

    rel = P / noise[:, None]
    rel[:, af < DC_EXCLUDE] = 1.0                       # ตัด DC spike
    sig_mask = (af >= DC_EXCLUDE) & (af < LRPT_HALF_BW)
    # ใช้ค่ามัธยฐาน: สัญญาณกว้าง (LRPT) ยกทั้งแถบ แต่ spur แคบๆ ไม่ทำให้ค่าเปลี่ยน
    center_excess = 10 * np.log10(np.median(rel[:, sig_mask], axis=1))

    # หาแถบกว้าง ~110 kHz ที่แรงที่สุดในทั้งย่าน (จับกรณีความถี่คลาด)
    from numpy.lib.stride_tricks import sliding_window_view
    bin_hz = sr / nfft
    g = max(1, int(2e3 / bin_hz))                        # ย่อเป็นช่องละ ~2 kHz
    nb = rel.shape[1] // g
    coarse = rel[:, : nb * g].reshape(rel.shape[0], nb, g).mean(axis=2)
    cfreqs = freqs[: nb * g].reshape(nb, g).mean(axis=1)
    w = max(3, int(110e3 / (g * bin_hz)))
    box_db = 10 * np.log10(np.median(sliding_window_view(coarse, w, axis=1), axis=2))
    box_freqs = cfreqs[w // 2: w // 2 + box_db.shape[1]]
    usable = np.abs(box_freqs) < 0.45 * sr - 55e3
    box_db[:, ~usable] = -99
    r, c = np.unravel_index(np.argmax(box_db), box_db.shape)
    near = np.abs(box_freqs) <= 25e3
    near_t = box_db[:, near].max(axis=1) if near.any() else np.full(len(times), -99.0)

    # หากึ่งกลางสัญญาณให้แม่นขึ้น: หาขอบช่วงที่สูงกว่า noise > 3 dB รอบจุดที่แรงที่สุด
    best_offset = float(box_freqs[c])
    row = coarse[r].copy()
    k = 5
    sm = np.array([np.median(row[max(0, i - k): i + k + 1]) for i in range(len(row))])
    above = sm > 10 ** 0.3
    i0 = int(np.argmin(np.abs(cfreqs - best_offset)))
    if box_db[r, c] >= 3 and above[i0]:
        lo = i0
        while lo > 0 and (above[lo - 1] or abs(cfreqs[lo - 1]) < DC_EXCLUDE):
            lo -= 1
        hi = i0
        while hi < len(above) - 1 and (above[hi + 1] or abs(cfreqs[hi + 1]) < DC_EXCLUDE):
            hi += 1
        best_offset = float((cfreqs[lo] + cfreqs[hi]) / 2)

    # spur: ยอดแคบที่สูงกว่า noise เกิน 8 dB ตลอดเวลา
    med = 10 * np.log10(np.median(rel, axis=0))
    spur_bins = np.where(med > 8)[0]
    spurs = []
    if spur_bins.size:
        groups = np.split(spur_bins, np.where(np.diff(spur_bins) > 1)[0] + 1)
        for g in groups:
            if len(g) * bin_hz <= 4e3:
                k = g[np.argmax(med[g])]
                spurs.append((float(freqs[k]), float(med[k])))
    spurs.sort(key=lambda x: -x[1])

    sample = np.asarray(raw[:: max(1, raw.size // 4_000_000)], dtype=np.float32)
    if fmt == "u8":
        sample -= 127.5
    return {
        "P": P, "freqs": freqs, "times": np.array(times), "noise": noise,
        "duration_s": n / sr,
        "center_excess": center_excess,
        "center_max_db": float(center_excess.max()),
        "center_max_t": float(times[int(np.argmax(center_excess))]),
        "best_db": float(box_db[r, c]), "best_offset_hz": best_offset, "best_t": float(times[r]),
        "near_db": float(near_t.max()), "near_t": float(times[int(np.argmax(near_t))]),
        "rms": float(np.sqrt(np.mean(sample ** 2))),
        "clip_pct": float(np.mean(np.abs(sample) >= 127) * 100),
        "spurs": spurs,
    }


def elevations(summary: dict, cfg: dict, t0: dt.datetime, offsets_s) -> list[float] | None:
    try:
        ts = m.load.timescale()
        sat = m.load_tle(ts).get(int(summary["norad_id"]))
        if sat is None:
            return None
        st = cfg["station"]
        station = m.wgs84.latlon(st["latitude"], st["longitude"], elevation_m=st.get("altitude_m", 0))
        tt = ts.from_datetimes([t0 + dt.timedelta(seconds=float(s)) for s in offsets_s])
        return [float(e) for e in (sat - station).at(tt).altaz()[0].degrees]
    except Exception:  # noqa: BLE001
        return None


# ============================================================ ภาพ waterfall
def _colormap(x: np.ndarray) -> np.ndarray:
    stops = np.array([0.0, 0.25, 0.5, 0.75, 1.0])
    cols = np.array([[0, 0, 40], [0, 50, 170], [0, 190, 230], [250, 230, 0], [220, 20, 20]])
    return np.stack([np.interp(x, stops, cols[:, i]) for i in range(3)], axis=-1).astype(np.uint8)


def render_waterfall(a: dict, out: Path, title: str, sr: float, center_hz: float,
                     els: list[float] | None) -> Path:
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.load_default(size=14)
    except TypeError:
        font = ImageFont.load_default()

    db = 10 * np.log10(a["P"] / a["noise"][:, None])
    f = max(1, db.shape[1] // 1024)
    db = db[:, : db.shape[1] // f * f].reshape(db.shape[0], -1, f).mean(axis=2)
    norm = np.clip((db + 2) / 14, 0, 1)              # -2 … +12 dB เหนือ noise
    rep = max(1, round(600 / len(db)))
    img = Image.fromarray(np.repeat(_colormap(norm), rep, axis=0))
    W, H = img.size
    L, R, T, B = 70, 90, 56, 34
    canvas = Image.new("RGB", (W + L + R, H + T + B), (18, 18, 24))
    canvas.paste(img, (L, T))
    d = ImageDraw.Draw(canvas)
    d.text((L, 6), title, fill="white", font=font)

    def x_of(hz):  # ความถี่ (offset) → ตำแหน่ง x
        return L + (hz + sr / 2) / sr * W

    for off in np.arange(-400e3, 400e3 + 1, 100e3):
        if abs(off) < sr / 2:
            x = x_of(off)
            d.line([(x, T - 6), (x, T)], fill="white")
            d.text((x - 28, T - 22), f"{(center_hz + off) / 1e6:.3f}", fill="white", font=font)
    for edge in (-LRPT_HALF_BW, LRPT_HALF_BW):        # ขอบแถบ LRPT
        x = x_of(edge)
        for y in range(T, T + H, 8):
            d.line([(x, y), (x, y + 3)], fill=(255, 255, 255))
    bx = x_of(a["best_offset_hz"])
    by = T + a["best_t"] / a["duration_s"] * H
    d.ellipse([bx - 6, by - 6, bx + 6, by + 6], outline=(255, 0, 255), width=2)

    times = a["times"]
    slice_s = float(times[1] - times[0]) if len(times) > 1 else 60.0
    every = max(1, round(60 / slice_s))           # ป้ายเวลาทุก 1 นาที
    for i, t in enumerate(times):
        if i % every == 0:
            y = T + i * rep
            d.text((6, y), f"{int(t // 60):02d}:{int(t % 60):02d}", fill="white", font=font)
            if els:
                d.text((L + W + 8, y), f"el {els[i]:.1f}", fill="white", font=font)
    d.text((L, T + H + 8), "dashed = LRPT band   magenta = strongest wideband signal   "
           "color: -2 dB (dark) .. +12 dB (red) above noise", fill=(200, 200, 200), font=font)
    canvas.save(out)
    return out


# ============================================================ วินิจฉัย
def _fmt(v, unit="", nd=4):
    return "ไม่มีข้อมูล" if v is None else f"{v:.{nd}f}{unit}"


def diagnose(pdir: Path, cfg: dict) -> tuple[str, Path | None]:
    sdr = cfg["sdr"]
    sr = float(sdr["samplerate"])
    fmt = sdr["baseband_format"]
    summary = {}
    if (pdir / "summary.json").exists():
        summary = json.loads((pdir / "summary.json").read_text(encoding="utf-8"))
    sat_name = summary.get("satellite", pdir.name)
    max_el = summary.get("max_elevation_deg")
    freq_mhz = summary.get("frequency_mhz")
    success = summary.get("success")
    pass_s = None
    if summary.get("aos") and summary.get("los"):
        pass_s = (dt.datetime.fromisoformat(summary["los"]) - dt.datetime.fromisoformat(summary["aos"])).total_seconds()

    rep: list[str] = []
    causes: list[str] = []
    actions: list[str] = []
    add = rep.append

    add(f"==== ผลวิเคราะห์รอบ {pdir.name} ====")
    add(f"ดาวเทียม: {sat_name}   ความถี่: {_fmt(freq_mhz, ' MHz')}   มุมเงยสูงสุด: {_fmt(max_el, '°')}")
    add(f"ผลรอบนี้: {'✅ สำเร็จ' if success else '❌ ไม่สำเร็จ' if success is False else 'ไม่มี summary.json'}")
    if pass_s:
        add(f"ความยาวรอบ (ตามการคำนวณ): {pass_s / 60:.4f} นาที")

    # ---------- [1] log / การบันทึก
    log_path = pdir / "satdump.log"
    sections = parse_log(log_path.read_text(errors="ignore")) if log_path.exists() else []
    rec = [s for s in sections if s["kind"] == "record"]
    dec = [s for s in sections if s["kind"] == "decode"]
    add("\n[1] การบันทึก IQ")
    if not log_path.exists():
        add("  ไม่มี satdump.log")
        causes.append("❌ ไม่มี log ของ SatDump — รอบนี้ไม่ได้เริ่มบันทึกเลย (service ไม่ทำงาน หรือดิสก์ไม่พอ)")
        actions.append("ดู journalctl -u meteor-rx ช่วงเวลานั้น ว่ามีข้อความ 'พื้นที่ไม่พอ' หรือ error อะไร")
    for s in rec:
        add(f"  คำสั่ง: {s['cmd']}")
        for e in s["errors"]:
            add(f"  ! {e}")
        joined = " ".join(s["errors"]).lower()
        if "usb_claim" in joined or "busy" in joined:
            causes.append("❌ RTL-SDR ถูกโปรแกรมอื่นใช้อยู่ตอนเริ่มบันทึก (usb_claim_interface error -6)")
            actions += [
                "หาโปรแกรมที่ถือ RTL-SDR: sudo systemctl stop meteor-rx แล้วรัน "
                "pgrep -af 'satdump|rtl_|gqrx|sdr|dump1090' และ sudo fuser -v /dev/bus/usb/*/*",
                "ปิดโปรแกรมนั้น (sudo kill <PID>) หรือปิด service/container ที่ใช้ SDR แล้ว rtl_test -t ต้องไม่ขึ้น usb_claim",
                "ห้ามเปิด SatDump GUI / rtl_test / selftest --sdr ระหว่างดาวเทียมผ่าน; ถ้าหาไม่เจอให้ sudo reboot",
            ]
        elif "no device" in joined or ("not found" in joined and "rtl" in joined):
            causes.append("❌ หา RTL-SDR ไม่เจอตอนบันทึก")
            actions.append("ตรวจสาย USB / ใช้พอร์ต USB 3 สีฟ้า / ใช้ adapter ไฟที่จ่ายพอ (Pi 5 ควร 5V 5A)")
        elif "unknown" in joined or "invalid" in joined:
            causes.append("❌ SatDump ไม่รู้จัก option บางตัวในคำสั่ง record")
            actions.append("ส่งบรรทัดที่ขึ้นต้นด้วย ! ด้านบนมาให้ดู เพื่อแก้ชื่อ option ให้ตรงกับเวอร์ชัน SatDump")
        if s["pll_unlocked"] > 3:
            add(f"  ! PLL not locked {s['pll_unlocked']} ครั้ง")
            causes.append("⚠️ จูนเนอร์รายงาน PLL not locked หลายครั้ง — อาจร้อนเกิน หรือไฟเลี้ยง USB ไม่พอ")
            actions.append("ระบายความร้อน RTL-SDR และใช้ adapter ไฟที่จ่ายพอ")

    bbs = [f for f in pdir.glob("baseband*") if f.is_file()]
    bb = max(bbs, key=lambda f: f.stat().st_size) if bbs else None
    a = None
    if bb is None:
        if success:
            add("  ไฟล์ IQ ถูกลบแล้วเพราะถอดรหัสสำเร็จ (ปกติ)")
        else:
            add("  ไม่มีไฟล์ IQ")
            if not causes:
                causes.append("❌ ไม่มีไฟล์ IQ — บันทึกไม่ได้ หรือไฟล์ถูกลบไปแล้ว (เก่ากว่า keep_failed_baseband_days)")
    else:
        rec_s = bb.stat().st_size / (2 * sr)
        add(f"  ไฟล์: {bb.name} {bb.stat().st_size / 1e6:.4f} MB = บันทึกได้ {rec_s / 60:.4f} นาที")
        if pass_s and rec_s < 0.7 * pass_s:
            causes.append(f"⚠️ บันทึกได้แค่ {rec_s / 60:.4f} จาก {pass_s / 60:.4f} นาที — "
                          "เริ่มช้า ถูกหยุดกลางคัน หรือ service รีสตาร์ตระหว่างรอบ")
            actions.append("อย่าหยุด/รีสตาร์ต service หรือรัน selftest ในช่วงที่ดาวเทียมผ่าน (ดูเวลาด้วย meteor_rx.py list)")

        # ---------- [2] สัญญาณใน IQ
        add("\n[2] สัญญาณในไฟล์ IQ")
        a = analyze_iq(bb, fmt, sr)
        if a is None:
            add("  วิเคราะห์ไม่ได้ (ไฟล์สั้นเกินไปหรือรูปแบบไม่รองรับ)")
        else:
            t0 = dt.datetime.fromtimestamp(bb.stat().st_mtime, dt.timezone.utc) - dt.timedelta(seconds=a["duration_s"])
            els = elevations(summary, cfg, t0, a["times"]) if summary else None
            a["els"] = els

            def el_at(t):
                if not els:
                    return ""
                i = int(np.argmin(np.abs(a["times"] - t)))
                return f" (มุมเงยขณะนั้น {els[i]:.4f}°)"

            add(f"  RMS {a['rms']:.4f}   อิ่มตัว (clipping) {a['clip_pct']:.4f}%")
            add(f"  แถบ LRPT ตรงกลาง (±60 kHz): สูงกว่า noise สูงสุด {a['center_max_db']:.4f} dB "
                f"ที่นาทีที่ {a['center_max_t'] / 60:.4f}{el_at(a['center_max_t'])}")
            add(f"  สัญญาณกว้างที่แรงที่สุดในทั้งย่าน: {a['best_db']:.4f} dB "
                f"ที่ {(float(freq_mhz or 0) * 1e6 + a['best_offset_hz']) / 1e6:.4f} MHz "
                f"(เยื้องจากกลาง {a['best_offset_hz'] / 1e3:.4f} kHz)")
            if a["spurs"]:
                top = ", ".join(f"{s[0] / 1e3:+.1f} kHz ({s[1]:.1f} dB)" for s in a["spurs"][:5])
                add(f"  ยอดรบกวนแคบ (spur) {len(a['spurs'])} จุด: {top}")

            if a["clip_pct"] > 1:
                causes.append(f"⚠️ สัญญาณอิ่มตัว {a['clip_pct']:.4f}% — gain สูงเกิน หรือมีสถานีวิทยุ FM แรงๆ ใกล้ๆ")
                actions.append("ลด gain ใน config.yaml ทีละขั้น (36.4 → 32.8 → 28.0) และ/หรือใส่ FM band-stop filter (88–108 MHz)")
            elif a["rms"] < 3:
                causes.append(f"⚠️ ระดับสัญญาณต่ำมาก (RMS {a['rms']:.4f}) — gain ต่ำ หรือเสาอากาศ/สายไม่ได้ต่อ")
                actions.append("ตรวจขั้วต่อเสา–สาย–SDR และลองเพิ่ม gain (40.2 / 42.1)")

            off = a["best_offset_hz"]
            strong_far = a["best_db"] >= SIG_FOUND_DB and abs(off) > 25e3
            far_signal = strong_far and abs(off) <= MAX_OFFSET_HZ      # METEOR ที่ความถี่ RTL-SDR คลาด
            if strong_far and not far_signal:                         # ไกลเกินกว่าจะเป็น METEOR
                add(f"  ℹ️ พบสัญญาณอื่นที่ {(float(freq_mhz or 0) * 1e6 + off) / 1e6:.4f} MHz "
                    f"(ห่าง {off / 1e3:.4f} kHz) — ไกลเกินกว่าจะเป็น METEOR ที่ความถี่คลาด "
                    "น่าจะเป็นดาวเทียมดวงอื่นหรือสัญญาณรบกวน ไม่ได้ใช้ตัดสินผล")
            add(f"  ที่ความถี่ที่ตั้ง (±25 kHz): สูงกว่า noise สูงสุด {a['near_db']:.4f} dB "
                f"ที่นาทีที่ {a['near_t'] / 60:.4f}{el_at(a['near_t'])}")
            if a["near_db"] < SIG_WEAK_DB and not far_signal:
                causes.append("❌ ไม่พบสัญญาณ LRPT ในไฟล์ IQ — ปัญหาอยู่ที่การรับสัญญาณ ไม่ใช่การถอดรหัส")
                actions += [
                    "ตรวจว่าดาวเทียมยังส่งที่ความถี่นี้ (อาจย้ายไป 137.1 MHz) แล้วแก้ frequency_hz",
                    "ตรวจเสาอากาศ: ออกแบบสำหรับ 137 MHz, ตั้งในที่โล่งเห็นฟ้ากว้าง, ห่างจากอาคาร/ไฟฟ้า",
                    "ถ้าสายนำสัญญาณยาวเกิน ~5 เมตร ให้ใช้ LNA ที่เสา + เปิด bias_tee",
                ]
            elif a["near_db"] < SIG_FOUND_DB and not far_signal:
                causes.append(f"⚠️ สัญญาณอ่อน (สูงกว่า noise เพียง {a['near_db']:.4f} dB) — ถอดรหัสได้ยาก")
                actions += ["เลือกรับเฉพาะรอบมุมเงยสูง (เพิ่ม min_max_elevation เป็น 35–40)",
                            "ปรับตำแหน่ง/ทิศเสา, ลดความยาวสาย, เพิ่ม LNA"]
            else:
                add("  ✅ พบสัญญาณที่น่าจะเป็น LRPT")
            if far_signal:   # Doppler ไม่เกิน ±3.5 kHz จึงไม่ใช่สาเหตุ
                ppm = off / (float(freq_mhz or 137.9) * 1e6) * 1e6
                causes.append(f"❌ สัญญาณอยู่เยื้องจากความถี่ที่ตั้ง {off / 1e3:.4f} kHz (≈ {ppm:.4f} ppm)")
                actions.append(f"ถ้าเยื้องเท่าเดิมทุกรอบ แปลว่า RTL-SDR คลาด: ใส่ extra_record_args: "
                               f"[\"--ppm_correction\", \"{round(ppm)}\"] หรือปรับ frequency_hz")
            if len(a["spurs"]) >= 5:
                causes.append(f"⚠️ มีสัญญาณรบกวนแคบ {len(a['spurs'])} จุด — มักมาจากคอมพิวเตอร์ สาย USB หรือ adapter ไฟ")
                actions.append("ใช้สาย USB ต่อพ่วงให้ SDR ห่าง Pi, ใส่ ferrite ที่สาย, ย้ายเสาให้ห่างอุปกรณ์ไฟฟ้า")

            title = f"{sat_name}  {pdir.name}  max el {_fmt(max_el, ' deg', 1)}"
            wf = render_waterfall(a, pdir / "waterfall.png", title, sr, float(freq_mhz or 0) * 1e6, els)
            add(f"  ภาพ waterfall: {wf}")

    # ---------- [3] การถอดรหัส
    add("\n[3] การถอดรหัส (SatDump)")
    if not dec:
        add("  ไม่ได้สั่งถอดรหัส")
    for s in dec:
        add(f"  {s['pipeline']}: Peak SNR {_fmt(s['peak_snr'], ' dB')}  "
            f"Viterbi sync {_fmt(None if s['vit_sync'] is None else s['vit_sync'] * 100, '%')}  "
            f"Deframer sync {_fmt(None if s['dfr_sync'] is None else s['dfr_sync'] * 100, '%')}  "
            f"BER ต่ำสุด {_fmt(s['min_ber'])}")
        for e in s["errors"]:
            add(f"  ! {e}")
        if any(re.search(OPTION_ERR, e, re.I) for e in s["errors"]):
            causes.append(f"❌ SatDump ไม่รู้จัก option ในคำสั่งถอดรหัส {s['pipeline']}")
            actions.append("ส่งบรรทัด ! ด้านบนมาให้ดู เพื่อแก้ extra_decode_args หรือ option")
    synced = any((s["vit_sync"] or 0) > 0 for s in dec)
    signal_ok = a is not None and max(a["near_db"], a["best_db"]) >= SIG_FOUND_DB
    if dec and signal_ok and not synced:
        causes.append("❌ มีสัญญาณแต่ Viterbi ไม่ sync เลย — โหมด/ความถี่ไม่ตรง หรือ SNR ไม่พอ")
        actions += ["ดูว่าดาวเทียมใช้โหมด 72k หรือ 80k ช่วงนี้ (เว็บติดตามสถานะ Meteor) แล้วตั้ง pipeline ให้ตรง",
                    "ลองถอดซ้ำด้วยคำสั่ง meteor_rx.py decode กับไฟล์ IQ นี้หลังแก้ค่า"]
    if dec and all(s["peak_snr"] is None and s["vit_sync"] is None for s in dec) and dec[0]["lines"] < 3:
        causes.append("⚠️ log การถอดรหัสแทบว่าง — SatDump อาจจบทันทีโดยไม่ประมวลผล")
        actions.append("รัน satdump คำสั่งในส่วน [3] เองใน terminal เพื่อดูข้อความเต็ม")

    # ---------- [4] ภาพที่ได้
    add("\n[4] ไฟล์ผลลัพธ์")
    min_b = cfg["satdump"]["min_image_bytes"]
    imgs = sorted(p for p in pdir.rglob("*") if p.suffix.lower() in (".png", ".jpg") and p.name != "waterfall.png")
    cadus = list(pdir.rglob("*.cadu"))
    for c in cadus:
        add(f"  {c.relative_to(pdir)}: {c.stat().st_size / 1e6:.4f} MB")
    small = [p for p in imgs if p.stat().st_size < min_b]
    add(f"  ภาพทั้งหมด {len(imgs)} ไฟล์ (ผ่านเกณฑ์ {len(imgs) - len(small)}, เล็กกว่าเกณฑ์ {min_b} ไบต์ {len(small)})")
    if small and not success:
        causes.append(f"⚠️ ได้ภาพ {len(small)} ไฟล์แต่เล็กกว่าเกณฑ์ — ถอดได้บางส่วนแต่สั้นมาก")
        actions.append("ดูภาพใน decoded_*; ถ้าใช้ได้ ลด min_image_bytes ใน config.yaml")
    if synced and not imgs and not success:
        causes.append("⚠️ Viterbi sync ได้บางช่วงแต่ไม่ได้ภาพ — ข้อมูลน้อยเกินกว่าจะประกอบเป็นภาพ")

    if max_el is not None and max_el < 30:
        causes.append(f"⚠️ รอบนี้มุมเงยต่ำ ({max_el:.4f}°) — สัญญาณอ่อนเป็นปกติ ไม่ควรใช้ตัดสินระบบ")

    # ---------- สรุป
    add("\n==== สรุปสาเหตุ ====")
    if success and not causes:
        add("✅ รอบนี้สำเร็จ ไม่พบปัญหา")
    elif not causes:
        add("ไม่พบสาเหตุที่ชัดเจน — ส่ง diagnosis.txt และ waterfall.png มาให้ดู")
    for c in dict.fromkeys(causes):      # ตัดข้อความซ้ำ
        add(c)
    if actions:
        add("\n==== สิ่งที่ควรทำต่อ ====")
        for i, act in enumerate(dict.fromkeys(actions), 1):
            add(f"{i}. {act}")
    if bb is not None:
        add(f"\nถอดรหัสไฟล์นี้ซ้ำหลังแก้ค่า:\n  ./venv/bin/python meteor_rx.py decode {bb} --sat \"{sat_name}\"")

    text = "\n".join(rep)
    (pdir / "diagnosis.txt").write_text(text + "\n", encoding="utf-8")
    wf = pdir / "waterfall.png"
    return text, wf if wf.exists() else None


# ============================================================ ตารางสรุปทุกรอบ
NEAR_RE = re.compile(r"ที่ความถี่ที่ตั้ง \(±25 kHz\): สูงกว่า noise สูงสุด (-?\d+(?:\.\d+)?) dB")


def _table_row(d: Path) -> dict:
    s = json.loads((d / "summary.json").read_text(encoding="utf-8")) if (d / "summary.json").exists() else {}
    secs = parse_log((d / "satdump.log").read_text(errors="ignore")) if (d / "satdump.log").exists() else []
    dec = [x for x in secs if x["kind"] == "decode"]
    rec_errors = " ".join(e for x in secs if x["kind"] == "record" for e in x["errors"]).lower()
    diag = (d / "diagnosis.txt").read_text(encoding="utf-8") if (d / "diagnosis.txt").exists() else ""
    near = NEAR_RE.search(diag)
    if s.get("success"):
        note = f"ได้ภาพ ({s.get('pipeline')})"
    elif "usb_claim" in rec_errors or "could not open" in rec_errors:
        note = "บันทึกไม่ได้: SDR ไม่ว่าง"
    elif not any(d.glob("baseband*")) and not dec:
        note = "ไม่มีไฟล์ IQ / ไม่ได้ถอดรหัส"
    elif diag and near:
        causes = diag.split("==== สรุปสาเหตุ ====")[-1].split("==== สิ่งที่ควรทำต่อ ====")[0].strip().splitlines()
        main_cause = next((c for c in causes if c.startswith("❌")), causes[0] if causes else "-")  # ❌ ก่อน ⚠️
        note = re.sub(r"^[❌⚠️✅\s]+", "", main_cause)[:48]
    else:
        note = f"ยังไม่ได้วิเคราะห์ → diagnose.py passes/{d.name}"
    return {
        "name": d.name,
        "el": s.get("max_elevation_deg"),
        "ok": "✅" if s.get("success") else "❌" if s else "?",
        "signal": float(near.group(1)) if near else None,
        "peak": max((x["peak_snr"] for x in dec if x["peak_snr"] is not None), default=None),
        "vit": max((x["vit_sync"] for x in dec if x["vit_sync"] is not None), default=None),
        "note": note,
    }


def summary_table(cfg: dict) -> None:
    root = m.resolve(cfg["storage"]["passes_dir"])
    dirs = sorted([d for d in root.iterdir() if d.is_dir()]) if root.exists() else []
    if not dirs:
        print("ยังไม่มีรอบที่บันทึกไว้")
        return
    print(f"{'รอบ':<30} {'มุมเงย':>9} {'ผล':^4} {'สัญญาณ':>8} {'PeakSNR':>8} {'Viterbi':>8}  หมายเหตุ")
    for d in dirs:
        r = _table_row(d)
        sig = "-" if r["signal"] is None else f"{r['signal']:.4f}"
        peak = "-" if r["peak"] is None else f"{r['peak']:.4f}"
        vit = "-" if r["vit"] is None else f"{r['vit'] * 100:.1f}%"
        el = "-" if r["el"] is None else f"{r['el']:.4f}°"
        print(f"{r['name']:<30} {el:>9} {r['ok']:^4} {sig:>8} {peak:>8} {vit:>8}  {r['note']}")
    print("\nสัญญาณ = dB ที่สูงกว่า noise ที่ความถี่ดาวเทียม (ต่ำกว่า 1.5 = ไม่พบ, 4 ขึ้นไป = ชัด มักถอดได้)")


def main() -> None:
    ap = argparse.ArgumentParser(description="วิเคราะห์ปัญหาการรับภาพ METEOR")
    ap.add_argument("folder", nargs="?", help="โฟลเดอร์ของรอบ (ค่าเริ่มต้น: รอบล่าสุด)")
    ap.add_argument("-c", "--config", default=str(m.BASE_DIR / "config.yaml"))
    ap.add_argument("--all", action="store_true", help="ตารางสรุปทุกรอบ")
    ap.add_argument("--send-line", action="store_true", help="ส่งผลวิเคราะห์ + waterfall เข้า LINE")
    args = ap.parse_args()

    m.setup_logging()
    cfg = m.load_config(Path(args.config))
    if args.all:
        summary_table(cfg)
        return

    if args.folder:
        pdir = Path(args.folder).resolve()
    else:
        root = m.resolve(cfg["storage"]["passes_dir"])
        dirs = [d for d in root.iterdir() if d.is_dir()] if root.exists() else []
        if not dirs:
            raise SystemExit("ยังไม่มีรอบที่บันทึกไว้ในโฟลเดอร์ passes")
        pdir = max(dirs, key=lambda d: d.stat().st_mtime)
    if not pdir.is_dir():
        raise SystemExit(f"ไม่พบโฟลเดอร์ {pdir}")

    print("กำลังวิเคราะห์ (ไฟล์ IQ ใหญ่อาจใช้เวลา 10–60 วินาที) ...\n", flush=True)
    text, wf = diagnose(pdir, cfg)
    print(text)

    if args.send_line:
        msgs = [{"type": "text", "text": "🔎 ผลวิเคราะห์\n" + text[:4800]}]
        if wf:
            img = m.publish_image(cfg, wf, f"{pdir.name}_waterfall")
            if img:
                msgs.append(img)
        m.line_send(cfg, msgs)


if __name__ == "__main__":
    main()
