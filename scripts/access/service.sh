#!/system/bin/sh
MODDIR=${0%/*}
STATE="$MODDIR/access-state"
echo waiting_for_boot > "$STATE"
# Owner requested unattended control on the home LAN. Retain ADB RSA/TLS authentication.
count=0
while [ "$(getprop sys.boot_completed)" != "1" ] && [ "$count" -lt 180 ]; do
  sleep 2
  count=$((count + 1))
done
[ "$(getprop sys.boot_completed)" = "1" ] || exit 0
[ "$(getprop ro.product.device)" = "nevada" ] || exit 0
settings put global development_settings_enabled 1
settings put global adb_enabled 1
settings put global adb_allowed_connection_time 0
svc usb setScreenUnlockedFunctions mtp
# Wait for association and DHCP, not just the Wi-Fi switch being on.
echo waiting_for_wifi_address > "$STATE"
count=0
while ! ip -4 addr show wlan0 2>/dev/null | grep -q 'inet '; do
  [ "$count" -lt 90 ] || break
  sleep 2
  count=$((count + 1))
done
# Let Android finish restoring the saved trusted AP records after network startup.
sleep 5
settings put global adb_wifi_enabled 1
sleep 3
if [ "$(settings get global adb_wifi_enabled)" = "1" ]; then
  echo wireless_enabled > "$STATE"
else
  echo wireless_needs_network_trust > "$STATE"
fi
# v3 watchdog: Android (network-trust handling / system policy / sleep) can flip
# adb_wifi_enabled back to 0 minutes or hours after boot. Re-assert it within 30 s,
# every time, forever. Needs a Wi-Fi address first so the flag sticks as trusted.
while true; do
  sleep 30
  [ "$(getprop ro.product.device)" = "nevada" ] || exit 0
  [ "$(settings get global adb_enabled)" = "1" ] || settings put global adb_enabled 1
  [ "$(settings get global adb_allowed_connection_time)" = "0" ] || settings put global adb_allowed_connection_time 0
  w="$(settings get global adb_wifi_enabled)"
  if [ "$w" != "1" ]; then
    if ip -4 addr show wlan0 2>/dev/null | grep -q 'inet '; then
      settings put global adb_wifi_enabled 1
      sleep 3
      if [ "$(settings get global adb_wifi_enabled)" = "1" ]; then
        echo "$(date +%s) wireless debugging was $w -> reasserted 1" >> "$MODDIR/access-reenable.log"
        echo wireless_enabled > "$STATE"
      fi
    fi
  fi
done
