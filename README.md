# Moto G Play 2026 (nevada) — permanent root + always-on wireless debugging + **OTA survival**

Field-tested on a Straight Talk `XT2615V` (real OTA chain `W1WNS36.18-111-1` → `-3` → `-7` → `W1WN36.18-111-7-2`, patch 2026-08),
the same recipe as the `XT2615-3` AT&T Prepaid twin. Unlock the bootloader, Magisk in
`init_boot`, then let the phone **take real OTA updates** while root + the carrier/modem
patch survive unattended:

| Piece | What it does |
| --- | --- |
| **Unlock** | Val Protocol LK patch → `flashing_unlocked` (see [docs/UNLOCK-AND-ROOT.md](docs/UNLOCK-AND-ROOT.md)) |
| **Root** | Magisk 31.1 `init_boot` (dd from root; 786 KiB pad only for fastboot/`mot_sec`) |
| **Always-on wireless debugging** | Magisk `moto_bedroom_access` **v3**: boot restore **+ 30 s watchdog** re-asserting `adb_wifi_enabled=1` forever — Android keeps switching it off, this turns it back on in ≤30 s; TLS port rotates and mDNS finds it |
| **OTA on** | un-whiteout `ccc.ota` + `3c_devicemanagement`, `ota_disable_automatic_update=0` |
| **OTA root-keeper** | on-device `service.d` script: watches slot B (`init_boot_b` change **AND** `dtbo_b` ro), Magisk-patches `init_boot_b`, re-flashes your staged patched modem when baseband matches, receipt + evidence dumps, re-baselines after every slot flip |
| **Watcher** | host systemd timer: `build-change / staged-OTA / root-missing / offline` events via notify command + JSON state |
| **Drill** | the full verify→apply→keeper→reboot path, with real numbers: [docs/OTA-MECHANICS.md](docs/OTA-MECHANICS.md) |

> TL;DR of the hard part: `UpdateEngine.verifyPayloadMetadata` (what the Moto app calls
> before it will download) hashes the **live slot**: full-partition hashes for
> `boot_a dtbo_a init_boot_a vendor_boot_a` + per-op source hashes for `md1img_a` and
> `lk_a` — so you dd **stock copies of init_boot/md1img/lk** back for the ~10-minute
> window, let it verify/apply, let the keeper re-patch slot B, reboot. Details below.

---

## Supported device

| Property | Tested |
| --- | --- |
| Model / codename / SoC | moto g play - 2026 / `nevada` / MT6835 (arm64) |
| SKUs / builds | `XT2615V` Straight Talk: `W1WNS36.18-111-1` → `-3` → `-7` → `W1WN36.18-111-7-2`; gates also allow `W2VQS36.*`. `XT2615-3` attpre same arch |
| Android | 16 (SDK 36), Virtual A/B, GKI `init_boot` 8 MiB, dynamic partitions |
| Panda... er, panda N/A | — |

Always verify your own: `getprop ro.product.device ro.boot.hardware.sku ro.build.display.id ro.boot.slot_suffix`, `blockdev --getsize64 /dev/block/by-name/init_boot_a`, `PREINITDEVICE` (was `sdc18` here).

---

## Repo layout

```
scripts/
  access/      moto_bedroom_access v3 module (service.sh watchdog + module.prop + customize.sh)
  bloat/       optional reversible .replace whiteouts (3 dirs; NOT 3c_devicemanagement)
  keeper/      moto-ota-root-keeper.sh  + install-ota-keeper.sh + smoke test + README
  ota-do/      ota-do.py — the WHOLE drill in one command (see below) + tests + samples
  fire/        Node #2: fire_home_access v2 + fire_ota_block modules, fire-node-watch.py, probe/verify
  watch/       moto-update-watch.py + systemd units + config template + notify-bridge.sh + fleet-gen.py
  tools/       ota_ui.py (uiautomator "tap by text" driver for the Moto System-update UI)
docs/
  UNLOCK-AND-ROOT.md        unlock + Magisk dd route (preinit, boot_patch, seatbelt of gotchas)
  WIRELESS-DEBUG.md         why adb_wifi flips off + watchdog + mDNS/port rotation
  OTA-MECHANICS.md          verifyPayloadApplicable pins, app UI flow, keeper signals, REAL drill 111-1→111-3
  POST-OTA-CHECKLIST.md     exact-build guards to bump (charging/app), watcher events, app relaunch
  FIRE-NODE.md              Fire HD 10 as node #2 (watchdog module, OTA kill, fleet)
  TROUBLESHOOTING.md        flock EBADF, RO target slot, adb_wifi off, keeper quirks
```

---

## Quick start (order that works)

