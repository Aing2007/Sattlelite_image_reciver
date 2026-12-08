"""
ค้นหาโปรแกรมหรือการตั้งค่าที่อาจขัดขวาง meteor-rx
อ่านอย่างเดียว: ไม่เปิด RTL-SDR ไม่หยุดหรือแก้อะไร จึงรันได้ทุกเมื่อแม้ service ทำงานอยู่

ใช้ผ่าน:  ./venv/bin/python selftest.py --conflicts
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

ROOT = os.environ.get("CONFLICTS_ROOT", "")      # ใช้ตอนทดสอบเท่านั้น
OUR_UNIT = "meteor-rx.service"
RTL_USB_IDS = ("0bda:2838", "0bda:2832")

# โปรแกรมที่ใช้ SDR/RTL-SDR (ถ้าเปิดพร้อมกันจะแย่ง RTL-SDR)
SDR_RE = re.compile(
    r"\b(satdump|rtl_(?:fm|tcp|sdr|433|power|adsb|test|eeprom|biast)|gqrx|sdrpp|sdrangel|dump1090\S*|readsb|"
    r"openwebrx|noaa-apt|wxtoimg|SoapySDRServer|gnuradio\S*|cubicsdr|meteor[_-]?station)\b", re.I)
# โปรแกรมของเราเอง ไม่นับเป็นตัวขัดขวาง
OURS_RE = re.compile(r"meteor-rx|meteor_rx\.py|selftest\.py|diagnose\.py|conflicts\.py|stop_old_station")
PATH_TOKEN = re.compile(r"(/[\w.+@-]+(?:/[\w.+@-]+)+)")


@dataclass
class Finding:
    level: str       # "FAIL" ขัดขวางแน่นอน / "WARN" อาจขัดขวาง
    title: str
    detail: str
    fix: str = ""


# ---------------------------------------------------------------- ตัวช่วย
def _run(cmd: list[str], timeout: int = 10) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return 127, ""


def _p(path: str) -> Path:
    return Path(ROOT + path) if ROOT and path.startswith("/") else Path(path)


def _read_text(path: Path, limit: int = 1_000_000) -> str:
    try:
        if not path.is_file() or path.stat().st_size > limit:
            return ""
        data = path.read_bytes()
        return "" if b"\0" in data else data.decode("utf-8", "ignore")      # ข้ามไฟล์ binary
    except OSError:
        return ""


def mentions_sdr(text: str, follow: bool = True) -> str | None:
    """คืนชื่อโปรแกรม SDR ที่พบในข้อความ หรือในสคริปต์ที่ข้อความนั้นอ้างถึง (ลึก 1 ชั้น)"""
    if OURS_RE.search(text):
        return None
    hit = SDR_RE.search(text)
    if hit:
        return hit.group(1)
    if follow:
        for tok in PATH_TOKEN.findall(text):
            if OURS_RE.search(tok):
                continue
            hit = SDR_RE.search(_read_text(_p(tok)))
            if hit:
                return f"{hit.group(1)} (ผ่าน {tok})"
    return None


def _processes() -> list[tuple[int, str]]:
    out = []
    for d in _p("/proc").glob("[0-9]*"):
        try:
            cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "ignore").strip()
        except OSError:
            continue
        if cmd:
            out.append((int(d.name), cmd))
    return out


def _rtl_device_nodes() -> list[str]:
    _, out = _run(["lsusb"])
    nodes = []
    for line in out.splitlines():
        mt = re.match(r"Bus (\d+) Device (\d+):.*ID ([0-9a-f]{4}:[0-9a-f]{4})", line)
        if mt and mt.group(3) in RTL_USB_IDS:
            nodes.append(f"/dev/bus/usb/{mt.group(1)}/{mt.group(2)}")
    return nodes


def _fd_holders(node: str) -> set[int]:
    """pid ที่เปิดไฟล์อุปกรณ์อยู่ (/proc ของผู้ใช้อื่นต้องใช้ sudo → ลอง sudo -n fuser ด้วย)"""
    pids: set[int] = set()
    for fd_dir in _p("/proc").glob("[0-9]*/fd"):
        try:
            for fd in fd_dir.iterdir():
                if os.readlink(fd) == node:
                    pids.add(int(fd_dir.parent.name))
                    break
        except OSError:
            continue
    code, out = _run(["sudo", "-n", "fuser", node])
    if code == 0:
        pids |= {int(x) for x in re.findall(r"\b(\d+)\b", out.split(":", 1)[-1])}
    return pids


# ---------------------------------------------------------------- การตรวจแต่ละแบบ
def check_device_holders(procs: dict[int, str]) -> list[Finding]:
    res = []
    for node in _rtl_device_nodes():
        for pid in sorted(_fd_holders(node)):
            cmd = procs.get(pid, "?")
            if OURS_RE.search(cmd):
                continue
            res.append(Finding("FAIL", "กำลังถือ RTL-SDR อยู่", f"PID {pid}: {cmd[:120]}",
                               f"ดูว่าใครเปิดด้วย systemctl status {pid} แล้วหยุดด้วย kill {pid}"))
    return res


def check_running_programs(procs: dict[int, str], already: set[int]) -> list[Finding]:
    res = []
    me = os.getpid()
    for pid, cmd in sorted(procs.items()):
        if pid in already or pid == me or ".vscode-server" in cmd:
            continue
        hit = mentions_sdr(cmd)
        if hit:
            res.append(Finding("WARN", "โปรแกรม SDR กำลังทำงาน", f"PID {pid} [{hit}]: {cmd[:120]}",
                               f"ถ้าไม่ได้ใช้ ให้หยุด: kill {pid} (ดูว่าใครเปิด: systemctl status {pid})"))
    return res


def check_duplicate_meteor_rx(procs: dict[int, str]) -> list[Finding]:
    _, main_pid = _run(["systemctl", "show", "-p", "MainPID", "--value", "meteor-rx"])
    main_pid = main_pid.strip()
    res = []
    for pid, cmd in procs.items():
        if pid == os.getpid():
            continue
        if re.search(r"meteor_rx\.py\s+run\b", cmd) and str(pid) != main_pid:
            if main_pid in ("", "0"):
                res.append(Finding("WARN", "meteor-rx รันเองนอก service", f"PID {pid}: {cmd[:120]}",
                                   f"ถ้าจะเปิด service ให้ kill {pid} ก่อน ไม่อย่างนั้นจะรันซ้อนกัน"))
            else:
                res.append(Finding("FAIL", "meteor-rx รันซ้อน", f"PID {pid}: {cmd[:120]} (ไม่ใช่ตัวที่ service เปิด)",
                                   f"kill {pid} — ให้ service เป็นตัวเดียวที่รัน"))
        elif re.search(r"meteor_rx\.py\s+now\b|selftest\.py.*--(?:sdr|rf|all|e2e)", cmd):
            res.append(Finding("WARN", "มีการทดสอบที่ใช้ RTL-SDR ค้างอยู่", f"PID {pid}: {cmd[:120]}",
                               "รอให้จบ หรือ kill ถ้าค้าง — ห้ามรันช่วงดาวเทียมผ่าน"))
    return res


def _unit_state(name: str, user: bool) -> str:
    _, out = _run(["systemctl", *(["--user"] if user else []), "is-enabled", name])
    return (out.strip().splitlines() or ["?"])[0]


def check_systemd_units() -> list[Finding]:
    res = []
    dirs = [(d, False) for d in ("/etc/systemd/system", "/lib/systemd/system", "/usr/lib/systemd/system",
                                 "/run/systemd/transient")]
    dirs += [(str(Path.home() / ".config/systemd/user"), True), (f"/run/user/{os.getuid()}/systemd/transient", True)]
    seen = set()
    for d, user in dirs:
        base = _p(d) if d.startswith("/") and not d.startswith(str(Path.home())) else Path(d)
        if not base.is_dir():
            continue
        for f in sorted(base.glob("*.service")):
            if f.name == OUR_UNIT or (f.name, user) in seen:
                continue
            hit = mentions_sdr(_read_text(f))
            if not hit:
                continue
            seen.add((f.name, user))
            state = _unit_state(f.name, user)
            timer = f.with_suffix(".timer")
            t_state = _unit_state(timer.name, user) if timer.exists() else None
            if state in ("disabled", "masked") and t_state in (None, "disabled", "masked"):
                continue                                       # ปิดอยู่แล้ว ไม่ขัดขวาง
            ctl = "systemctl --user" if user else "sudo systemctl"
            names = f.name + (f" {timer.name}" if t_state else "")
            res.append(Finding("WARN", "service ที่เปิดโปรแกรม SDR เอง",
                               f"{f.name} ({state}{', timer ' + t_state if t_state else ''}) [{hit}]",
                               f"{ctl} disable --now {names}"))
    return res


def check_cron_at(notes: list[str], allow_sudo: bool) -> list[Finding]:
    res = []
    sources: list[tuple[str, str, str]] = []          # (ที่มา, เนื้อหา, วิธีแก้)
    code, out = _run(["crontab", "-l"])
    if code == 0:
        sources.append(("crontab ของคุณ", out, "crontab -e แล้วใส่ # หน้าบรรทัดนี้"))
    code, out = _run(["sudo", "-n", "crontab", "-l"]) if allow_sudo else (1, "")
    if code == 0:
        sources.append(("crontab ของ root", out, "sudo crontab -e แล้วใส่ # หน้าบรรทัดนี้"))
    elif "no crontab" not in out.lower():
        notes.append("ตรวจ crontab ของ root ไม่ได้ (ต้องใช้รหัสผ่าน sudo) — "
                     "รัน selftest.py --conflicts ใน terminal แล้วใส่รหัสผ่านเมื่อถูกถาม")
    for f in [_p("/etc/crontab"), *sorted(_p("/etc/cron.d").glob("*"))]:
        txt = _read_text(f)
        if txt:
            sources.append((str(f).removeprefix(ROOT), txt, f"sudo nano {str(f).removeprefix(ROOT)} แล้วใส่ # หน้าบรรทัดนี้"))
    for src, txt, fix in sources:
        for line in txt.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            hit = mentions_sdr(s)
            if hit:
                res.append(Finding("WARN", "ตั้งเวลารันโปรแกรม SDR", f"{src}: {s[:110]} [{hit}]", fix))
    code, out = _run(["atq"])
    for job in re.findall(r"^(\d+)\s", out, re.M) if code == 0 else []:
        _, body = _run(["at", "-c", job])
        hit = mentions_sdr("\n".join(body.splitlines()[-20:]))     # คำสั่งอยู่ท้ายสุด (ข้าม env ด้านบน)
        if hit:
            res.append(Finding("WARN", "งานตั้งเวลา (at) รันโปรแกรม SDR", f"งานหมายเลข {job} [{hit}]", f"atrm {job}"))
    return res


def check_autostart() -> list[Finding]:
    res = []
    home = Path.home()
    files = [home / ".bashrc", home / ".profile", home / ".bash_profile", _p("/etc/rc.local")]
    for f in files:
        for line in _read_text(f).splitlines():
            s = line.strip()
            if s and not s.startswith("#") and (hit := mentions_sdr(s)):
                res.append(Finding("WARN", "เปิดโปรแกรม SDR ตอนบูต/ล็อกอิน", f"{str(f).removeprefix(ROOT)}: {s[:100]} [{hit}]",
                                   f"ใส่ # หน้าบรรทัดนี้ใน {str(f).removeprefix(ROOT)}"))
    for f in [*sorted((home / ".config/autostart").glob("*.desktop")), *sorted(_p("/etc/xdg/autostart").glob("*.desktop"))]:
        if hit := mentions_sdr(_read_text(f)):
            res.append(Finding("WARN", "เปิดโปรแกรม SDR ตอนเข้าหน้าจอ", f"{str(f).removeprefix(ROOT)} [{hit}]",
                               f"ย้ายไฟล์ {f.name} ออกจากโฟลเดอร์ autostart"))
    return res


def check_docker(notes: list[str]) -> list[Finding]:
    code, out = _run(["docker", "ps", "--format", "{{.Names}}"])
    if code == 127:
        return []
    if code != 0:
        reason = (out.strip().splitlines() or ["ไม่ทราบสาเหตุ"])[0][:80]
        notes.append(f"ตรวจ Docker ไม่ได้ ({reason}) — ข้ามการตรวจ container")
        return []
    res = []
    for name in out.split():
        _, info = _run(["docker", "inspect", "--format",
                        "{{.HostConfig.Privileged}}|{{json .HostConfig.Devices}}|{{.Config.Image}} {{json .Config.Cmd}}", name])
        parts = info.strip().split("|", 2)
        if len(parts) < 3:
            continue
        privileged, devices, image_cmd = parts
        hit = mentions_sdr(image_cmd, follow=False)
        usb = privileged == "true" or "/dev/bus/usb" in devices
        if hit or usb:
            why = ", ".join(x for x in [f"ใช้ {hit}" if hit else "", "เข้าถึง USB ได้" if usb else ""] if x)
            res.append(Finding("FAIL" if hit and usb else "WARN", "Docker container", f"{name} ({why})",
                               f"ถ้า container นี้ใช้ RTL-SDR: docker update --restart=no {name} && docker stop {name}"
                               if hit else "ถ้าไม่ได้ใช้ RTL-SDR ใน container นี้ ไม่ต้องทำอะไร"))
    return res


def check_kernel_and_power() -> list[Finding]:
    res = []
    if "dvb_usb_rtl28xxu" in _read_text(_p("/proc/modules"), limit=10_000_000):
        res.append(Finding("FAIL", "ไดรเวอร์ทีวี DVB-T ถือ RTL-SDR", "dvb_usb_rtl28xxu ถูกโหลดอยู่",
                           "sudo modprobe -r dvb_usb_rtl28xxu หรือ sudo reboot"))
    code, out = _run(["vcgencmd", "get_throttled"])
    mt = re.search(r"throttled=(0x[0-9a-fA-F]+)", out) if code == 0 else None
    if mt:
        v = int(mt.group(1), 16)
        if v & 0x1:
            res.append(Finding("FAIL", "ไฟเลี้ยงไม่พอ (ตอนนี้)", f"get_throttled={mt.group(1)} — RTL-SDR อาจหลุด/สัญญาณเพี้ยน",
                               "ใช้ adapter 5V 5A ของ Pi 5 และสาย USB-C คุณภาพดี หรือใช้ USB hub ที่มีไฟเลี้ยง"))
        elif v & 0x10000:
            res.append(Finding("WARN", "เคยไฟเลี้ยงไม่พอตั้งแต่บูต", f"get_throttled={mt.group(1)}",
                               "ใช้ adapter 5V 5A ของ Pi 5 และสาย USB-C คุณภาพดี"))
        if v & 0x4 or v & 0x40000 or v & 0x8 or v & 0x80000:
            res.append(Finding("WARN", "CPU ถูกลดความเร็ว (ร้อนหรือไฟไม่พอ)", f"get_throttled={mt.group(1)}",
                               "ติดพัดลม/ฮีตซิงก์ และวางเครื่องในที่อากาศถ่ายเท"))
    try:
        load1 = os.getloadavg()[0]
        cpus = os.cpu_count() or 4
        if load1 > cpus * 0.9:
            _, top = _run(["ps", "-eo", "pid,pcpu,args", "--sort=-pcpu"])
            res.append(Finding("WARN", "CPU ทำงานหนัก", f"load {load1:.4f} จาก {cpus} core — "
                               + " | ".join(l.strip()[:60] for l in top.splitlines()[1:4]),
                               "ดูโปรแกรมที่กิน CPU ด้วย top แล้วหยุดตัวที่ไม่จำเป็น"))
    except OSError:
        pass
    return res


def find_conflicts(allow_sudo: bool = False) -> tuple[list[Finding], list[str]]:
    notes: list[str] = []
    procs = dict(_processes())
    holders = check_device_holders(procs)
    holder_pids = {int(re.search(r"PID (\d+)", f.detail).group(1)) for f in holders}
    findings = [
        *holders,
        *check_running_programs(procs, holder_pids),
        *check_duplicate_meteor_rx(procs),
        *check_systemd_units(),
        *check_cron_at(notes, allow_sudo),
        *check_autostart(),
        *check_docker(notes),
        *check_kernel_and_power(),
    ]
    return findings, notes
