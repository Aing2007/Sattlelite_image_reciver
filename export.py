"""
ส่งผลการรับภาพไปยังระบบวิเคราะห์ภายนอก ผ่าน HTTP API (ดู receiver/server.py)

ลำดับการส่ง 1 รอบ (ส่งซ้ำได้ ไม่ซ้ำซ้อน):
  1. POST /api/v1/passes                         ข้อมูลรอบ (JSON)
  2. PUT  /api/v1/passes/<pass_id>/files/<path>  ทีละไฟล์ + header X-Content-SHA256
  3. POST /api/v1/passes/<pass_id>/complete      แจ้งว่าส่งครบ

งานส่งเก็บเป็นคิวใน data/outbox/ ถ้าเน็ตหลุดหรือระบบปลายทางปิด จะลองใหม่ภายหลังเอง
ไฟล์ที่ส่งสำเร็จแล้วจะไม่ส่งซ้ำ (ส่งต่อจากไฟล์ที่ค้างได้)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import meteor_rx as m

log = logging.getLogger("meteor-rx")
API = "/api/v1"
IMAGE_EXT = (".png", ".jpg", ".jpeg")
DEFAULTS = {"enabled": False, "url": "", "token": "", "include": ["images", "cadu"],
            "send_failed": False, "timeout_seconds": 60}
RETRY_MIN, RETRY_MAX = dt.timedelta(minutes=5), dt.timedelta(hours=1)
WAKE = threading.Event()
_lock = threading.Lock()


def export_cfg(cfg: dict) -> dict:
    e = dict(DEFAULTS)
    e.update(cfg.get("export") or {})
    return e


def outbox() -> Path:
    return m.DATA_DIR / "outbox"


# ---------------------------------------------------------------- เตรียมข้อมูล
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pass_files(pass_dir: Path, include: list[str]) -> list[Path]:
    files: list[Path] = []
    for d in sorted(pass_dir.glob("decoded_*")):
        if "images" in include:
            files += sorted(p for p in d.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXT)
        if "cadu" in include:
            files += sorted(d.rglob("*.cadu"))
    return files


def build_metadata(cfg: dict, pass_dir: Path, files: list[Path]) -> dict:
    summary = {}
    if (pass_dir / "summary.json").exists():
        summary = json.loads((pass_dir / "summary.json").read_text(encoding="utf-8"))
    signal = None
    diag = pass_dir / "diagnosis.txt"
    if diag.exists():
        mt = re.search(r"ที่ความถี่ที่ตั้ง \(±25 kHz\): สูงกว่า noise สูงสุด (-?\d+(?:\.\d+)?) dB",
                       diag.read_text(encoding="utf-8"))
        signal = float(mt.group(1)) if mt else None
    st = cfg["station"]
    return {
        "schema": "meteor-rx/pass/v1",
        "pass_id": pass_dir.name,
        "station": {"latitude": st["latitude"], "longitude": st["longitude"], "altitude_m": st.get("altitude_m", 0)},
        **summary,
        "signal_db": signal,
        "files": [{"name": f.relative_to(pass_dir).as_posix(), "size": f.stat().st_size,
                   "sha256": sha256_file(f)} for f in files],
        "sent_at": m.utcnow().isoformat(),
    }


# ---------------------------------------------------------------- คิว
def enqueue(cfg: dict, pass_dir: Path, success: bool) -> bool:
    e = export_cfg(cfg)
    if not (e["enabled"] and e["url"]):
        return False
    if not success and not e["send_failed"]:
        return False
    outbox().mkdir(parents=True, exist_ok=True)
    job = outbox() / f"{pass_dir.name}.json"
    if not job.exists():
        job.write_text(json.dumps({"pass_dir": str(pass_dir), "done": [], "attempts": 0,
                                   "next_try": m.utcnow().isoformat()}, ensure_ascii=False))
        log.info("เข้าคิวส่งข้อมูลไประบบวิเคราะห์: %s", pass_dir.name)
    WAKE.set()
    return True


def _request(e: dict, method: str, path: str, body=None, headers=None, length: int | None = None):
    url = e["url"].rstrip("/") + path
    h = {"Authorization": f"Bearer {e['token']}", **(headers or {})}
    if length is not None:
        h["Content-Length"] = str(length)
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=e["timeout_seconds"]) as r:
        return r.status, json.loads(r.read() or b"{}")


def send_job(cfg: dict, job_file: Path) -> bool:
    """ส่ง 1 รอบ คืนค่า True เมื่อส่งครบ (ส่งต่อจากไฟล์ที่ค้างได้)"""
    e = export_cfg(cfg)
    job = json.loads(job_file.read_text(encoding="utf-8"))
    pass_dir = Path(job["pass_dir"])
    if not pass_dir.exists():
        log.warning("ส่งข้อมูล: ไม่พบโฟลเดอร์ %s — ลบงานออกจากคิว", pass_dir)
        job_file.unlink(missing_ok=True)
        return True
    pid = urllib.parse.quote(pass_dir.name, safe="")
    files = pass_files(pass_dir, e["include"])
    meta = build_metadata(cfg, pass_dir, files)
    _request(e, "POST", f"{API}/passes", json.dumps(meta, ensure_ascii=False).encode(),
             {"Content-Type": "application/json"})                      # ข้อมูลรอบ (ส่งทุกครั้ง ขนาดเล็ก)
    sums = {f["name"]: f["sha256"] for f in meta["files"]}
    for f in files:
        name = f.relative_to(pass_dir).as_posix()
        if name in job["done"]:
            continue
        with open(f, "rb") as fh:
            _request(e, "PUT", f"{API}/passes/{pid}/files/{urllib.parse.quote(name)}", fh,
                     {"Content-Type": "application/octet-stream", "X-Content-SHA256": sums[name]},
                     length=f.stat().st_size)
        job["done"].append(name)
        job_file.write_text(json.dumps(job, ensure_ascii=False))          # จำไว้ว่าส่งไฟล์นี้แล้ว
    _request(e, "POST", f"{API}/passes/{pid}/complete", b"{}", {"Content-Type": "application/json"})
    job_file.unlink(missing_ok=True)
    log.info("ส่งข้อมูลรอบ %s ไประบบวิเคราะห์ครบแล้ว (%d ไฟล์)", pass_dir.name, len(files))
    return True


def process_outbox(cfg: dict, now: dt.datetime | None = None) -> int:
    """ส่งทุกงานที่ถึงเวลา คืนจำนวนรอบที่ส่งสำเร็จ"""
    if not _lock.acquire(blocking=False):
        return 0
    try:
        now = now or m.utcnow()
        sent = 0
        for job_file in sorted(outbox().glob("*.json")) if outbox().exists() else []:
            job = json.loads(job_file.read_text(encoding="utf-8"))
            if dt.datetime.fromisoformat(job["next_try"]) > now:
                continue
            try:
                send_job(cfg, job_file)
                sent += 1
            except Exception as ex:  # noqa: BLE001
                job = json.loads(job_file.read_text(encoding="utf-8")) if job_file.exists() else job
                job["attempts"] = job.get("attempts", 0) + 1
                wait = min(RETRY_MIN * (2 ** (job["attempts"] - 1)), RETRY_MAX)
                job["next_try"] = (now + wait).isoformat()
                job["last_error"] = str(ex)[:300]
                if job_file.exists():
                    job_file.write_text(json.dumps(job, ensure_ascii=False))
                code = getattr(ex, "code", None)
                hint = " (token ไม่ถูกต้อง)" if code == 401 else ""
                log.warning("ส่งข้อมูลรอบ %s ไม่สำเร็จ%s: %s — ลองใหม่ใน %d นาที",
                            job_file.stem, hint, ex, wait.total_seconds() // 60)
        return sent
    finally:
        _lock.release()


def start_worker(cfg: dict) -> threading.Thread | None:
    """เธรดเบื้องหลัง: ส่งคิวเมื่อมีงานใหม่ หรือทุก 1 นาที"""
    if not export_cfg(cfg)["enabled"]:
        return None

    def loop():
        while not m.STOP.is_set():
            try:
                process_outbox(cfg)
            except Exception as ex:  # noqa: BLE001
                log.warning("ตัวส่งข้อมูลผิดพลาด: %s", ex)
            WAKE.wait(60)
            WAKE.clear()

    t = threading.Thread(target=loop, name="exporter", daemon=True)
    t.start()
    return t


def health(cfg: dict) -> tuple[bool, str]:
    e = export_cfg(cfg)
    try:
        code, body = _request(e, "GET", f"{API}/health")
        return code == 200 and body.get("auth") is True, json.dumps(body, ensure_ascii=False)
    except urllib.error.HTTPError as ex:
        return False, f"HTTP {ex.code}" + (" — token ไม่ถูกต้อง" if ex.code == 401 else "")
    except Exception as ex:  # noqa: BLE001
        return False, str(ex)
