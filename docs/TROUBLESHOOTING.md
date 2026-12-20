# Troubleshooting / gotchas (all bitten in real life)

| Symptom | Cause → fix |
| --- | --- |
| App: *"Package verification failed — not compatible with current software version"* | `VerifyPayloadApplicable` source hash mismatch. `logcat \| grep update_engine` names partition+blocks (init_boot → md1img → lk). dd stock copy back, re-check. Status code 450 = `STATUS_FAIL_PAYLOAD_METADATA_VERIFY`. |
| verify ok → `session 0` → keeper `dd: Operation not permitted` | update_engine marks target slot **RO** at completion → `blockdev --setrw /dev/block/by-name/init_boot_b md1img_b` (keep dtbo_b ro!). Keeper retries next confirm. |
| keeper `flock: Bad file descriptor` / `another keeper instance` | Android toybox `flock -n N` + `exec N>file` FD path is broken (EBADF). Script now uses a **pidfile** (`keeper.pid`, /proc/<pid>/cmdline check). Same for `exec 9>`. |
| keeper re-triggers every ~2 min after success | `set_base` edited file but in-memory `BASE_*` (get_base reads vars) stayed old — fixed with `eval "BASE_$1$SUF=\"$2\""` + `. "$BASELINE"` at the end of `refresh_baselines`. |
| keeper decided "ota-shipped-no-modem (unchanged vs baseline)" on a retry like ours | 1st trigger had already bumped MD1 baseline then failed on init_boot RO → re-trigger compares current==baseline. Result was fine because baseband identical; if baseband changed, trust the flag + your grep. |
| baseband scan: `grep -a -o 'MT6835N[A-Za-z0-9._-]*' md1img_dump \| sort \| uniq -c` | do this on the evidence dump before believing any modem decision. 332R == 332R → patched carry-over is safe. |
| `adb shell su -c "..."` quoting eats `$()` | push a tiny .sh to `/data/local/tmp/x.sh` and `su -c "sh /data/local/tmp/x.sh"`. (Used it everywhere; keep the habit.) |
| on-device `python3` lacks capnp/numpy | `PYTHONPATH=/data/openpilot /usr/local/venv/bin/python3`; for params, just `cat /data/params/d/<Name>` (plain files). |
| device clock is months old after power-off | no RTC battery — boots at build date (swaglog says "Oct 15"!). Date evidence by route `initData.wallTimeNanos`, not swaglog. |
| `adb_wifi_enabled` drops again | access v3 watchdog (30 s) — check `ps -A -o ARGS \| grep service.sh` and `access-reenable.log`. Recovery added `settings put adb_enabled 1` too. |
| old TLS endpoints say `offline` | port rotated on re-enable → `adb disconnect host:port`; mDNS browse (`avahi-browse -rtp _adb-tls-connect._tcp`) → new port. |
| panel/logo stuck at boot after OTA? | A/B slot is saved: `fastboot --set-active=a` or in-Android `su -c "bootctl set-active-boot-slot 0"` (`/data/adb/magisk/bootctl`). Our stock 111-3 lk_b booted unlocked without issue. |
| magisk boot_patch on bootloop-y image | `KEEPVERITY=true KEEPFORCEENCRYPT=true PREINITDEVICE=sdc18` (ours; verify your metadata device), run inside `/data/adb/magisk` (needs magiskboot). |
| watcher events not notifying | notify-command is yours: `scripts/watch/notify-bridge.sh` logs to `~/.local/state/moto-update-watch/notify.log` and (optional) `MOTW_RELAY_SSH` + `MOTW_RELAY_KEY` → `bot-notify`. Run `bot-notify` on the relay box; test: `echo hi \| ssh -i key you@relay relay`. |