```bash
# 0. adb + root shell somewhere (USB first; wireless later)
adb shell 'su -c id'                       # uid=0 → ok
adb shell 'getprop ro.boot.slot_suffix ro.build.display.id'   # e.g. _a W1WNS36.18-111-1

# 1. unlock (Val Protocol) → you have flashing_unlocked + bootloader unlocked
#    docs/UNLOCK-AND-ROOT.md ; LK patch: flash patched lk to lk_a AND lk_b (dd copy)
#    also: dd the SAME full 16 MiB lk_b = lk_a  (parity; OTA's lk also boots unlocked, proven)

# 2. Magisk in init_boot (root dd route — bypasses mot_sec)
sh scripts/keeper/README-OTA-ROOT-KEEPER.md   # see docs/UNLOCK-AND-ROOT.md for boot_patch.sh
adb push magisk-patched-init_boot.img /data/local/tmp/ && adb shell 'su -c \
  "dd if=/data/local/tmp/magisk-patched-init_boot.img of=/dev/block/by-name/init_boot_a bs=1M"'

# 3. modules: access v3 (wireless watchdog) + optional bloat
adb shell 'su -c "mkdir -p /data/adb/modules/moto_bedroom_access"'
adb push scripts/access/{service.sh,module.prop,customize.sh} /data/local/tmp/moto_bedroom_access/

# 4. OTA ON: remove moto_wifi_ota_guard, narrow bloat (keep 3c_devicemanagement), flag 0
adb shell 'su -c "settings put global ota_disable_automatic_update 0"'

# 5. keeper (stages patched modem full-partition image; baselines; service.d boot loop)
bash scripts/keeper/install-ota-keeper.sh --modem-img md1img-nevada-patched.full.img -s <adb-serial>

# 6. host watcher (systemd user 15-min poll)
ssh host 'mkdir -p ~/.local/bin ~/.config/systemd/user'
scp scripts/watch/moto-update-watch.py host:~/.local/bin/moto-update-watch
scp scripts/watch/moto-update-watch.config.json host:~/.local/bin/moto-update-watch.config.json  # edit paths
scp scripts/watch/moto-update-watch.{service,timer} host:~/.config/systemd/user/
ssh host 'systemctl --user daemon-reload && systemctl --user enable --now moto-update-watch.timer'
```

### One command: `ota-do run`

`scripts/ota-do/ota-do.py` runs the whole dance: check → per-pin stock restores (from keeper evidence) → Update now →
streaming watch → keeper wait (+`setrw` retry) → receipt verify → reboot → flip verify → allowlists/charging/kiosk/watch.
17 offline tests + mocked flows; live runs: 111-3→111-7 on 2026-12-20 (7040 ops, 2 auto-restores, flip `_b→_a`, root survived).
`--reuse-old-modem` when the new build ships a newer baseband than your staged patch (keeps old patched modem, keeps flag).

### Doing the actual OTA (the dance that passed on 2026-12-19)

1. Tap **Settings → System update → Check for updates** (`scripts/tools/ota_ui.py` does dump/tap by text over adb).
2. If verify says *"Package verification failed — not compatible"*: look in `logcat | grep update_engine` for
   `The hash of the source data on disk for this operation doesn't match` → it names the partition + blocks.
   dd the stock copy back (`init_boot_a`, then `md1img_a`, then `lk_a` in that order for 111-1→111-3), re-check.
3. `Update now` — verify runs, then streaming apply (~7135 ops/104 MB ≈ 7.5 min), `sessionAttemptResult 0`,
   update_engine sets boot slot `_b` and **marks target partitions RO** (`blockdev --setrw init_boot_b md1img_b`;
   leave `dtbo_b` `ro=1` → s2 signal).
4. Keeper triggers (2×60 s poll): `boot_patch.sh` on the new stock `init_boot_b` → dd + sha-verify →
   modem baseband rule → receipt in `/data/local/tmp/ota-evidence/<ts>_b/`.
5. `svc power reboot` → boots `_b`, keeper prints `ACTIVE SLOT FLIP … root SURVIVED`, re-baselines the now-inactive `_a`.
6. Run [docs/POST-OTA-CHECKLIST.md](docs/POST-OTA-CHECKLIST.md) (bump exact-build guards, re-deploy charging, relaunch app).

---

## Credits & License

MIT (see `LICENSE`). Root: [Magisk](https://github.com/topjohnwu/Magisk). Unlock research:
[Val Protocol](https://github.com/Maikyxd/val-protocol) / [Valhalla](https://github.com/crabcakes97/Valhalla) /
[DFRoot](https://github.com/diabl0w/DFRoot). Sibling repo for the AT&T `XT2615-3` walkthrough:
[`motorola-att-prepaid-unlock-root`](https://github.com/bderkhan/motorola-att-prepaid-unlock-root).
