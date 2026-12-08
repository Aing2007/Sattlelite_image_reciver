# METEOR-M LRPT Auto Receiver (Raspberry Pi 5)

รับภาพดาวเทียม METEOR-M2 3 / M2 4 อัตโนมัติด้วย RTL-SDR + SatDump แล้วแจ้งเตือนเข้า LINE Official Account เมื่อถอดรหัสสำเร็จ

```
คำนวณรอบผ่าน → รอ → satdump record (IQ) → ถอดรหัส 72k → (ไม่ได้ภาพ → ลอง 80k) → แจ้ง LINE → จัดเก็บ
```

## ไฟล์ในชุดนี้
| ไฟล์ | หน้าที่ |
|---|---|
| `install.sh` | ติดตั้งทุกอย่าง (แพ็กเกจ, ไดรเวอร์ RTL-SDR, build SatDump, Python, systemd) |
| `config.yaml` | ค่าตั้งทั้งหมด — แก้เฉพาะไฟล์นี้ |
| `meteor_rx.py` | โปรแกรมหลัก |
| `meteor-rx.service.template` | ต้นแบบ systemd service (install.sh สร้างให้เอง) |
| `requirements.txt` | ไลบรารี Python |
| `selftest.py` | ตรวจระบบจริงบน Pi ทีละส่วน และทดสอบทั้งระบบ |
| `tests/`, `run_tests.sh` | ชุดทดสอบจำลอง (ไม่ใช้ฮาร์ดแวร์) |

---

## 1. คัดลอกไฟล์ขึ้น Pi (จากเครื่องคอม)
```bash
unzip meteor-rx.zip
scp -r meteor-rx pi@<IP-ของ-Pi>:~/
ssh pi@<IP-ของ-Pi>
```

## 2. ติดตั้ง
```bash
cd ~/meteor-rx
bash install.sh          # build SatDump ใช้เวลาประมาณ 20–40 นาที
sudo timedatectl set-timezone Asia/Bangkok
sudo reboot
```
หลังรีบูต ต่อ RTL-SDR แล้วทดสอบ:
```bash
rtl_test -t              # ต้องเห็น "Found 1 device(s)" และไม่มี error
satdump --help | head    # ต้องรันได้
```

> ถ้ารัน `install.sh` ผ่าน SSH แล้วกลัวหลุดกลางทาง ใช้ `tmux` (`sudo apt install tmux` → `tmux` → รันในนั้น ถ้าหลุดให้ `tmux attach`)

## 3. ตั้งค่า LINE Official Account (Messaging API)
1. สร้าง LINE OA ที่ LINE Official Account Manager แล้วเปิดใช้ **Messaging API** (Settings → Messaging API)
2. เข้า **LINE Developers Console** → เลือก Channel ของ OA
   - แท็บ **Messaging API** → **Channel access token (long-lived)** → กด Issue แล้วคัดลอก
   - แท็บ **Basic settings** → คัดลอก **Your user ID** (ขึ้นต้นด้วย `U`)
3. **เพิ่ม OA เป็นเพื่อน** ในแอป LINE ของคุณ (สแกน QR ในแท็บ Messaging API) — ถ้าไม่เพิ่มเพื่อน จะส่งไม่ถึง
4. ใส่ใน `config.yaml`:
```yaml
line:
  enabled: true
  channel_access_token: "token ที่คัดลอกมา"
  mode: push
  to: "Uxxxxxxxxxxxxxxxx"
```
- อยากให้แจ้งเพื่อนทุกคนของ OA → `mode: broadcast` (ไม่ต้องใส่ `to`)
- ข้อความที่ส่งนับรวมในโควตาข้อความต่อเดือนของแพ็กเกจ OA

ทดสอบ:
```bash
cd ~/meteor-rx
./venv/bin/python meteor_rx.py test-line
```

## 4. ตั้งพิกัดสถานี
แก้ `station:` ใน `config.yaml` เป็นพิกัดที่ตั้งเสา (ดูจาก Google Maps คลิกขวาที่จุด) แล้วดูรอบที่จะรับ:
```bash
./venv/bin/python meteor_rx.py list
```

