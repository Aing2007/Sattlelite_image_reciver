#!/usr/bin/env python3
"""
สร้างเว็บแกลเลอรีแบบ static จากโฟลเดอร์ passes/ (nginx เป็นตัวเสิร์ฟ)

  ./venv/bin/python gallery.py        # สร้างใหม่ทั้งหมด (ระบบเรียกให้อัตโนมัติหลังจบแต่ละรอบ)

ผลลัพธ์ใน site/:
  index.html            รายการทุกรอบ ล่าสุดก่อน
  p/<รอบ>.html          รายละเอียดรอบ: ภาพทุกช่อง, waterfall, ผลวิเคราะห์, ปุ่มดาวน์โหลด
  thumbs/<รอบ>/...      ภาพย่อ (โหลดเร็วบนมือถือ)
  dl/<รอบ>.zip          ภาพทั้งหมด + .cadu + summary.json ในไฟล์เดียว
  passes.json           ข้อมูลทุกรอบสำหรับโปรแกรมอื่น
ไฟล์ต้นฉบับเสิร์ฟจาก /files/<รอบ>/... (ไม่รวมไฟล์ IQ ซึ่ง nginx บล็อกไว้)
"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import tempfile
import urllib.parse
import zipfile
from pathlib import Path

import meteor_rx as m

IMAGE_EXT = (".png", ".jpg", ".jpeg")
THUMB = 480
NEAR_RE = re.compile(r"ที่ความถี่ที่ตั้ง \(±25 kHz\): สูงกว่า noise สูงสุด (-?\d+(?:\.\d+)?) dB")

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--muted:#667085;--line:#e4e7ec;--ok:#12805c;--bad:#b42318;--accent:#2457c5}
@media (prefers-color-scheme:dark){:root{--bg:#0f1218;--card:#181c25;--fg:#e6e9ef;--muted:#98a2b3;--line:#2a303c;--ok:#3ccb8f;--bad:#f97066;--accent:#7ea6ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 system-ui,-apple-system,"Noto Sans Thai",sans-serif}
header{padding:20px 16px 8px;max-width:1200px;margin:auto}h1{margin:0 0 4px;font-size:22px}h2{font-size:17px;margin:26px 0 10px}
main{max-width:1200px;margin:auto;padding:0 16px 40px}.muted{color:var(--muted)}a{color:var(--accent);text-decoration:none}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden;display:block;color:inherit}
.card img{width:100%;height:170px;object-fit:cover;display:block;background:#000}.card .b{padding:10px 12px}
.noimg{height:170px;display:flex;align-items:center;justify-content:center;color:var(--muted);background:var(--line)}
.badge{display:inline-block;font-size:12px;font-weight:600;padding:1px 8px;border-radius:99px;border:1px solid currentColor}
.ok{color:var(--ok)}.bad{color:var(--bad)}table{border-collapse:collapse;width:100%;background:var(--card);border:1px solid var(--line);border-radius:12px}
td{padding:7px 12px;border-bottom:1px solid var(--line);vertical-align:top}td:first-child{color:var(--muted);width:38%}
.imgs{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px}.imgs figure{margin:0}
.imgs img{width:100%;border-radius:8px;border:1px solid var(--line);background:#000}figcaption{font-size:12px;color:var(--muted);word-break:break-all}
pre{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;overflow:auto;font-size:13px;white-space:pre-wrap}
.btn{display:inline-block;padding:8px 14px;border-radius:8px;border:1px solid var(--line);background:var(--card);margin:0 8px 8px 0}
.wf{max-width:100%;border-radius:8px;border:1px solid var(--line)}
"""


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def url(*parts: str) -> str:
    return "/".join(urllib.parse.quote(p) for p in parts)


def page(title: str, body: str, depth: int = 0) -> str:
    up = "../" * depth
    return (f'<!doctype html><html lang="th"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title>'
            f'<link rel="stylesheet" href="{up}style.css"></head><body>{body}</body></html>')


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def collect(pass_dir: Path) -> dict:
    s = {}
    if (pass_dir / "summary.json").exists():
        try:
            s = json.loads((pass_dir / "summary.json").read_text(encoding="utf-8"))
        except ValueError:
            s = {}
    diag = (pass_dir / "diagnosis.txt").read_text(encoding="utf-8") if (pass_dir / "diagnosis.txt").exists() else ""
    near = NEAR_RE.search(diag)
    images = sorted((p for d in pass_dir.glob("decoded_*") for p in d.rglob("*")
                     if p.is_file() and p.suffix.lower() in IMAGE_EXT),
                    key=lambda p: p.as_posix())
    return {
        "id": pass_dir.name,
        "satellite": s.get("satellite", ""),
        "aos": s.get("aos", ""),
        "los": s.get("los", ""),
        "max_elevation_deg": s.get("max_elevation_deg"),
        "frequency_mhz": s.get("frequency_mhz"),
        "success": bool(s.get("success")),
        "pipeline": s.get("pipeline"),
        "signal_db": float(near.group(1)) if near else None,
        "images": [p.relative_to(pass_dir).as_posix() for p in images],
        "cadu": [p.relative_to(pass_dir).as_posix() for p in sorted(pass_dir.glob("decoded_*/**/*.cadu"))],
        "waterfall": "waterfall.png" if (pass_dir / "waterfall.png").exists() else None,
        "diagnosis": diag,
    }


