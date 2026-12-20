# Post-OTA checklist (the stuff that pins "exact build" breaks)

After the reboot onto the new slot, do these in order (5 min):

1. **Identity/triumph probe**
   ```bash
   adb shell 'getprop ro.boot.slot_suffix ro.build.display.id ro.boot.verifiedbootstate'
   adb shell 'su -c id; magisk -c'                     # uid=0 + 31.1…
   adb shell 'su -c "tail -5 /data/local/tmp/moto-ota-keeper/keeper.log"'   # ACTIVE SLOT FLIP … root SURVIVED
   adb shell 'getprop init.svc.adbd; settings get global adb_wifi_enabled'  # running + 1
   adb shell 'ls /data/adb/modules/'                   # access v3 + bloat still there
   ```
2. **Bump exact-build guards** (if you had them). Here: `phone-control.py`'s `guard()` dict
   (`ro.build.display.id` tuple, slot `_a|_b`), `app/charge-control.sh` line `[ "$(getprop ro.build.display.id)" = … ]`
   → `case … in OLD|NEW) ;; *) exit 1 ;; esac`. Anything else pinning build id: `grep -rln '111-1' tools app`.
3. **Re-deploy root-dependent helpers**: `charging-control.py refresh` needs live authority; after a build change the
   daemon died on its old-build guard → `charging-control.py recover` (reuses saved register qualification/policy 70/65,40/35) → `status` shows `fresh:true, daemonAlive, watchdogAlive`.
4. **Relaunch the kiosk app** if it sat at launcher: `am start -n com.bder.bedroom/.BedroomActivity`.
5. **Watcher**: `systemctl --user start moto-update-watch.service` (or wait ≤15 min) → journal has `new_build … slot _b … root true`;
   notify bridge logs `relayed rc=0`. `state.json` → `last_good_build` = new build.
6. **Keeper**: flags clean? `ls /data/local/tmp/moto-ota-keeper/` (`modem-rebuild-needed` should be absent or dealt with),
   `baseline.env` shows `ACTIVE_SLOT_SUFFIX=_b` and `BASE_*_a` = the new inactive (stock) hashes.
7. **Modem**: `getprop gsm.version.baseband` — if it changed vs staged patch: **do not run the old patched modem**;
   rebuild vegas-freedom relocation names off the new stock md1img and re-stage (`/data/local/tmp/md1img-patched.signed.img`),
   `rm modem-rebuild-needed`.
8. **Wireless debugging**: flip test `settings put global adb_wifi_enabled 0` → ≤30 s later reads `1` (access-reenable.log).
