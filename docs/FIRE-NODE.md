# Node #2 — Fire HD 10 (trona, KFTRWI, Fire OS PS7331.x) as a set-and-forget wall panel

Same pattern as the Moto: a **Magisk watchdog module** + **systemless OTA kill** + host watchers in one fleet page.

## Already there on the panel (how it behaves on our unit)
- Root: SnuSnuRoot persistence (`su -c id` → magisk ctx; Magisk 30700), root survives reboots via arm/persistence APK;
  `persist.adb.tcp.port=5555` set ⇒ plain TCP `adb -s <ip>:5555` comes back by itself after reboot.
- Kiosk app `com.bder.homepanel/.PanelActivity` has BOOT_COMPLETED + LAUNCHER; `stay_on_while_plugged_in=7`.
- Charge controller `/data/adb/service.d/80-home-panel-charge.sh` (pause 80 / resume 78, thermal 40/35 °C,
  monthly deep cycle) writes `status.json`; MTK nodes `/sys/devices/platform/charger/current_cmd` ("0 1" = pause), `en_power_path`.

## Modules (scripts/fire/)
### fire_home_access v2 — access watchdog (`service.sh`, busybox sh, 30 s loop)
boot wait → `adb_enabled=1`, `stay_on_while_plugged_in=7`, `wifi_on=1`; when wlan0 has an IP:
if `:15B3` (5555) not in `/proc/net/tcp{,6}` → `setprop service.adb.tcp.port 5555; stop adbd; start adbd`;
if homepanel not `ResumedActivity` → `am start -n com.bder.homepanel/.PanelActivity`.
pid `<state>/watchdog.pid`, log `/data/local/tmp/fire_access/re-enable.log`, state file `state`.
Live: `su -c "stop adbd"` → next poll `tcp adb restarted listen_before=0` → host reconnects.

### fire_ota_block v1 — Amazon OTA dead
whiteout `.replace` for `DeviceSoftwareOTA`, `DeviceSoftwareOTAIdleOverride`, `com.amazon.kindle.otter.oobe.forced.ota`
under `system/priv-app/` + boot `pm disable-user` those 3 + `ota_disable_automatic_update=1`.
Unblock: `touch /data/adb/modules/fire_ota_block/disable && reboot` (or delete the dir).
LB: keep `DeviceSoftwareOTAContracts` (shared).

## Fleet watching
- `fire-node-watch.py` (mower-host, 15 min systemd timer): identity-guarded probes → state `~/.local/state/fire-node/state.json`
  (build_change / root_lost / access_down / ota_block_lost / charge_daemon / kiosk warn / offline×4), events → notify bridge.
- `moto-update-watch.py` (same host, 15 min) — Moto side; fleet fields (`access_watchdog_ok`, `charge{…}`) added so both cards match.
- `fleet-gen.py` (assistant host, 15 min) → `data/pages/hacker/node-fleet.html` (publish `assistant-page publish hacker node-fleet`).
