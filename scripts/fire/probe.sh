#!/system/bin/sh
echo "== build: $(getprop ro.build.display.id) inc=$(getprop ro.build.version.incremental) device=$(getprop ro.product.device)"
echo "== boot: $(getprop sys.boot_completed) up=$(cut -d' ' -f1 /proc/uptime)s"
echo "== adb: port=$(getprop service.adb.tcp.port) adb_enabled=$(settings get global adb_enabled) wifi_on=$(settings get global wifi_on)"
echo "== wifi: $(dumpsys wifi | grep -m1 'Wi-Fi is') | ip=$(ip -4 addr show wlan0 2>/dev/null | grep -o 'inet [0-9.]*' | head -1)"
echo "== listen 5555: $(grep -c ':15B3 ' /proc/net/tcp /proc/net/tcp6 2>/dev/null | tr '\n' ' ')"
echo "== magisk: $(/sbin/magisk -c 2>/dev/null || magisk -c 2>/dev/null)"
echo "== modules:"; ls /data/adb/modules/ 2>&1
echo "== service.d:"; ls /data/adb/service.d/ 2>&1
echo "== module dirs detail:"; for m in /data/adb/modules/*/; do echo " -- $m"; cat "$m/module.prop" 2>/dev/null | head -4; done
echo "== charge status:"; cat /data/local/tmp/home-app-charge/status.json 2>/dev/null | head -c 900; echo
echo "== charge guards:"; ls /data/adb/home-panel-charge/ 2>&1 | head
echo "== charge procs:"; ps -A -o PID,ARGS | grep -E "charge-control|80-home|charge-cycle|watchdog" | grep -v grep | head -6
echo "== battery: $(dumpsys battery | grep -E 'level|status|plugged|temperature' | tr '\n' ' ')"
echo "== charge nodes:"
for f in /sys/devices/platform/charger/current_cmd /sys/devices/platform/charger/en_power_path; do [ -f "$f" ] && echo "$f = $(cat $f)"; done
echo "== resumed: $(dumpsys activity activities | grep -m1 ResumedActivity)"
echo "== kiosk-ish procs:"; ps -A -o ARGS | grep -iE "home|panel|kiosk|browser|webview" | grep -v grep | head -6
echo "== ota packages:"; pm list packages 2>/dev/null | grep -iE "ota|DeviceSoftware|kso|update|android.amazon" | head -20
echo "== ota package paths:"
for p in com.amazon.device.software.ota com.amazon.device.software.ota.override com.amazon.kindle.otter.oobe.forced.ota com.amazon.kindle.kso; do echo "$p: $(pm path $p 2>/dev/null | head -1)"; done
echo "== ota-suspect dirs:"; ls -d /system/priv-app/*[Oo]ta* /system/priv-app/*[Oo]TA* /system/app/*[Oo]ta* /product/priv-app/*[Oo]ta* 2>/dev/null | head -12
echo "== settings ota-ish:"; settings list global 2>/dev/null | grep -iE "ota|update" | head -8
