#!/usr/bin/env bash
# =====================================================================
#  ปิดระบบรับภาพเก่า "meteor_station" ที่แย่ง RTL-SDR กับ meteor-rx
#  - ค้นหาทุกจุดที่เปิดมัน แล้วแสดงรายการให้ดูก่อน → ยืนยันแล้วจึงปิด
#  - ไม่ลบไฟล์ใดๆ: สำรองไว้ทั้งหมด เปิดกลับได้
#  - ไม่แตะ meteor-rx
#  ใช้:  bash stop_old_station.sh
# =====================================================================
set -uo pipefail

PAT='meteor[_-]?station'                 # ชื่อระบบเก่า (regex)
KEEP='meteor-rx.service'                 # service ของเรา ห้ามแตะ
R="${STOP_STATION_ROOT:-}"               # ใช้ตอนทดสอบเท่านั้น
BK="$HOME/old_station_backup_$(date +%Y%m%d_%H%M%S)"
SUDO="${STOP_STATION_SUDO-sudo}"

say()  { echo -e "\033[1;36m$*\033[0m"; }
item() { echo "   • $*"; }

sys_units=(); user_units=(); pids=(); pid_cmds=(); cron_user=0; cron_root=0
crond_files=(); at_jobs=(); shell_files=(); autostart=()

add_unique() { local -n arr=$1; local v=$2; for x in "${arr[@]}"; do [[ $x == "$v" ]] && return; done; arr+=("$v"); }

# ---------- 1. systemd (system / user) ----------
scan_units() {   # $1 = ชื่ออาร์เรย์, ที่เหลือ = โฟลเดอร์
    local arr=$1; shift
    local d f u
    for d in "$@"; do
        [[ -d $d ]] || continue
        while IFS= read -r f; do
            u=$(basename "$f")
            [[ $u == "$KEEP" ]] && continue
            add_unique "$arr" "$u"
            # timer ที่สั่ง service นี้ (ไฟล์ timer มักไม่มีชื่อ meteor_station อยู่ข้างใน)
            if [[ $u == *.service ]]; then
                local base=${u%.service} t
                for t in "$d/$base.timer" $(grep -rlsE "^Unit=$u" "$d" --include='*.timer'); do
                    [[ -f $t ]] && add_unique "$arr" "$(basename "$t")"
                done
            fi
        done < <(grep -rlsE "$PAT" "$d" --include='*.service' --include='*.timer')
    done
}
scan_units sys_units  "$R/etc/systemd/system" "$R/lib/systemd/system" "$R/usr/lib/systemd/system" "$R/run/systemd/transient"
scan_units user_units "$HOME/.config/systemd/user" "$R/run/user/$(id -u)/systemd/transient"

# ---------- 2. โปรเซสที่กำลังทำงาน + unit ที่เป็นเจ้าของ ----------
while read -r pid cmd; do
    [[ -z ${pid:-} || $pid == "$$" ]] && continue
    [[ $cmd == *stop_old_station* || $cmd == *.vscode-server* ]] && continue
    pids+=("$pid"); pid_cmds+=("$pid ${cmd:0:100}")
    cg=$(cat "/proc/$pid/cgroup" 2>/dev/null | tail -1)
    unit=$(sed -n 's#.*/\([^/]*\.service\)$#\1#p' <<<"$cg")
    case "$unit" in ""|"$KEEP"|cron.service|atd.service|ssh.service|user@*.service) ;;
        *) if [[ $cg == *"/user@"* ]]; then add_unique user_units "$unit"; else add_unique sys_units "$unit"; fi ;;
    esac
done < <(pgrep -af "$PAT" 2>/dev/null)