def make_thumb(src: Path, dst: Path) -> bool:
    if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        return True
    try:
        from PIL import Image
        dst.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as im:
            im = im.convert("RGB")
            im.thumbnail((THUMB, THUMB * 4))
            im.save(dst, "JPEG", quality=80)
        os.chmod(dst, 0o644)
        return True
    except Exception as e:  # noqa: BLE001
        m.log.warning("สร้างภาพย่อ %s ไม่ได้: %s", src.name, e)
        return False


def make_zip(pass_dir: Path, info: dict, dst: Path) -> None:
    files = [*info["images"], *info["cadu"]] + [n for n in ("summary.json", "diagnosis.txt", "waterfall.png")
                                                if (pass_dir / n).exists()]
    if not files:
        return
    newest = max((pass_dir / f).stat().st_mtime for f in files)
    if dst.exists() and dst.stat().st_mtime >= newest:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:          # PNG บีบอัดอยู่แล้ว ไม่ต้องบีบซ้ำ
        for f in files:
            z.write(pass_dir / f, f"{pass_dir.name}/{f}")
    os.chmod(tmp, 0o644)
    os.replace(tmp, dst)


def best_image(info: dict) -> str | None:
    for key in ("221", "natural", "rgb", "msa"):
        for p in info["images"]:
            if key in p.lower():
                return p
    return info["images"][0] if info["images"] else None


def fmt_time(iso: str) -> str:
    if not iso:
        return "-"
    try:
        from datetime import datetime
        return datetime.fromisoformat(iso).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return iso


