# Always-on wireless debugging (the thing that keeps turning itself off)

## Symptom

`adb_wifi_enabled` flips back to `0` on its own (network-trust/policy). Re-enable in Settings →
pairing port changes (TLS port random). You want: **it comes back by itself** and the host finds the new port.

## The module (v3) — `scripts/access/service.sh`

`/data/adb/modules/moto_bedroom_access/service.sh` (Magisk late_start, root):

1. wait `sys.boot_completed=1` (≤180 loops), guard `ro.product.device=nevada`
2. `settings put global development_settings_enabled 1; adb_enabled 1; adb_allowed_connection_time 0`
3. `svc usb setScreenUnlockedFunctions mtp` (keep default MTP)
4. wait until `ip -4 addr show wlan0` has an IP (DHCP), sleep 5 (trusted-AP records settle)
5. `settings put global adb_wifi_enabled 1` → state file `access-state` (`wireless_enabled`)
6. **loop forever, every 30 s:** if `adb_wifi_enabled != 1` and wlan0 has an IP →
   `settings put global adb_wifi_enabled 1`; on transition append
   `$(date +%s) wireless debugging was 0 -> reasserted 1` to `access-reenable.log`.
   Also re-asserts `adb_enabled=1` and `adb_allowed_connection_time=0` if they drift.

Proved live: set `0` → within one poll → `1`, port 44243→40233, host auto-reconnected.

## Host side (paired TLS ADB, mDNS)

- Phone advertises `_adb-tls-connect._tcp` (`adb-<serial>-<rand>._adb-tls-connect._tcp`, TXT `service_name` etc.).
- Reconnect loop (20 s): `avahi-browse -rtp _adb-tls-connect._tcp` → filter `fields[3].startswith('adb-'+serial+'-')`
  → `adb connect ip:port`; also keep an already-connected transport alive if Avahi times out.
  Verify identity each time: `getprop ro.serialno ro.product.device ro.boot.hardware.sku` == `[serial, nevada, XT2615V]`.
  (The Fire tablet on the same host shows up too — the identity check is what keeps you from touching it; never
  `adb kill-server`.)
- Paired keys live in the phone's `/data/misc/adb/adb_tls_keys` from the one-time "Pair device with pairing code".
- `adb shell settings get global adb_wifi_enabled` is your truth probe (`1`). After a re-enable, old endpoints
  show `offline` in `adb devices` — harmless: `adb disconnect <offline-ep>`.
- Scriptable endpoint: write current `ip:port` into a small JSON (`wireless-status.json`), everything else
  (watcher, ota_ui) reads it.

## Do **not** confuse with `adb tcpip 5555`

Legacy plain-TCP works too (`setprop service.adb.tcp.port 5555; stop adbd; start adbd`) but it's unencrypted
and duplicates state with the toggle. The TLS watchdog path above is the one that survived reboots + OTA.