## 5. เปิดใช้งานอัตโนมัติ
```bash
sudo systemctl enable --now meteor-rx
journalctl -u meteor-rx -f          # ดู log สด (Ctrl+C เพื่อออก)
```
หยุด / รีสตาร์ต (หลังแก้ config):
```bash
sudo systemctl stop meteor-rx
sudo systemctl restart meteor-rx
```

---

## ทดสอบระบบ

### A. ชุดทดสอบจำลอง (40 ข้อ ไม่ใช้ SDR / LINE จริง)
ใช้ SatDump ปลอมและดัก LINE API ไว้ ตรวจตรรกะของโปรแกรมทุกส่วน รันหลังแก้โค้ดหรืออัปเดต
```bash
./run_tests.sh
```
| กลุ่ม | ตรวจอะไร |
|---|---|
| Config | โหลดค่า, พิกัดผิด, ปิดดาวเทียมบางดวง |
| TLE | ใช้แคช, ดาวน์โหลดใหม่, เน็ตล่มใช้ไฟล์เดิม, ไม่มีไฟล์เลย |
| คำนวณรอบ | เวลา AOS < TCA < LOS, มุมเงยผ่านเกณฑ์, รอบทับกันเลือกตัวที่สูงกว่า |
| บันทึก | คำสั่ง `satdump record` ถูกต้อง, bias-tee, ดิสก์ไม่พอ, ไม่มีไฟล์ออก |
| ถอดรหัส | 72k สำเร็จ, สลับไป 80k, ล้มเหลวทั้งหมด, กรองภาพเล็ก |
| LINE | payload push/broadcast, ไม่ส่งถ้ายังไม่ใส่ token, 401 ไม่ลองซ้ำ, 500 ลองซ้ำ, ย่อภาพ |
| พื้นที่ | ลบ IQ เก่า, ลบโฟลเดอร์เก่า |
| **ทั้งระบบ** | ตัวจัดตาราง → บันทึก → ถอด → summary → แจ้ง LINE ครบวงจร (สำเร็จ / 80k / ล้มเหลว) |

### B. ตรวจของจริงบน Pi (`selftest.py`)
```bash
cd ~/meteor-rx
./venv/bin/python selftest.py                 # ตรวจพื้นฐาน: Python, config, เวลา, TLE, รอบผ่าน, SatDump, ดิสก์, service, RTL-SDR, LINE token
sudo systemctl stop meteor-rx                 # ต้องหยุด service ก่อนใช้ SDR ในขั้นต่อไป
./venv/bin/python selftest.py --sdr           # + บันทึกจริง 10 วิ วัดระดับสัญญาณ และลองสั่งถอดรหัส
./venv/bin/python selftest.py --send-line     # + ส่งข้อความทดสอบเข้า LINE จริง
./venv/bin/python selftest.py --e2e           # ทั้งระบบทันที: บันทึก 60 วิ → ถอด → แจ้ง LINE
./venv/bin/python selftest.py --e2e-pass      # ทั้งระบบกับรอบดาวเทียมจริงรอบถัดไป (รอจนถึงเวลา)
sudo systemctl start meteor-rx                # เปิดกลับเมื่อทดสอบเสร็จ
```
- ผลแสดงเป็น ✅ ผ่าน / ⚠️ เตือน / ❌ ไม่ผ่าน พร้อมวิธีแก้ และสรุปท้ายรายงาน
- ตรวจ LINE token ด้วย API ข้อมูลบอต และตรวจว่าผู้รับเป็นเพื่อนกับ OA แล้ว **โดยไม่เสียโควตาข้อความ** (จะเสียเฉพาะเมื่อใช้ `--send-line` / `--e2e`)
- `--e2e` ปกติจะ "ไม่ได้ภาพ" เพราะไม่มีดาวเทียมผ่าน แต่ยืนยันได้ว่าทุกขั้นต่อกันครบ และจะส่ง LINE แม้ไม่สำเร็จ
- `--sdr` บอกระดับสัญญาณรบกวน: อิ่มตัวเกิน 1% → ลด gain, RMS ต่ำกว่า 3 → สัญญาณอ่อน ตรวจเสา/สาย (เป็นเกณฑ์คร่าวๆ)
- ลำดับแนะนำ: `selftest.py` → `--sdr --send-line` → `--e2e` → `--e2e-pass` → เปิด service

