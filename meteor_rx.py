#!/usr/bin/env python3
"""
METEOR-M LRPT Auto Receiver for Raspberry Pi 5
  - คำนวณรอบที่ดาวเทียมผ่าน (skyfield + TLE จาก CelesTrak)
  - บันทึก IQ ด้วย `satdump record` ระหว่างที่ดาวเทียมผ่าน
  - ถอดรหัสด้วย SatDump (ลองไปป์ไลน์สำรองอัตโนมัติถ้าไม่สำเร็จ)
  - แจ้งเตือนเข้า LINE Official Account (Messaging API)

คำสั่ง:
  python meteor_rx.py run                       # โหมดอัตโนมัติ (ใช้กับ systemd)
  python meteor_rx.py list                      # แสดงรอบที่จะรับ
  python meteor_rx.py update-tle                # อัปเดต TLE ทันที
  python meteor_rx.py test-line                 # ส่งข้อความทดสอบเข้า LINE
  python meteor_rx.py notify-next               # ส่งข้อความ "รอบถัดไป" เข้า LINE ทันที
  python meteor_rx.py gallery                   # สร้างหน้าเว็บแกลเลอรีใหม่
  python meteor_rx.py export [passes/<รอบ>]     # ส่งข้อมูลไประบบวิเคราะห์ทันที / ส่งงานที่ค้าง
  python meteor_rx.py now --sat "METEOR-M2 3" --duration 60   # ทดสอบบันทึกทันที
  python meteor_rx.py decode FILE --sat "METEOR-M2 3"         # ถอดรหัสไฟล์ IQ ที่มีอยู่
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import logging.handlers
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from skyfield.api import EarthSatellite, load, wgs84

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
TLE_FILE = DATA_DIR / "tle.txt"
LOG_FILE = DATA_DIR / "meteor-rx.log"

log = logging.getLogger("meteor-rx")
STOP = threading.Event()
DECODE_LOCK = threading.Semaphore(1)  # ถอดรหัสทีละงาน เพื่อไม่ให้ CPU แย่งกับการบันทึก
CURRENT_PROCS: set[subprocess.Popen] = set()
PROCS_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# พื้นฐาน
# ---------------------------------------------------------------------------
def setup_logging(verbose: bool = False) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    fh = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.handlers[:] = [sh, fh]


def load_config(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    st = cfg["station"]
    if not (-90 <= st["latitude"] <= 90 and -180 <= st["longitude"] <= 180):
        raise SystemExit("config.yaml: พิกัดสถานีไม่ถูกต้อง")
    return cfg


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def local(t: dt.datetime) -> dt.datetime:
    return t.astimezone()  # ใช้เขตเวลาของระบบ (ตั้งเป็น Asia/Bangkok)


def resolve(p: str | Path) -> Path:
    p = Path(p)
    return p if p.is_absolute() else BASE_DIR / p


def enabled_sats(cfg: dict) -> list[dict]:
    return [s for s in cfg["satellites"] if s.get("enabled", True)]


def find_sat(cfg: dict, name: str) -> dict:
    for s in cfg["satellites"]:
        if s["name"].lower() == name.lower():
            return s
    raise SystemExit(f"ไม่พบดาวเทียมชื่อ '{name}' ใน config.yaml")


def stop_wait(seconds: float) -> bool:
    """รอแบบหยุดกลางคันได้ คืนค่า True ถ้าได้รับสัญญาณให้หยุด"""
    return STOP.wait(max(0.0, seconds))


# ---------------------------------------------------------------------------
# TLE
# ---------------------------------------------------------------------------
TLE_RETRY_AFTER = dt.timedelta(hours=1)
_tle_next_try: dt.datetime | None = None


def http_get(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "meteor-rx/1.0 (Raspberry Pi)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


# แหล่ง TLE สำรอง ใช้เมื่อ CelesTrak ล่ม (เช่น HTTP 503) — ตั้งเองได้ใน config: tle.fallback_urls
TLE_FALLBACK_URLS = ["https://db.satnogs.org/api/tle/?norad_cat_id={catnr}&format=json"]
LAST_TLE_SOURCES: dict[str, str] = {}      # ชื่อดาวเทียม → แหล่งที่ได้ TLE ล่าสุด
LAST_TLE_ERRORS: list[Exception] = []      # error ของการดาวน์โหลดครั้งล่าสุด (ใช้ใน selftest)


def _tle_checksum_ok(line: str) -> bool:
    line = line.rstrip()
    if len(line) < 69 or not line[68].isdigit():
        return False
    total = sum(int(c) if c.isdigit() else (1 if c == "-" else 0) for c in line[:68])
    return total % 10 == int(line[68])


def parse_tle_response(text: str, norad_id: int) -> tuple[str, str]:
    """รับได้ทั้งแบบข้อความ 3 บรรทัด (CelesTrak) และ JSON (SatNOGS) — ตรวจเลขดาวเทียมและ checksum"""
    t = text.lstrip()
    if t.startswith(("[", "{")):
        data = json.loads(t)
        if isinstance(data, list):
            if not data:
                raise ValueError("ไม่มีข้อมูล TLE")
            data = data[0]
        l1, l2 = data["tle1"].rstrip(), data["tle2"].rstrip()
    else:
        lines = [l.rstrip() for l in text.splitlines() if l.strip()]
        l1 = next(l for l in lines if l.startswith("1 "))
        l2 = next(l for l in lines if l.startswith("2 "))
    if not (l1.startswith("1 ") and l2.startswith("2 ")):
        raise ValueError("รูปแบบ TLE ไม่ถูกต้อง")
    if int(l1[2:7]) != int(norad_id) or int(l2[2:7]) != int(norad_id):
        raise ValueError(f"TLE เป็นของดาวเทียมอื่น ({l1[2:7].strip()})")
    if not (_tle_checksum_ok(l1) and _tle_checksum_ok(l2)):
        raise ValueError("checksum ของ TLE ไม่ถูกต้อง")
    return l1, l2


def _source_name(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc
    return {"celestrak.org": "CelesTrak", "db.satnogs.org": "SatNOGS"}.get(host, host)


def update_tle(cfg: dict, force: bool = False) -> Path:
    max_age = cfg["tle"]["max_age_hours"] * 3600
    global _tle_next_try
    if not force and TLE_FILE.exists() and time.time() - TLE_FILE.stat().st_mtime < max_age:
        return TLE_FILE
    if not force and TLE_FILE.exists() and _tle_next_try and utcnow() < _tle_next_try:
        return TLE_FILE                       # เพิ่งดาวน์โหลดไม่สำเร็จ — ใช้ไฟล์เดิมไปก่อน

    urls = [cfg["tle"]["url"], *cfg["tle"].get("fallback_urls", TLE_FALLBACK_URLS)]
    LAST_TLE_SOURCES.clear()
    LAST_TLE_ERRORS.clear()
    fetched: dict[int, str] = {}
    for sat in enabled_sats(cfg):
        for url_t in urls:
            url = url_t.format(catnr=sat["norad_id"])
            try:
                l1, l2 = parse_tle_response(http_get(url), sat["norad_id"])
            except Exception as e:  # noqa: BLE001
                LAST_TLE_ERRORS.append(e)
                log.warning("ดาวน์โหลด TLE ของ %s จาก %s ไม่สำเร็จ: %s", sat["name"], _source_name(url), e)
                continue
            fetched[int(sat["norad_id"])] = f"{sat['name']}\n{l1}\n{l2}"
            LAST_TLE_SOURCES[sat["name"]] = _source_name(url)
            log.info("อัปเดต TLE: %s (จาก %s)", sat["name"], _source_name(url))
            break

    wanted = [int(s["norad_id"]) for s in enabled_sats(cfg)]
    if fetched:
        # รวมกับของเดิม: ดวงที่ดาวน์โหลดไม่ได้ใช้ TLE เดิมไปก่อน
        old = {}
        if TLE_FILE.exists():
            lines = [l.rstrip() for l in TLE_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
            for i in range(0, len(lines) - 2, 3):
                old[int(lines[i + 1][2:7])] = "\n".join(lines[i:i + 3])
        blocks = [fetched.get(n) or old.get(n) for n in wanted]
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        TLE_FILE.write_text("\n".join(b for b in blocks if b) + "\n", encoding="utf-8")
    if len(fetched) == len(wanted):
        _tle_next_try = None
        return TLE_FILE
    _tle_next_try = utcnow() + TLE_RETRY_AFTER
    if TLE_FILE.exists():
        log.warning("ใช้ TLE เดิมที่เก็บไว้สำหรับดวงที่ดาวน์โหลดไม่ได้ (ไฟล์อายุ %.4f ชม.)",
                    (time.time() - TLE_FILE.stat().st_mtime) / 3600)
    else:
        raise RuntimeError("ไม่มี TLE ให้ใช้ — ตรวจการเชื่อมต่ออินเทอร์เน็ต")
    return TLE_FILE


def load_tle(ts) -> dict[int, EarthSatellite]:
    lines = [l.rstrip() for l in TLE_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
    sats = {}
    for i in range(0, len(lines) - 2, 3):
        name, l1, l2 = lines[i], lines[i + 1], lines[i + 2]
        sats[int(l1[2:7])] = EarthSatellite(l1, l2, name, ts)
    return sats


# ---------------------------------------------------------------------------
# คำนวณรอบที่ผ่าน
# ---------------------------------------------------------------------------
TLE_WARN_DAYS = 7


@dataclass
class Pass:
    sat: dict
    aos: dt.datetime
    los: dt.datetime
    tca: dt.datetime
    max_el: float
    extra: dict = field(default_factory=dict)

    @property
    def pid(self) -> str:
        return f"{local(self.aos):%Y-%m-%d_%H%M}_{self.sat['name'].replace(' ', '-')}"

    def describe(self) -> str:
        return (f"{self.sat['name']:<12} {local(self.aos):%d/%m %H:%M:%S} → {local(self.los):%H:%M:%S} "
                f"สูงสุด {self.max_el:.4f}° ({(self.los - self.aos).total_seconds() / 60:.4f} นาที)")


def predict(cfg: dict, start: dt.datetime | None = None) -> list[Pass]:
    ts = load.timescale()
    st = cfg["station"]
    station = wgs84.latlon(st["latitude"], st["longitude"], elevation_m=st.get("altitude_m", 0))
    pc = cfg["passes"]
    start = start or utcnow()
    t0 = ts.from_datetime(start)
    t1 = ts.from_datetime(start + dt.timedelta(hours=pc["lookahead_hours"]))
    tles = load_tle(ts)
    for s_ in tles.values():
        age_d = float(ts.from_datetime(start) - s_.epoch)
        if age_d > TLE_WARN_DAYS:
            log.warning("TLE ของ %s เก่า %.4f วัน — เวลารอบอาจคลาด ต่ออินเทอร์เน็ตเพื่ออัปเดต", s_.name, age_d)

    result: list[Pass] = []
    for sat_cfg in enabled_sats(cfg):
        sat = tles.get(int(sat_cfg["norad_id"]))
        if sat is None:
            log.warning("ไม่มี TLE ของ %s", sat_cfg["name"])
            continue
        times, events = sat.find_events(station, t0, t1, altitude_degrees=pc["record_from_elevation"])
        cur: dict | None = None
        for t, ev in zip(times, events):
            when = t.utc_datetime()
            if ev == 0:  # ขึ้น
                cur = {"aos": when, "tca": when, "max_el": -90.0}
            elif ev == 1:  # จุดสูงสุด
                if cur is None:  # รอบที่กำลังผ่านอยู่ตอนเริ่มคำนวณ
                    cur = {"aos": start, "tca": when, "max_el": -90.0}
                el = (sat - station).at(t).altaz()[0].degrees
                if el > cur["max_el"]:
                    cur["max_el"], cur["tca"] = float(el), when
            elif ev == 2 and cur is not None:  # ตก
                if cur["max_el"] >= pc["min_max_elevation"]:
                    result.append(Pass(sat_cfg, cur["aos"], when, cur["tca"], cur["max_el"]))
                cur = None
    return choose_passes(result, pc["min_gap_seconds"])


def choose_passes(passes: list[Pass], gap_s: int) -> list[Pass]:
    """SDR มีตัวเดียว: ถ้ารอบทับกัน เลือกรอบที่มุมเงยสูงกว่า"""
    chosen: list[Pass] = []
    for p in sorted(passes, key=lambda x: x.aos):
        if chosen and p.aos < chosen[-1].los + dt.timedelta(seconds=gap_s):
            if p.max_el > chosen[-1].max_el:
                log.debug("รอบทับกัน เลือก %s แทน %s", p.sat["name"], chosen[-1].sat["name"])
                chosen[-1] = p
            continue
        chosen.append(p)
    return chosen


# ---------------------------------------------------------------------------
# เรียกใช้โปรแกรมภายนอก
# ---------------------------------------------------------------------------
def run_proc(cmd: list[str], logfile: Path, timeout: float) -> int:
    log.info("รัน: %s", " ".join(cmd))
    with open(logfile, "a", encoding="utf-8") as lf:
        lf.write(f"\n$ {' '.join(cmd)}\n")
        lf.flush()
        proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT)
        with PROCS_LOCK:
            CURRENT_PROCS.add(proc)
        deadline = time.monotonic() + timeout
        try:
            while proc.poll() is None:
                if STOP.is_set() or time.monotonic() > deadline:
                    log.warning("หยุดโปรเซส (%s)", "ได้รับคำสั่งหยุด" if STOP.is_set() else "หมดเวลา")
                    proc.terminate()
                    try:
                        proc.wait(15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    break
                time.sleep(1)
        finally:
            with PROCS_LOCK:
                CURRENT_PROCS.discard(proc)
    return proc.returncode if proc.returncode is not None else -1


def free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / 1e9


# ---------------------------------------------------------------------------
# บันทึก / ถอดรหัส
# ---------------------------------------------------------------------------
def record(cfg: dict, sat: dict, out_dir: Path, seconds: int) -> Path | None:
    sdr = cfg["sdr"]
    out_dir.mkdir(parents=True, exist_ok=True)
    need_gb = seconds * sdr["samplerate"] * 2 / 1e9  # IQ 8-bit = 2 ไบต์ต่อ sample
    have = free_gb(out_dir)
    if have - need_gb < cfg["storage"]["min_free_gb"]:
        log.error("พื้นที่ไม่พอ: เหลือ %.4f GB ต้องใช้ประมาณ %.4f GB", have, need_gb)
        return None

    base = out_dir / "baseband"
    cmd = [cfg["satdump"]["binary"], "record", str(base),
           "--source", sdr["source"],
           "--samplerate", str(int(sdr["samplerate"])),
           "--frequency", str(int(sat["frequency_hz"])),
           "--gain", str(sdr["gain"]),
           "--baseband_format", sdr["baseband_format"],
           "--timeout", str(int(seconds))]
    if sdr.get("bias_tee"):
        cmd.append("--bias")
    cmd += [str(a) for a in sdr.get("extra_record_args", [])]

    log.info("เริ่มบันทึก %s %.4f MHz นาน %d วินาที (ไฟล์ประมาณ %.4f GB)",
             sat["name"], sat["frequency_hz"] / 1e6, seconds, need_gb)
    run_proc(cmd, out_dir / "satdump.log", timeout=seconds + 120)

    files = [f for f in out_dir.glob("baseband*") if f.is_file()]
    if not files:
        log.error("ไม่พบไฟล์ IQ หลังบันทึก — ดู %s", out_dir / "satdump.log")
        return None
    bb = max(files, key=lambda f: f.stat().st_size)
    log.info("บันทึกเสร็จ: %s (%.4f MB)", bb.name, bb.stat().st_size / 1e6)
    return bb


def find_images(folder: Path, min_bytes: int) -> list[Path]:
    if not folder.exists():
        return []
    imgs = [p for p in folder.rglob("*") if p.suffix.lower() in (".png", ".jpg", ".jpeg")]
    return sorted([p for p in imgs if p.stat().st_size >= min_bytes], key=lambda p: p.stat().st_size, reverse=True)


def decode(cfg: dict, sat: dict, bb: Path, out_dir: Path) -> tuple[str | None, Path | None, list[Path]]:
    sdr, sd = cfg["sdr"], cfg["satdump"]
    for pipe in [sat["pipeline"], *sat.get("fallback_pipelines", [])]:
        if STOP.is_set():
            break
        dec_dir = out_dir / f"decoded_{pipe}"
        cmd = [sd["binary"], pipe, "baseband", str(bb), str(dec_dir),
               "--samplerate", str(int(sdr["samplerate"])),
               "--baseband_format", sdr["baseband_format"],
               "--dc_block"]
        cmd += [str(a) for a in sdr.get("extra_decode_args", [])]
        log.info("ถอดรหัสด้วย %s", pipe)
        run_proc(cmd, out_dir / "satdump.log", timeout=sd["decode_timeout_seconds"])
        imgs = find_images(dec_dir, sd["min_image_bytes"])
        if imgs:
            log.info("ถอดรหัสสำเร็จด้วย %s ได้ %d ภาพ", pipe, len(imgs))
            return pipe, dec_dir, imgs
        log.warning("%s ไม่ได้ภาพ", pipe)
    return None, None, []


def pick_best_image(imgs: list[Path]) -> Path:
    # ภาพผสมสี (composite) มักดูง่ายที่สุด ถ้าไม่มีใช้ภาพใหญ่สุด
    for key in ("221", "natural", "rgb", "msa", "avhrr_3a"):
        for p in imgs:
            if key in p.name.lower():
                return p
    return imgs[0]


# ---------------------------------------------------------------------------
# LINE Messaging API
# ---------------------------------------------------------------------------
LINE_API = "https://api.line.me/v2/bot/message"


def line_send(cfg: dict, messages: list[dict], attempts: int = 3) -> bool:
    lc = cfg.get("line", {})
    if not lc.get("enabled"):
        return False
    token = lc.get("channel_access_token", "")
    if not token or token.startswith("ใส่_"):
        log.error("LINE: ยังไม่ได้ใส่ channel_access_token ใน config.yaml")
        return False
    if lc.get("mode", "push") == "broadcast":
        url, body = f"{LINE_API}/broadcast", {"messages": messages[:5]}
    else:
        to = lc.get("to", "")
        if not to or to.startswith("ใส่_"):
            log.error("LINE: ยังไม่ได้ใส่ 'to' (User ID) ใน config.yaml")
            return False
        url, body = f"{LINE_API}/push", {"to": to, "messages": messages[:5]}

    data = json.dumps(body).encode("utf-8")
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                log.info("LINE: ส่งแล้ว (HTTP %s)", r.status)
                return True
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            log.error("LINE: HTTP %s %s", e.code, detail)
            if e.code < 500 and e.code != 429:
                return False  # ข้อมูลผิด เช่น token/ID ไม่ถูก ไม่ต้องลองซ้ำ
        except Exception as e:  # noqa: BLE001
            log.error("LINE: ส่งไม่สำเร็จ (ครั้งที่ %d): %s", attempt, e)
        if attempt < attempts:
            time.sleep(10 * attempt)
    return False


def publish_image(cfg: dict, img: Path, pid: str) -> dict | None:
    """ย่อภาพเป็น JPEG แล้ววางในโฟลเดอร์ public เพื่อให้ LINE ดึงผ่าน HTTPS"""
    lc = cfg["line"]
    base_url = (lc.get("public_base_url") or "").rstrip("/")
    if not base_url:
        return None
    if not base_url.startswith("https://"):
        log.warning("LINE: public_base_url ต้องเป็น https:// — ข้ามการส่งภาพ")
        return None
    try:
        from PIL import Image
    except ImportError:
        log.warning("ไม่มี Pillow — ข้ามการส่งภาพ")
        return None
    pub = resolve(lc.get("public_dir", "public"))
    pub.mkdir(parents=True, exist_ok=True)
    full, prev = pub / f"{pid}.jpg", pub / f"{pid}_preview.jpg"
    with Image.open(img) as im:
        im = im.convert("RGB")
        a = im.copy()
        a.thumbnail((2048, 2048))
        a.save(full, "JPEG", quality=85)   # LINE: ภาพหลักไม่เกิน 10 MB
        b = im.copy()
        b.thumbnail((480, 480))
        b.save(prev, "JPEG", quality=80)   # LINE: ภาพตัวอย่างไม่เกิน 1 MB
    return {"type": "image",
            "originalContentUrl": f"{base_url}/{full.name}",
            "previewImageUrl": f"{base_url}/{prev.name}"}


def notify(cfg: dict, p: Pass, ok: bool, pipe: str | None, imgs: list[Path], out_dir: Path,
           diag: tuple[str, Path | None] | None = None) -> None:
    lc = cfg.get("line", {})
    if not ok and not lc.get("notify_on_failure"):
        return
    head = "🛰️ รับภาพดาวเทียมสำเร็จ" if ok else "⚠️ รับภาพดาวเทียมไม่สำเร็จ"
    lines = [head,
             f"ดาวเทียม: {p.sat['name']}",
             f"เวลา: {local(p.aos):%d/%m/%Y %H:%M} – {local(p.los):%H:%M}",
             f"มุมเงยสูงสุด: {p.max_el:.4f}°",
             f"ความถี่: {p.sat['frequency_hz'] / 1e6:.4f} MHz"]
    if ok:
        lines += [f"ไปป์ไลน์: {pipe}", f"จำนวนภาพ: {len(imgs)}"]
    lines.append(f"โฟลเดอร์: {out_dir}")
    extra_img: Path | None = None
    if not ok:
        # วิเคราะห์สาเหตุอัตโนมัติ (diagnose.py) แล้วแนบผลไปกับข้อความ
        try:
            if diag is None:
                import diagnose
                diag = diagnose.diagnose(out_dir, cfg)
            text, extra_img = diag
            causes = text.split("==== สรุปสาเหตุ ====")[-1].split("==== สิ่งที่ควรทำต่อ ====")[0].strip()
            lines += ["", "สาเหตุที่เป็นไปได้:", causes[:2500],
                      "", "รายละเอียด: diagnosis.txt ในโฟลเดอร์ด้านบน"]
        except Exception as e:  # noqa: BLE001
            log.warning("วิเคราะห์สาเหตุอัตโนมัติไม่สำเร็จ: %s", e)
    msgs: list[dict] = [{"type": "text", "text": "\n".join(lines)}]
    try:
        if ok and imgs:
            m = publish_image(cfg, pick_best_image(imgs), p.pid)
        elif extra_img:
            m = publish_image(cfg, extra_img, f"{p.pid}_waterfall")
        else:
            m = None
        if m:
            msgs.append(m)
    except Exception as e:  # noqa: BLE001
        log.warning("เตรียมภาพสำหรับ LINE ไม่สำเร็จ: %s", e)
    line_send(cfg, msgs)


# ---------------------------------------------------------------------------
# แจ้งรอบถัดไปล่วงหน้า (ส่งซ้ำทุก interval ระหว่างรอ ก่อนเริ่มบันทึก)
# ---------------------------------------------------------------------------
UPCOMING_DEFAULTS = {"enabled": True, "interval_minutes": 60, "window_hours": 0, "reserve_messages": 150}
UPCOMING_RETRY_MIN = 10   # ส่งไม่สำเร็จ → ลองใหม่ในกี่นาที


def upcoming_cfg(cfg: dict) -> dict:
    u = dict(UPCOMING_DEFAULTS)
    u.update(cfg.get("line", {}).get("upcoming") or {})
    return u


def upcoming_text(p: Pass) -> str:
    return (f"รอบถัดไป: {p.sat['name']}\n"
            f"{local(p.aos):%d/%m %H:%M:%S} → {local(p.los):%H:%M:%S}\n"
            f"มุมเงยสูงสุด {p.max_el:.4f}°\n"
            f"(ระยะเวลา {(p.los - p.aos).total_seconds() / 60:.4f} นาที)")


def _upcoming_state() -> Path:
    return DATA_DIR / "upcoming_notice.json"


def _load_last_sent() -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(json.loads(_upcoming_state().read_text())["last_sent"])
    except Exception:  # noqa: BLE001
        return None


def _save_last_sent(t: dt.datetime) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _upcoming_state().write_text(json.dumps({"last_sent": t.isoformat()}))


def line_quota_remaining(cfg: dict) -> tuple[int, int] | None:
    """(ใช้ไปแล้ว, โควตาทั้งเดือน) จาก LINE API — None ถ้าไม่จำกัดหรือเช็กไม่ได้ (การเช็กไม่นับเป็นข้อความ)"""
    token = cfg.get("line", {}).get("channel_access_token", "")
    try:
        def get(path):
            req = urllib.request.Request(f"{LINE_API}/{path}", headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read() or b"{}")
        q = get("quota")
        if q.get("type") != "limited":
            return None
        return int(get("quota/consumption").get("totalUsage", 0)), int(q["value"])
    except Exception as e:  # noqa: BLE001
        log.debug("เช็กโควตา LINE ไม่ได้: %s", e)
        return None


def seconds_until_upcoming_due(cfg: dict, p: Pass, now: dt.datetime | None = None) -> float:
    u = upcoming_cfg(cfg)
    if not (cfg.get("line", {}).get("enabled") and u["enabled"]):
        return float("inf")
    now = now or utcnow()
    last = _load_last_sent()
    due = now if last is None else last + dt.timedelta(minutes=u["interval_minutes"])
    if u["window_hours"]:
        due = max(due, p.aos - dt.timedelta(hours=u["window_hours"]))
    return max(0.0, (due - now).total_seconds())


def maybe_notify_upcoming(cfg: dict, p: Pass, now: dt.datetime | None = None) -> bool:
    """ส่ง 'รอบถัดไป' ถ้าถึงเวลา คืนค่า True เมื่อส่งสำเร็จ"""
    now = now or utcnow()
    if seconds_until_upcoming_due(cfg, p, now) > 5:
        return False
    u = upcoming_cfg(cfg)
    interval = dt.timedelta(minutes=u["interval_minutes"])
    quota = line_quota_remaining(cfg)
    if quota and quota[1] - quota[0] < u["reserve_messages"]:
        log.warning("โควตา LINE เหลือ %d จาก %d (< %d ที่กันไว้ให้ผลการรับภาพ) — ข้ามการแจ้งรอบถัดไป",
                    quota[1] - quota[0], quota[1], u["reserve_messages"])
        _save_last_sent(now)          # เช็กใหม่ในรอบ interval ถัดไป
        return False
    if line_send(cfg, [{"type": "text", "text": upcoming_text(p)}], attempts=1):
        _save_last_sent(now)
        log.info("แจ้งรอบถัดไปเข้า LINE แล้ว (%s)", p.sat["name"])
        return True
    _save_last_sent(now - interval + dt.timedelta(minutes=UPCOMING_RETRY_MIN))   # ลองใหม่ในอีกไม่กี่นาที
    return False


# ---------------------------------------------------------------------------
# งานต่อรอบ
# ---------------------------------------------------------------------------
def write_summary(out_dir: Path, data: dict) -> None:
    (out_dir / "summary.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def post_process(cfg: dict, p: Pass, bb: Path | None, out_dir: Path) -> None:
    with DECODE_LOCK:
        pipe, dec_dir, imgs = (None, None, [])
        if bb is not None:
            pipe, dec_dir, imgs = decode(cfg, p.sat, bb, out_dir)
        ok = bool(imgs)
        write_summary(out_dir, {
            "satellite": p.sat["name"], "norad_id": p.sat["norad_id"],
            "aos": local(p.aos).isoformat(), "los": local(p.los).isoformat(),
            "max_elevation_deg": round(p.max_el, 4),
            "frequency_mhz": round(p.sat["frequency_hz"] / 1e6, 4),
            "success": ok, "pipeline": pipe,
            "images": [str(i.relative_to(out_dir)) for i in imgs],
        })
        # วิเคราะห์สัญญาณก่อนลบไฟล์ IQ: ใช้กับข้อความแจ้งเตือน หน้าเว็บ และข้อมูลที่ส่งไประบบวิเคราะห์
        diag = None
        want_diag = (not ok and cfg.get("line", {}).get("notify_on_failure")) or web_enabled(cfg) \
            or cfg.get("export", {}).get("enabled")
        if want_diag:
            try:
                import diagnose
                diag = diagnose.diagnose(out_dir, cfg)
            except Exception as e:  # noqa: BLE001
                log.warning("วิเคราะห์สัญญาณไม่สำเร็จ: %s", e)
        if ok and bb is not None and not cfg["storage"]["keep_baseband_on_success"]:
            bb.unlink(missing_ok=True)
            log.info("ลบไฟล์ IQ แล้ว (ถอดรหัสสำเร็จ)")
        notify(cfg, p, ok, pipe, imgs, out_dir, diag)
        after_pass(cfg, out_dir, ok)
        log.info("จบรอบ %s: %s", p.pid, "สำเร็จ" if ok else "ไม่สำเร็จ")


def web_enabled(cfg: dict) -> bool:
    return bool((cfg.get("web") or {}).get("enabled", True))


def after_pass(cfg: dict, out_dir: Path, ok: bool) -> None:
    """อัปเดตหน้าเว็บ และเข้าคิวส่งข้อมูลไประบบวิเคราะห์ — ผิดพลาดก็ไม่กระทบการรับภาพ"""
    if web_enabled(cfg):
        try:
            import gallery
            gallery.build(cfg)
        except Exception as e:  # noqa: BLE001
            log.warning("อัปเดตหน้าเว็บไม่สำเร็จ: %s", e)
    try:
        import export
        export.enqueue(cfg, out_dir, ok)
    except Exception as e:  # noqa: BLE001
        log.warning("เข้าคิวส่งข้อมูลไม่สำเร็จ: %s", e)


SDR_HOLDER_PATTERN = "satdump|rtl_|gqrx|sdrpp|sdrangel|dump1090|readsb|openwebrx|meteor_rx.py now"


def sdr_busy(out_dir: Path) -> bool:
    """ดู log ของคำสั่งล่าสุดว่าเปิด RTL-SDR ไม่ได้เพราะถูกใช้อยู่หรือไม่"""
    f = out_dir / "satdump.log"
    if not f.exists():
        return False
    last = f.read_text(errors="ignore").rsplit("\n$ ", 1)[-1]
    return "usb_claim_interface" in last or "Could not open RTL-SDR" in last


def sdr_holders() -> str:
    """รายชื่อโปรเซสที่น่าจะถือ RTL-SDR อยู่ (ใช้ใส่ใน log)"""
    try:
        out = subprocess.run(["pgrep", "-af", SDR_HOLDER_PATTERN], capture_output=True, text=True, timeout=5).stdout
        lines = [l for l in out.splitlines() if "pgrep" not in l]
        return "; ".join(lines) or "ไม่พบโปรเซสที่รู้จัก (อาจเป็น container หรือโปรแกรมของผู้ใช้อื่น)"
    except Exception as e:  # noqa: BLE001
        return f"ตรวจไม่ได้ ({e})"


def handle_pass(cfg: dict, p: Pass) -> None:
    out_dir = resolve(cfg["storage"]["passes_dir"]) / p.pid
    retries = int(cfg["sdr"].get("busy_retries", 3))
    delay = float(cfg["sdr"].get("busy_retry_delay_s", 15))
    attempt = 0
    while True:
        seconds = int((p.los - utcnow()).total_seconds()) + cfg["passes"]["postpad_seconds"]
        if seconds < 120:
            if attempt == 0:
                log.warning("เหลือเวลารอบนี้ไม่ถึง 2 นาที ข้าม")
                return
            bb = None
            break
        bb = record(cfg, p.sat, out_dir, seconds)
        if bb or STOP.is_set() or attempt >= retries or not sdr_busy(out_dir):
            break
        attempt += 1
        log.warning("RTL-SDR ถูกโปรแกรมอื่นใช้อยู่ (ลองใหม่ครั้งที่ %d/%d ใน %.0f วินาที) โปรเซสที่พบ: %s",
                    attempt, retries, delay, sdr_holders())
        if stop_wait(delay):
            return
    if STOP.is_set():
        return
    # ถอดรหัสในเธรดแยก เพื่อให้ตัวจัดตารางรอรอบถัดไปได้ทันที
    threading.Thread(target=post_process, args=(cfg, p, bb, out_dir), name=f"decode-{p.pid}").start()


def cleanup(cfg: dict) -> None:
    st = cfg["storage"]
    root = resolve(st["passes_dir"])
    if not root.exists():
        return
    now = time.time()
    for d in root.iterdir():
        if not d.is_dir():
            continue
        age_days = (now - d.stat().st_mtime) / 86400
        if st.get("keep_passes_days", 0) and age_days > st["keep_passes_days"]:
            shutil.rmtree(d, ignore_errors=True)
            log.info("ลบโฟลเดอร์เก่า %s", d.name)
            continue
        if age_days > st["keep_failed_baseband_days"]:
            for f in d.glob("baseband*"):
                f.unlink(missing_ok=True)
                log.info("ลบไฟล์ IQ เก่า %s/%s", d.name, f.name)


# ---------------------------------------------------------------------------
# คำสั่ง
# ---------------------------------------------------------------------------
QUIET_BEFORE_RECORD_S = 300


def cmd_run(cfg: dict) -> None:
    if shutil.which(cfg["satdump"]["binary"]) is None:
        raise SystemExit("ไม่พบ satdump — รัน install.sh ก่อน")
    log.info("เริ่มทำงาน สถานี %.4f, %.4f", cfg["station"]["latitude"], cfg["station"]["longitude"])
    try:
        import export
        if export.start_worker(cfg):
            log.info("เปิดตัวส่งข้อมูลไประบบวิเคราะห์: %s", export.export_cfg(cfg)["url"])
    except Exception as e:  # noqa: BLE001
        log.warning("เปิดตัวส่งข้อมูลไม่สำเร็จ: %s", e)
    handled: list[tuple[int, dt.datetime]] = []   # รอบที่จัดการไปแล้ว (กันรับรอบเดิมซ้ำ)

    def already_handled(p: Pass) -> bool:
        return any(n == int(p.sat["norad_id"]) and abs((los - p.los).total_seconds()) < 120 for n, los in handled)

    while not STOP.is_set():
        try:
            update_tle(cfg)
            cleanup(cfg)
            prestart = dt.timedelta(seconds=cfg["passes"]["prestart_seconds"])
            upcoming = [p for p in predict(cfg)
                        if p.los - utcnow() > dt.timedelta(minutes=2) and not already_handled(p)]
        except Exception as e:  # noqa: BLE001
            log.exception("คำนวณรอบไม่สำเร็จ: %s — ลองใหม่ใน 10 นาที", e)
            stop_wait(600)
            continue
        if not upcoming:
            log.info("ไม่มีรอบที่ตรงเงื่อนไขใน %d ชม. ข้างหน้า รอ 1 ชม.", cfg["passes"]["lookahead_hours"])
            stop_wait(3600)
            continue

        p = upcoming[0]
        start_at = p.aos - prestart
        wait_s = (start_at - utcnow()).total_seconds()
        log.info("รอบถัดไป: %s (อีก %.4f นาที)", p.describe(), max(wait_s, 0) / 60)
        if wait_s > 0:
            # 5 นาทีสุดท้ายก่อนเริ่มบันทึก: ไม่ทำอะไรที่ต้องใช้เน็ต (ถ้าเน็ตหลุดจะค้างรอจนเริ่มบันทึกช้า)
            quiet = wait_s <= QUIET_BEFORE_RECORD_S
            if not quiet:
                try:
                    maybe_notify_upcoming(cfg, p)
                except Exception as e:  # noqa: BLE001  แจ้งเตือนพลาดต้องไม่ทำให้พลาดการรับ
                    log.warning("แจ้งรอบถัดไปไม่สำเร็จ: %s", e)
            wait_s = (start_at - utcnow()).total_seconds()
            # ตื่นเมื่อถึงเวลาแจ้งครั้งถัดไป หรือทุก 3 ชม. (คำนวณรอบใหม่ เผื่อ TLE เปลี่ยน) แล้วแต่อย่างไหนถึงก่อน
            next_notice = float("inf") if quiet else seconds_until_upcoming_due(cfg, p)
            step = min(wait_s, 3 * 3600, next_notice)
            if step <= 0:
                step = min(wait_s, 60)         # กันวนถี่ถ้าการแจ้งเตือนผิดพลาดแบบไม่คาดคิด
            if wait_s - step < QUIET_BEFORE_RECORD_S:
                step = wait_s                  # จุดตื่นถัดไปตกในช่วงเงียบ → รอยาวไปเริ่มบันทึกเลย
            if step < wait_s:
                if stop_wait(step):
                    break
                continue
            if stop_wait(wait_s):
                break
        handle_pass(cfg, p)
        handled.append((int(p.sat["norad_id"]), p.los))
        handled = [h for h in handled if h[1] > utcnow() - dt.timedelta(hours=2)]
        stop_wait(5)
    log.info("หยุดทำงาน")


def cmd_list(cfg: dict) -> None:
    update_tle(cfg)
    passes = predict(cfg)
    if not passes:
        print("ไม่มีรอบที่ตรงเงื่อนไข")
    for p in passes:
        print(p.describe())


def cmd_now(cfg: dict, sat_name: str, duration: int) -> None:
    sat = find_sat(cfg, sat_name)
    now = utcnow()
    p = Pass(sat, now, now + dt.timedelta(seconds=duration), now, 0.0)
    out_dir = resolve(cfg["storage"]["passes_dir"]) / f"TEST_{p.pid}"
    bb = record(cfg, sat, out_dir, duration)
    post_process(cfg, p, bb, out_dir)


def cmd_decode(cfg: dict, file: str, sat_name: str) -> None:
    sat = find_sat(cfg, sat_name)
    bb = Path(file).resolve()
    if not bb.exists():
        raise SystemExit(f"ไม่พบไฟล์ {bb}")
    now = utcnow()
    p = Pass(sat, now, now, now, 0.0)
    out_dir = bb.parent
    pipe, _, imgs = decode(cfg, sat, bb, out_dir)
    print(f"ผล: {'สำเร็จ' if imgs else 'ไม่สำเร็จ'} ({pipe}) {len(imgs)} ภาพ")
    if imgs:
        notify(cfg, p, True, pipe, imgs, out_dir)


def cmd_notify_next(cfg: dict) -> None:
    """ส่งข้อความ 'รอบถัดไป' ทันที (ไม่สนช่วงเวลา) ไว้ดูหน้าตาข้อความ"""
    update_tle(cfg)
    upcoming = [p for p in predict(cfg) if p.aos > utcnow()]
    if not upcoming:
        print("ไม่มีรอบที่ตรงเงื่อนไข")
        return
    text = upcoming_text(upcoming[0])
    print(text + "\n")
    quota = line_quota_remaining(cfg)
    if quota:
        print(f"โควตา LINE เดือนนี้: ใช้ไป {quota[0]} จาก {quota[1]} (เหลือ {quota[1] - quota[0]})")
    print("ส่งสำเร็จ" if line_send(cfg, [{"type": "text", "text": text}]) else "ส่งไม่สำเร็จ — ดู log ด้านบน")


def cmd_export(cfg: dict, folder: str | None) -> None:
    """ส่งข้อมูลไประบบวิเคราะห์ทันที: ระบุโฟลเดอร์รอบ หรือไม่ระบุ = ส่งงานที่ค้างในคิว"""
    import export
    if not export.export_cfg(cfg)["enabled"]:
        raise SystemExit("ยังไม่ได้เปิด export ใน config.yaml")
    ok, msg = export.health(cfg)
    print(f"ระบบวิเคราะห์: {'✅ เชื่อมต่อได้' if ok else '❌ ' + msg}")
    if folder:
        d = Path(folder).resolve()
        s = json.loads((d / "summary.json").read_text(encoding="utf-8")) if (d / "summary.json").exists() else {}
        cfg = {**cfg, "export": {**cfg["export"], "send_failed": True}}
        export.enqueue(cfg, d, bool(s.get("success")))
    jobs = list(export.outbox().glob("*.json")) if export.outbox().exists() else []
    for j in jobs:                                   # ส่งทันที ไม่รอรอบลองใหม่
        job = json.loads(j.read_text(encoding="utf-8"))
        job["next_try"] = utcnow().isoformat()
        j.write_text(json.dumps(job, ensure_ascii=False))
    n = export.process_outbox(cfg)
    left = list(export.outbox().glob("*.json")) if export.outbox().exists() else []
    print(f"ส่งสำเร็จ {n} รอบ, ค้างในคิว {len(left)} รอบ")
    for j in left:
        print(f"  - {j.stem}: {json.loads(j.read_text(encoding='utf-8')).get('last_error', '')}")


def cmd_test_line(cfg: dict) -> None:
    ok = line_send(cfg, [{"type": "text", "text": f"✅ ทดสอบแจ้งเตือนจาก Raspberry Pi\n{local(utcnow()):%d/%m/%Y %H:%M:%S}"}])
    print("ส่งสำเร็จ" if ok else "ส่งไม่สำเร็จ — ดู log ด้านบน")


def handle_signal(signum, _frame) -> None:
    log.info("ได้รับสัญญาณ %s กำลังหยุด...", signum)
    STOP.set()
    with PROCS_LOCK:
        for proc in list(CURRENT_PROCS):
            if proc.poll() is None:
                proc.terminate()


def main() -> None:
    ap = argparse.ArgumentParser(description="METEOR-M LRPT auto receiver")
    ap.add_argument("-c", "--config", default=str(BASE_DIR / "config.yaml"))
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("list")
    sub.add_parser("update-tle")
    sub.add_parser("test-line")
    sub.add_parser("notify-next")
    sub.add_parser("gallery")
    e = sub.add_parser("export")
    e.add_argument("folder", nargs="?")
    n = sub.add_parser("now")
    n.add_argument("--sat", required=True)
    n.add_argument("--duration", type=int, default=60)
    d = sub.add_parser("decode")
    d.add_argument("file")
    d.add_argument("--sat", required=True)
    args = ap.parse_args()

    setup_logging(args.verbose)
    cfg = load_config(Path(args.config))
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    if args.cmd == "run":
        cmd_run(cfg)
    elif args.cmd == "list":
        cmd_list(cfg)
    elif args.cmd == "update-tle":
        update_tle(cfg, force=True)
    elif args.cmd == "gallery":
        import gallery
        print(f"สร้างเว็บแล้ว: {gallery.build(cfg)}/index.html")
    elif args.cmd == "export":
        cmd_export(cfg, args.folder)
    elif args.cmd == "notify-next":
        cmd_notify_next(cfg)
    elif args.cmd == "test-line":
        cmd_test_line(cfg)
    elif args.cmd == "now":
        cmd_now(cfg, args.sat, args.duration)
    elif args.cmd == "decode":
        cmd_decode(cfg, args.file, args.sat)


if __name__ == "__main__":
    main()
