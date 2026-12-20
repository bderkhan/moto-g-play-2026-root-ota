#!/system/bin/sh
echo "== build: $(getprop ro.build.display.id) inc=$(getprop ro.build.version.incremental) up=$(cut -d' ' -f1 /proc/uptime)s"
echo "== adb: prop=$(getprop service.adb.tcp.port) listen=$(grep -c ':15B3 ' /proc/net/tcp /proc/net/tcp6 2>/dev/null | awk -F: '{s+=$2} END{print s+0}') adb_enabled=$(settings get global adb_enabled)"
echo "== magisk: $(/sbin/magisk -c 2>/dev/null)"
echo "== modules:"; ls /data/adb/modules/ 2>&1; for m in /data/adb/modules/*/; do [ -f "$m/module.prop" ] && echo "   $m: $(grep -E '^version=' $m/module.prop)"; done
echo "== fire_home_access watchdog:"; ps -A -o PID,ARGS | grep -E "fire_home_access|service.sh" | grep -v grep | head -3
echo "   state: $(cat /data/local/tmp/fire_access/state 2>/dev/null)"
echo "   log tail: $(tail -3 /data/local/tmp/fire_access/re-enable.log 2>/dev/null | tr '\n' '|')"
echo "== ota block:"; for p in com.amazon.device.software.ota com.amazon.device.software.ota.override com.amazon.kindle.otter.oobe.forced.ota; do echo "   $p path=[$(pm path $p 2>/dev/null | head -1)] enabled=$(dumpsys package $p 2>/dev/null | grep -m1 -E '^ *enabled=' | tr -d ' ')"; done
echo "   apk visible? $(ls /system/priv-app/DeviceSoftwareOTA 2>&1 | tr '\n' ' ')"
echo "   ota_disable=$(settings get global ota_disable_automatic_update)"
echo "== kiosk: $(dumpsys activity activities | grep -m1 ResumedActivity | cut -c1-120)"
echo "== charge: $(cat /data/local/tmp/home-app-charge/status.json 2>/dev/null | head -c 260)"
echo; echo "   daemon: $(ps -A -o PID,ARGS | grep '80-home-panel-charge.sh --daemon' | grep -v grep | head -1)"
echo "== stay_on=$(settings get global stay_on_while_plugged_in) wifi_on=$(settings get global wifi_on)"
