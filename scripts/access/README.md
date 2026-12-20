# moto_bedroom_access (v3) — USB + MTP + wireless-debugging watchdog

Magisk module (`/data/adb/modules/moto_bedroom_access/`): `service.sh` runs at
late_start as root. Boot: development settings, `adb_enabled=1`,
`adb_allowed_connection_time=0`, `svc usb setScreenUnlockedFunctions mtp`,
waits for `wlan0` DHCP, sets `adb_wifi_enabled=1`. **Then loops every 30 s
re-asserting `adb_wifi_enabled=1` whenever it flipped to 0** (log line in
`access-reenable.log`, state in `access-state`).

Why: Android turns the Wireless-debugging switch off on its own (network
trust/policy); the TLS port then rotates on re-enable — mDNS (`_adb-tls-connect._tcp`)
+ a paired host reconnect script picks up the new port automatically.

Install: `adb push service.sh module.prop customize.sh /sdcard/...` → zip
(`cd` and `zip -r ../moto_bedroom_access.zip .`) → Magisk "Install from storage",
or copy the dir to `/data/adb/modules/moto_bedroom_access` + reboot.

Proven: `settings put global adb_wifi_enabled 0` → within one poll it reads 1
again (`access-reenable.log`: `wireless debugging was 0 -> reasserted 1`), TLS
port 44243→40233, host reconnect resolves the new endpoint by itself.