## ผลลัพธ์
```
~/meteor-rx/passes/2026-11-24_0344_METEOR-M2-3/
├── decoded_meteor_m2-x_lrpt/   ← ภาพจาก SatDump
├── satdump.log                 ← log ของ SatDump รอบนี้
└── summary.json                ← สรุป: สำเร็จไหม, มุมเงย, รายชื่อภาพ
```
ดึงภาพมาดูบนคอม:
```bash
scp -r pi@<IP>:~/meteor-rx/passes/2026-11-24_0344_METEOR-M2-3 .
```

## คำสั่งทั้งหมด
| คำสั่ง | ใช้ทำอะไร |
|---|---|
| `meteor_rx.py list` | ดูรอบที่จะรับ 24 ชม. ข้างหน้า |
| `meteor_rx.py update-tle` | อัปเดตข้อมูลวงโคจรทันที |
| `meteor_rx.py test-line` | ทดสอบส่ง LINE |
| `meteor_rx.py now --sat "METEOR-M2 3" --duration 60` | บันทึก+ถอดรหัสทันที (ทดสอบ SDR) |
| `meteor_rx.py decode passes/.../baseband.s8 --sat "METEOR-M2 3"` | ถอดรหัสไฟล์ IQ ที่เก็บไว้ซ้ำ |

(ทุกคำสั่งรันด้วย `./venv/bin/python` ในโฟลเดอร์ `~/meteor-rx` และควร `sudo systemctl stop meteor-rx` ก่อนใช้ `now` เพราะ SDR ใช้ได้ทีละโปรแกรม)

## พื้นที่ดิสก์
ไฟล์ IQ 8-bit ที่ 1.024 Msps = 2.0480 MB/วินาที → รอบละประมาณ 10 นาทีใช้ราว 1.2288 GB
- ถอดรหัสสำเร็จ → ลบไฟล์ IQ ทันที (`keep_baseband_on_success: false`)
- ไม่สำเร็จ → เก็บไว้ 3 วันเพื่อถอดซ้ำ แล้วลบอัตโนมัติ
- โฟลเดอร์ภาพเก่ากว่า 30 วันถูกลบ (`keep_passes_days`)

## ส่งภาพเข้า LINE ด้วย (ไม่บังคับ)
LINE รับภาพเฉพาะจาก URL แบบ **HTTPS ที่เปิดจากอินเทอร์เน็ตได้** โปรแกรมจะย่อภาพแล้ววางใน `~/meteor-rx/public/` คุณต้องเปิดโฟลเดอร์นี้ออกเน็ตเอง เช่นด้วย Cloudflare Tunnel หรือ web server ที่มีโดเมน+HTTPS แล้วใส่:
```yaml
public_base_url: "https://โดเมนของคุณ/img"   # ชี้ไปที่โฟลเดอร์ public
```
ถ้าเว้นว่างไว้ จะส่งเฉพาะข้อความ

---

## แก้ปัญหา
| อาการ | สาเหตุ / วิธีแก้ |
|---|---|
| `rtl_test` บอก `usb_claim_interface error -6` | ไดรเวอร์ DVB-T ยังจับอยู่ → `sudo reboot` |
| `satdump.log` บอกไม่รู้จัก option | เวอร์ชัน SatDump ไม่ตรง ดู `satdump --help` แล้วแก้ใน `extra_record_args` / `extra_decode_args` หรือติดตั้งด้วย `SATDUMP_VERSION=1.2.2` |
| บันทึกได้แต่ไม่ได้ภาพทุกรอบ | ดูว่าดาวเทียมเปลี่ยนความถี่ไหม (137.9 ↔ 137.1) แก้ `frequency_hz`, ลองปรับ `gain`, ตรวจเสาอากาศ แล้วใช้คำสั่ง `decode` กับไฟล์ IQ ที่เก็บไว้ |
| LINE: HTTP 401 | token ผิดหรือหมดอายุ — ออก token ใหม่ |
| LINE: HTTP 400 | `to` ผิด หรือยังไม่ได้เพิ่ม OA เป็นเพื่อน |
| เวลาในข้อความผิด | `sudo timedatectl set-timezone Asia/Bangkok` และให้ Pi ต่อเน็ตเพื่อซิงก์เวลา (สำคัญมาก เวลาผิดจะรับผิดรอบ) |
| อยากดู log ย้อนหลัง | `~/meteor-rx/data/meteor-rx.log` |
