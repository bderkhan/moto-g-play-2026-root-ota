#!/system/bin/sh
# Fire HD 10 (trona) access watchdog: adb tcp 5555 always listening, wifi on,
# kiosk panel foreground, stay-awake while plugged. Idempotent; restarts adbd
# ONLY when the TCP port is actually gone.
MODDIR=${0%/*}
LOG=/data/local/tmp/fire_access
mkdir -p "$LOG" 2>/dev/null
LOG="$LOG/re-enable.log"; STATE=/data/local/tmp/fire_access/state; PIDF=/data/local/tmp/fire_access/watchdog.pid
if [ -f "$PIDF" ]; then p=$(cat "$PIDF" 2>/dev/null); [ -n "$p" ] && kill -0 "$p" 2>/dev/null && exit 0; fi
trap '' HUP; (trap '' HUP; echo $$ > "$PIDF")
echo $$ > "$PIDF"
note() { echo "$(date +%s) $*" >> "$LOG"; [ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt 200 ] && tail -80 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"; }
i=0; while [ $i -lt 180 ] && [ "$(getprop sys.boot_completed)" != 1 ]; do i=$((i+1)); sleep 1; done
[ "$(getprop ro.product.device)" = "trona" ] || exit 1

ensure() {
  changed=""
  if [ "$(settings get global adb_enabled 2>/dev/null)" != 1 ]; then settings put global adb_enabled 1; changed="$changed adb_enabled"; fi
  if [ "$(settings get global stay_on_while_plugged_in 2>/dev/null)" != 7 ]; then settings put global stay_on_while_plugged_in 7; changed="$changed stay_on"; fi
  if [ "$(settings get global wifi_on 2>/dev/null)" != 1 ]; then svc wifi enable; changed="$changed wifi_on"; fi
  IP=$(ip -4 addr show wlan0 2>/dev/null | grep -o 'inet [0-9.]*' | head -1 | cut -d' ' -f2)
  if [ -n "$IP" ]; then
    LISTEN=$(grep -c ':15B3 ' /proc/net/tcp /proc/net/tcp6 2>/dev/null | awk -F: '{s+=$2} END{print s+0}')
    PROP=$(getprop service.adb.tcp.port)
    if [ "${LISTEN:-0}" = 0 ]; then
      setprop service.adb.tcp.port 5555
      stop adbd 2>/dev/null; sleep 1; start adbd 2>/dev/null; sleep 1
      note "tcp adb restarted: prop=$(getprop service.adb.tcp.port) listen_before=${LISTEN:-0} changed=$changed"
      changed="$changed adb_tcp"
    elif [ "$PROP" != "5555" ]; then
      setprop service.adb.tcp.port 5555   # already listening; just re-set prop
    fi
  fi
  if ! dumpsys activity activities 2>/dev/null | grep -m1 ResumedActivity | grep -q com.bder.homepanel; then
    am start -n com.bder.homepanel/.PanelActivity >/dev/null 2>&1
    changed="$changed kiosk"
  fi
  echo "$(date +%s) ip=${IP:-none} adb_wifi=$(getprop service.adb.tcp.port) listen=$(grep -c ':15B3 ' /proc/net/tcp /proc/net/tcp6 2>/dev/null | awk -F: '{s+=$2} END{print s+0}') changed=[$changed]" > "$STATE"
  [ -n "$changed" ] && note "ensure: $changed"
}
ensure
while :; do sleep 30; ensure; done
