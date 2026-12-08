# ตัวรับข้อมูลภาพดาวเทียม (รันบนเครื่องวิเคราะห์)

ใช้แค่ Python 3.9+ ไม่ต้องติดตั้งไลบรารีเพิ่ม รันได้ทั้ง macOS, Linux และ Windows

## 1. สร้างรหัสลับ (token)
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```
เก็บไว้ใช้ทั้งฝั่งนี้และใน `config.yaml` ของ Pi

## 2. รันตัวรับ
```bash
python3 server.py --token "<token>" --port 8000 --data ./received
```
ให้สั่งวิเคราะห์อัตโนมัติทันทีที่รับครบ ใช้ `--on-complete` (`{dir}` = โฟลเดอร์ของรอบนั้น):
```bash
python3 server.py --token "<token>" --on-complete "python3 analyze.py {dir}"
```

## 3. ให้ Pi ส่งมาถึงเครื่องนี้ได้ (แนะนำ Tailscale)
ติดตั้ง Tailscale บนเครื่องนี้ด้วยบัญชีเดียวกับ Pi แล้วดูชื่อเครื่องด้วย `tailscale status`
การรับส่งผ่าน Tailscale ถูกเข้ารหัส และไม่ต้องเปิดพอร์ตบนเราเตอร์

## 4. ตั้งค่าที่ Pi (`config.yaml`)
```yaml
export:
  enabled: true
  url: "http://<ชื่อเครื่องนี้ใน Tailscale>:8000"
  token: "<token>"
  include: [images, cadu]
  send_failed: false
```
แล้วสั่งบน Pi:
```bash
./venv/bin/python meteor_rx.py export     # ทดสอบเชื่อมต่อ + ส่งงานที่ค้าง
sudo systemctl restart meteor-rx          # (เช็กก่อนว่าไม่อยู่ในช่วงดาวเทียมผ่าน)
```
ส่งรอบเก่าที่มีอยู่แล้วได้ด้วย `./venv/bin/python meteor_rx.py export passes/<รอบ>`

## ข้อมูลที่ได้
```
received/
└── 2026-11-27_0310_METEOR-M2-4/
    ├── metadata.json                       ข้อมูลรอบ (ดูด้านล่าง)
    ├── decoded_meteor_m2-x_lrpt/MSU-MR/*.png   ภาพทุกช่องสัญญาณ
    ├── decoded_meteor_m2-x_lrpt/*.cadu         ข้อมูลดาวเทียมแบบดิบ (นำไปประมวลผลใหม่ด้วย SatDump ได้)
    └── COMPLETE                            มีไฟล์นี้ = ได้รับครบและตรวจ sha256 แล้วทุกไฟล์
```
`metadata.json`:
```json
{
  "schema": "meteor-rx/pass/v1",
  "pass_id": "2026-11-27_0310_METEOR-M2-4",
  "station": {"latitude": 13.7286, "longitude": 100.7757, "altitude_m": 10},
  "satellite": "METEOR-M2 4", "norad_id": 59051,
  "aos": "2026-11-27T03:10:12+07:00", "los": "2026-11-27T03:22:40+07:00",
  "max_elevation_deg": 87.1234, "frequency_mhz": 137.9,
  "success": true, "pipeline": "meteor_m2-x_lrpt",
  "signal_db": 8.1,
  "files": [{"name": "decoded_meteor_m2-x_lrpt/MSU-MR/msu_mr_rgb_221.png", "size": 11304190, "sha256": "..."}],
  "sent_at": "2026-11-26T20:25:03+00:00"
}
```
ให้โปรแกรมวิเคราะห์อ่านเฉพาะรอบที่มีไฟล์ `COMPLETE` เพื่อไม่ให้อ่านข้อมูลที่ส่งยังไม่ครบ

## API
ทุกคำขอต้องมี header `Authorization: Bearer <token>`
| คำขอ | ใช้ทำอะไร |
|---|---|
| `GET /api/v1/health` | ทดสอบการเชื่อมต่อและ token |
| `POST /api/v1/passes` | ส่งข้อมูลรอบ (JSON ต้องมี `pass_id`) |
| `PUT /api/v1/passes/<pass_id>/files/<path>` | ส่งไฟล์ทีละไฟล์ ต้องมี header `X-Content-SHA256` |
| `POST /api/v1/passes/<pass_id>/complete` | แจ้งว่าส่งครบ (ตัวรับตรวจว่ามีไฟล์ครบตาม metadata) |

ส่งซ้ำได้โดยไม่เกิดข้อมูลซ้ำซ้อน ไฟล์ที่ sha256 ไม่ตรงจะถูกปฏิเสธ และชื่อไฟล์ที่พยายามออกนอกโฟลเดอร์จะถูกปฏิเสธ
ถ้าระบบวิเคราะห์ของคุณมี API อยู่แล้ว ให้ทำ 4 คำขอนี้ตามรูปแบบเดียวกัน Pi ก็ส่งได้ทันทีโดยไม่ต้องแก้อะไร