def build(cfg: dict) -> Path:
    web = cfg.get("web") or {}
    site = m.resolve(web.get("site_dir", "site"))
    root = m.resolve(cfg["storage"]["passes_dir"])
    title = web.get("title", "สถานีรับภาพดาวเทียม METEOR")
    site.mkdir(parents=True, exist_ok=True)
    _atomic_write(site / "style.css", CSS)

    passes = sorted((d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")),
                    key=lambda d: d.name, reverse=True) if root.exists() else []
    infos, cards = [], []
    for d in passes:
        info = collect(d)
        thumbs = {}
        for rel in info["images"] + ([info["waterfall"]] if info["waterfall"] else []):
            dst = site / "thumbs" / d.name / (rel.replace("/", "__") + ".jpg")
            if make_thumb(d / rel, dst):
                thumbs[rel] = "thumbs/" + url(d.name, dst.name)
        if info["success"]:
            make_zip(d, info, site / "dl" / f"{d.name}.zip")
        has_zip = (site / "dl" / f"{d.name}.zip").exists()
        infos.append({k: v for k, v in info.items() if k != "diagnosis"} | {"zip": f"dl/{d.name}.zip" if has_zip else None})

        cover = best_image(info) or info["waterfall"]
        cover_html = (f'<img loading="lazy" src="{thumbs[cover]}" alt="">' if cover in thumbs
                      else '<div class="noimg">ไม่มีภาพ</div>')
        status = ('<span class="badge ok">ได้ภาพ</span>' if info["success"]
                  else '<span class="badge bad">ไม่สำเร็จ</span>')
        el = f'{info["max_elevation_deg"]:.1f}°' if isinstance(info["max_elevation_deg"], (int, float)) else "-"
        sig = f' · สัญญาณ {info["signal_db"]:.1f} dB' if info["signal_db"] is not None else ""
        cards.append(f'<a class="card" href="p/{url(d.name)}.html">{cover_html}<div class="b">{status} '
                     f'<b>{esc(info["satellite"] or d.name)}</b><div class="muted">{esc(fmt_time(info["aos"]))} · '
                     f'มุมเงย {el}{sig} · {len(info["images"])} ภาพ</div></div></a>')
        _atomic_write(site / "p" / f"{d.name}.html", detail_page(d, info, thumbs, has_zip, title))

    ok = sum(i["success"] for i in infos)
    body = (f'<header><h1>{esc(title)}</h1><div class="muted">ทั้งหมด {len(infos)} รอบ · ได้ภาพ {ok} รอบ · '
            f'<a href="passes.json">passes.json</a></div></header><main>'
            + (f'<div class="grid">{"".join(cards)}</div>' if cards else '<p class="muted">ยังไม่มีรอบที่บันทึกไว้</p>')
            + "</main>")
    _atomic_write(site / "index.html", page(title, body))
    _atomic_write(site / "passes.json", json.dumps({"passes": infos}, ensure_ascii=False, indent=2))

    # ลบหน้า/ภาพย่อ/zip ของรอบที่ถูกลบไปแล้ว
    alive = {d.name for d in passes}
    for f in (site / "p").glob("*.html"):
        if f.stem not in alive:
            f.unlink()
    for f in (site / "dl").glob("*.zip") if (site / "dl").exists() else []:
        if f.stem not in alive:
            f.unlink()
    for d in (site / "thumbs").iterdir() if (site / "thumbs").exists() else []:
        if d.name not in alive:
            shutil.rmtree(d, ignore_errors=True)
    return site


def detail_page(d: Path, info: dict, thumbs: dict, has_zip: bool, title: str) -> str:
    f = lambda rel: "../files/" + url(d.name, *rel.split("/"))  # noqa: E731
    el = info["max_elevation_deg"]
    rows = [("ดาวเทียม", info["satellite"]), ("เริ่ม", fmt_time(info["aos"])), ("สิ้นสุด", fmt_time(info["los"])),
            ("มุมเงยสูงสุด", f"{el:.4f}°" if isinstance(el, (int, float)) else "-"),
            ("ความถี่", f'{info["frequency_mhz"]} MHz' if info["frequency_mhz"] else "-"),
            ("ผล", "ได้ภาพ" if info["success"] else "ไม่สำเร็จ"), ("ไปป์ไลน์", info["pipeline"] or "-"),
            ("สัญญาณเหนือ noise", f'{info["signal_db"]:.4f} dB' if info["signal_db"] is not None else "-")]
    table = "<table>" + "".join(f"<tr><td>{esc(k)}</td><td>{esc(v)}</td></tr>" for k, v in rows) + "</table>"
    dl = []
    if has_zip:
        dl.append(f'<a class="btn" href="../dl/{url(d.name)}.zip" download>⬇ ดาวน์โหลดทั้งหมด (.zip)</a>')
    for c in info["cadu"]:
        dl.append(f'<a class="btn" href="{f(c)}" download>⬇ {esc(c.split("/")[-1])}</a>')
    for n in ("summary.json", "satdump.log"):
        if (d / n).exists():
            dl.append(f'<a class="btn" href="{f(n)}">{esc(n)}</a>')
    imgs = "".join(
        f'<figure><a href="{f(rel)}"><img loading="lazy" src="../{thumbs.get(rel, "")}" alt=""></a>'
        f'<figcaption>{esc(rel.split("/")[-1])}</figcaption></figure>' for rel in info["images"])
    wf = (f'<h2>Waterfall</h2><a href="{f(info["waterfall"])}"><img class="wf" loading="lazy" '
          f'src="../{thumbs.get(info["waterfall"], "")}" alt="waterfall"></a>' if info["waterfall"] else "")
    diag = f'<h2>ผลวิเคราะห์</h2><pre>{esc(info["diagnosis"])}</pre>' if info["diagnosis"] else ""
    body = (f'<header><a href="../index.html">← ทุกรอบ</a><h1>{esc(info["satellite"] or d.name)}</h1>'
            f'<div class="muted">{esc(d.name)}</div></header><main>{table}<h2>ดาวน์โหลด</h2>'
            f'<div>{"".join(dl) or "<span class=muted>ไม่มีไฟล์</span>"}</div>'
            f'<h2>ภาพ ({len(info["images"])})</h2>'
            f'{("<div class=imgs>" + imgs + "</div>") if imgs else "<p class=muted>ไม่มีภาพ</p>"}{wf}{diag}</main>')
    return page(f"{info['satellite']} {d.name} — {title}", body, depth=1)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="สร้างเว็บแกลเลอรีจาก passes/")
    ap.add_argument("-c", "--config", default=str(m.BASE_DIR / "config.yaml"))
    a = ap.parse_args()
    m.setup_logging()
    out = build(m.load_config(Path(a.config)))
    print(f"สร้างเว็บแล้ว: {out}/index.html")
