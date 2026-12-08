#!/usr/bin/env bash
# =====================================================================
#  ติดตั้งเว็บแกลเลอรี (nginx + รหัสผ่าน) และเปิดสาธารณะผ่าน Tailscale Funnel
#  ใช้:  bash setup_web.sh
#  รันซ้ำได้ (เช่นเปลี่ยนรหัสผ่าน)
# =====================================================================
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
PORT=8080
say() { echo -e "\n\033[1;36m==> $*\033[0m"; }

say "ติดตั้ง nginx"
sudo apt-get install -y nginx openssl

say "ตั้งชื่อผู้ใช้และรหัสผ่านสำหรับเข้าเว็บ"
read -r -p "ชื่อผู้ใช้ [meteor]: " WEB_USER
WEB_USER=${WEB_USER:-meteor}
while true; do
    read -r -s -p "รหัสผ่าน (อย่างน้อย 10 ตัว): " P1; echo
    read -r -s -p "ยืนยันรหัสผ่าน: " P2; echo
    [[ ${#P1} -ge 10 && "$P1" == "$P2" ]] && break
    echo "รหัสผ่านสั้นเกินไปหรือไม่ตรงกัน ลองใหม่"
done
HASH=$(printf '%s' "$P1" | openssl passwd -apr1 -stdin)
echo "$WEB_USER:$HASH" | sudo tee /etc/nginx/meteor-web.htpasswd >/dev/null
sudo chown root:www-data /etc/nginx/meteor-web.htpasswd
sudo chmod 640 /etc/nginx/meteor-web.htpasswd
unset P1 P2

say "ตั้งค่า nginx"
sed "s|__APP_DIR__|$APP_DIR|g" "$APP_DIR/nginx-meteor-web.conf.template" \
    | sudo tee /etc/nginx/sites-available/meteor-web >/dev/null
sudo ln -sf /etc/nginx/sites-available/meteor-web /etc/nginx/sites-enabled/meteor-web
sudo rm -f /etc/nginx/sites-enabled/default        # ปิดหน้าตัวอย่างของ nginx (ไฟล์ต้นฉบับยังอยู่)

# nginx (ผู้ใช้ www-data) ต้องผ่านโฟลเดอร์ home ได้ — เปิดแค่สิทธิ์ "ผ่าน" ไม่ใช่ "ดูรายชื่อไฟล์"
chmod o+x "$HOME" "$APP_DIR"
mkdir -p "$APP_DIR/passes" "$APP_DIR/site"
chmod o+rx "$APP_DIR/passes" "$APP_DIR/site"

say "สร้างหน้าเว็บจากข้อมูลที่มีอยู่"
"$APP_DIR/venv/bin/python" "$APP_DIR/gallery.py"

sudo nginx -t
sudo systemctl enable --now nginx
sudo systemctl reload nginx

say "เปิดเว็บสาธารณะผ่าน Tailscale Funnel (path / — ส่วน /img สำหรับ LINE ยังอยู่เหมือนเดิม)"
sudo tailscale funnel --bg --set-path=/ "http://127.0.0.1:$PORT"

say "ทดสอบ"
code_noauth=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:$PORT/")
echo "   ไม่ใส่รหัสผ่าน → HTTP $code_noauth (ต้องเป็น 401)"
DNS=$(tailscale status --json 2>/dev/null | python3 -c "import sys,json;print(json.load(sys.stdin)['Self']['DNSName'].rstrip('.'))" 2>/dev/null || true)
echo
echo "เสร็จแล้ว เปิดเว็บได้ที่:  https://${DNS:-<ชื่อเครื่อง>.ts.net}/"
echo "ชื่อผู้ใช้: $WEB_USER  (รหัสผ่านตามที่ตั้งไว้)"
echo "ดูสถานะ Funnel: tailscale funnel status"