# ---------- 3. cron / at ----------
crontab -l 2>/dev/null | grep -qE "^[^#]*$PAT" && cron_user=1
$SUDO crontab -l 2>/dev/null | grep -qE "^[^#]*$PAT" && cron_root=1
for f in "$R/etc/crontab" "$R"/etc/cron.d/*; do
    [[ -f $f ]] && grep -qE "^[^#]*$PAT" "$f" && crond_files+=("$f")
done
if command -v atq >/dev/null 2>&1; then
    for j in $($SUDO atq 2>/dev/null | awk '{print $1}'); do
        $SUDO at -c "$j" 2>/dev/null | grep -qE "$PAT" && at_jobs+=("$j")
    done
fi

# ---------- 4. สคริปต์ตอนล็อกอิน / autostart ----------
for f in "$HOME/.bashrc" "$HOME/.profile" "$HOME/.bash_profile" "$R/etc/rc.local"; do
    [[ -f $f ]] && grep -qE "^[^#]*$PAT" "$f" && shell_files+=("$f")
done
for f in "$HOME"/.config/autostart/*.desktop; do
    [[ -f $f ]] && grep -qE "$PAT" "$f" && autostart+=("$f")
done

# ---------- แสดงสิ่งที่จะทำ ----------
total=$(( ${#sys_units[@]} + ${#user_units[@]} + ${#pids[@]} + cron_user + cron_root + ${#crond_files[@]} \
          + ${#at_jobs[@]} + ${#shell_files[@]} + ${#autostart[@]} ))
say "\n==== พบจุดที่เปิด meteor_station ===="
for u in "${sys_units[@]}";  do item "systemd: $u  → ปิดและไม่ให้เปิดตอนบูต"; done
for u in "${user_units[@]}"; do item "systemd (ผู้ใช้): $u  → ปิดและไม่ให้เปิดตอนบูต"; done
(( cron_user )) && item "crontab ของ $(id -un)  → ใส่ # หน้าบรรทัดที่เกี่ยวข้อง"
(( cron_root )) && item "crontab ของ root  → ใส่ # หน้าบรรทัดที่เกี่ยวข้อง"
for f in "${crond_files[@]}"; do item "$f  → ใส่ # หน้าบรรทัดที่เกี่ยวข้อง"; done
for j in "${at_jobs[@]}";     do item "งานตั้งเวลา (at) หมายเลข $j  → ลบออกจากคิว"; done
for f in "${shell_files[@]}"; do item "$f  → ใส่ # หน้าบรรทัดที่เกี่ยวข้อง"; done
for f in "${autostart[@]}";   do item "$f  → ย้ายไปเก็บในโฟลเดอร์สำรอง"; done
for c in "${pid_cmds[@]}"; do item "โปรเซสที่ทำงานอยู่: $c  → หยุด"; done

if (( total == 0 )); then
    echo "   ไม่พบจุดที่เปิดอยู่ตอนนี้"
    echo "   ถ้ารอบ M2-4 ถัดไปยังชนอีก ระบบเราจะบันทึกชื่อโปรเซสไว้ใน log ให้ส่ง log นั้นมา"
    exit 0
fi

echo
read -r -p "ยืนยันปิดทั้งหมดข้างบน? (ไฟล์ทั้งหมดจะถูกสำรองไว้) [y/N] " ans
[[ $ans =~ ^[Yy]$ ]] || { echo "ยกเลิก ไม่มีอะไรถูกเปลี่ยน"; exit 0; }
mkdir -p "$BK"

# ---------- ลงมือ ----------
comment_out() {   # $1 = ไฟล์, $2 = ใช้ sudo ไหม
    local f=$1 s=${2:-}
    $s cp -p "$f" "$BK/$(echo "$f" | tr '/' '_')"
    $s sed -i -E "/^[^#]*$PAT/ s/^/# [ปิดโดย stop_old_station] /" "$f"
}
for u in "${sys_units[@]}"; do
    $SUDO systemctl stop "$u" 2>/dev/null
    $SUDO systemctl disable "$u" 2>/dev/null
    echo "$u" >> "$BK/systemd_units.txt"
done
for u in "${user_units[@]}"; do
    systemctl --user stop "$u" 2>/dev/null
    systemctl --user disable "$u" 2>/dev/null
    echo "$u" >> "$BK/systemd_user_units.txt"
done
if (( cron_user )); then
    crontab -l > "$BK/crontab_user.txt"
    sed -E "/^[^#]*$PAT/ s/^/# [ปิดโดย stop_old_station] /" "$BK/crontab_user.txt" | crontab -
fi
if (( cron_root )); then
    $SUDO crontab -l > "$BK/crontab_root.txt"
    sed -E "/^[^#]*$PAT/ s/^/# [ปิดโดย stop_old_station] /" "$BK/crontab_root.txt" | $SUDO crontab -
fi
for f in "${crond_files[@]}"; do comment_out "$f" "$SUDO"; done
for j in "${at_jobs[@]}"; do $SUDO at -c "$j" > "$BK/at_job_$j.txt" 2>/dev/null; $SUDO atrm "$j"; done
for f in "${shell_files[@]}"; do
    if [[ $f == "$HOME"/* ]]; then comment_out "$f"; else comment_out "$f" "$SUDO"; fi
done
for f in "${autostart[@]}"; do mv "$f" "$BK/"; done
for p in "${pids[@]}"; do $SUDO kill "$p" 2>/dev/null; done
sleep 3
for p in "${pids[@]}"; do kill -0 "$p" 2>/dev/null && $SUDO kill -9 "$p" 2>/dev/null; done

# ---------- ตรวจผล ----------
say "\n==== ผลลัพธ์ ===="
left=$(pgrep -af "$PAT" 2>/dev/null | grep -vE 'stop_old_station|\.vscode-server')
if [[ -z $left ]]; then
    echo "   ✅ ไม่มีโปรเซสของ meteor_station ทำงานอยู่แล้ว"
else
    echo "   ⚠️ ยังมีโปรเซสเหลืออยู่:"; echo "$left"
fi
echo "   meteor-rx: $(systemctl is-active meteor-rx 2>/dev/null)"
echo "   ไฟล์สำรอง: $BK"
echo "   (ไฟล์และภาพใน ~/meteor_station ยังอยู่ครบ ไม่ได้ลบ)"
cat > "$BK/วิธีเปิดกลับ.txt" <<EOF
เปิด meteor_station กลับ (ควรปิด meteor-rx ก่อน: sudo systemctl disable --now meteor-rx)
- systemd:      sudo systemctl enable --now <ชื่อใน systemd_units.txt>
- systemd ผู้ใช้: systemctl --user enable --now <ชื่อใน systemd_user_units.txt>
- crontab:      crontab crontab_user.txt   /   sudo crontab crontab_root.txt
- ไฟล์อื่น:       คัดลอกไฟล์สำรองในโฟลเดอร์นี้กลับไปที่เดิม (ชื่อไฟล์ = path เดิมที่ / ถูกแทนด้วย _)
EOF
echo "   วิธีเปิดกลับ: $BK/วิธีเปิดกลับ.txt"
