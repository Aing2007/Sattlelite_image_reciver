#!/usr/bin/env bash
# =====================================================================
#  ติดตั้ง METEOR-M LRPT Auto Receiver บน Raspberry Pi 5 (64-bit)
#  ใช้:  bash install.sh
# =====================================================================
set -euo pipefail

SATDUMP_VERSION="${SATDUMP_VERSION:-1.2.2}"
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
USER_NAME="$(id -un)"
SRC_DIR="$HOME/src"

say()  { echo -e "\n\033[1;36m==> $*\033[0m"; }
warn() { echo -e "\033[1;33m[!] $*\033[0m"; }

[ "$(uname -m)" = "aarch64" ] || warn "ไม่ใช่ระบบ 64-bit (aarch64) — สคริปต์นี้ออกแบบสำหรับ Raspberry Pi OS 64-bit"

# ---------- 1. แพ็กเกจระบบ ----------
say "ติดตั้งแพ็กเกจที่จำเป็น"
sudo apt-get update
sudo apt-get install -y \
  git build-essential cmake g++ pkgconf \
  libfftw3-dev libpng-dev libtiff-dev libjemalloc-dev libcurl4-openssl-dev \
  libnng-dev libzstd-dev libhdf5-dev libomp-dev libdbus-1-dev \
  librtlsdr-dev rtl-sdr \
  python3-venv python3-pip
# ชื่อแพ็กเกจ VOLK ต่างกันตามเวอร์ชัน OS
sudo apt-get install -y libvolk-dev 2>/dev/null || sudo apt-get install -y libvolk2-dev
# แพ็กเกจเสริม (ถ้าไม่มีก็ข้าม)
for pkg in ocl-icd-opencl-dev libglfw3-dev portaudio19-dev libsqlite3-dev; do
  sudo apt-get install -y "$pkg" 2>/dev/null || warn "ข้าม $pkg"
done

# ---------- 2. RTL-SDR ----------
say "ตั้งค่า RTL-SDR (ปิดไดรเวอร์ทีวี DVB-T)"
sudo tee /etc/modprobe.d/blacklist-rtlsdr.conf >/dev/null <<'EOF'
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2830
EOF
sudo modprobe -r dvb_usb_rtl28xxu 2>/dev/null || true
sudo usermod -aG plugdev "$USER_NAME" || true

# ---------- 3. SatDump ----------
if command -v satdump >/dev/null 2>&1; then
  say "พบ satdump แล้ว ข้ามการ build"
else
  say "Build SatDump $SATDUMP_VERSION (CLI, ไม่มี GUI) — ใช้เวลาประมาณ 20–40 นาที"
  mkdir -p "$SRC_DIR"
  cd "$SRC_DIR"
  rm -rf SatDump
  git clone --depth 1 --branch "$SATDUMP_VERSION" https://github.com/SatDump/SatDump.git
  cd SatDump
  mkdir -p build && cd build
  cmake -DCMAKE_BUILD_TYPE=Release -DBUILD_GUI=OFF -DCMAKE_INSTALL_PREFIX=/usr ..
  # RAM น้อยกว่า 6 GB ใช้ 2 งานพร้อมกัน กันหน่วยความจำเต็ม
  MEM_GB=$(awk '/MemTotal/ {printf "%d", $2/1024/1024}' /proc/meminfo)
  JOBS=$([ "$MEM_GB" -ge 6 ] && nproc || echo 2)
  make -j"$JOBS"
  sudo make install
  sudo ldconfig
  cd "$APP_DIR"
fi

# ---------- 4. Python ----------
say "สร้าง Python virtual environment"
cd "$APP_DIR"
python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt

mkdir -p data passes public
chmod 600 config.yaml   # มี token ของ LINE อยู่ข้างใน

# ---------- 5. systemd ----------
say "ติดตั้ง systemd service"
sed -e "s|__USER__|$USER_NAME|g" -e "s|__APP_DIR__|$APP_DIR|g" meteor-rx.service.template \
  | sudo tee /etc/systemd/system/meteor-rx.service >/dev/null
sudo systemctl daemon-reload

say "ติดตั้งเสร็จ"
cat <<EOF

ขั้นต่อไป:
  1) sudo reboot                      (ให้การปิดไดรเวอร์ DVB-T มีผล)
  2) rtl_test -t                      (ตรวจว่าเห็น RTL-SDR)
  3) nano $APP_DIR/config.yaml        (ใส่พิกัด และ token/ID ของ LINE)
  4) $APP_DIR/venv/bin/python $APP_DIR/meteor_rx.py test-line
  5) $APP_DIR/venv/bin/python $APP_DIR/meteor_rx.py list
  6) sudo systemctl enable --now meteor-rx
EOF
