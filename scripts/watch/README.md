# moto-update-watch — host-side OTA/build watcher for the bedroom Moto G Play

Read-only host watcher (JSON state + events in `~/.local/state/moto-update-watch/`).
Target device: Moto G Play 2026 (XT2615V / nevada). It never
mutates the phone: every probe is a read, every adb call has a timeout, and
the whole run is bounded by a 45-second ceiling.

The on-device **Path A** counterpart (pre-reboot re-root during an OTA
window) is in [../keeper/README-OTA-ROOT-KEEPER.md](../keeper/README-OTA-ROOT-KEEPER.md).

## Files

| File | Purpose |
|---|---|
| `moto-update-watch.py` | The watcher. One bounded poll per invocation (`--once`). |
| `notify-bridge.sh` | notify-command adapter: local log + optional ssh relay (`MOTW_RELAY_SSH`/`MOTW_RELAY_KEY`) → `bot-notify`. |
| `moto-update-watch.config.json` | Config template (identity fields, paths, thresholds). Copy next to the deployed script. |
| `moto-update-watch.service` / `moto-update-watch.timer` | systemd user unit + quarter-hour timer pair. |
| `mocks/mock-adb.py` | Mock `adb` driven by a JSON scenario file (`$MOCK_ADB_SCENARIO`). |
| `mocks/mock-bot-notify.py` | Mock `bot-notify` (logs to `$MOCK_NOTIFY_LOG`, rc via `$MOCK_NOTIFY_RC`). |
| `run-mock-tests.py` | Test driver: runs all mock scenarios, asserts on state + notify log. |

## Design notes

### Transport resolution (fail closed)

1. Read `wireless-status.json` (maintained by the running
   `bedroom-phone-recovery.py` machinery). If it advertises
   `status: wireless_control_connected` with an `endpoint`, and that endpoint
   is inside `allowed_subnet` with a valid port, run `adb connect` on it
   (bounded, result ignored — the identity check below is what decides).
2. Scan `adb devices` for any transport in state `device`. Wireless
   (`host:port`) candidates must be inside `allowed_subnet`; USB serials are
   allowed through to the identity check.
3. Every candidate must prove identity via
   `getprop ro.serialno; ro.product.device; ro.boot.hardware.sku` matching the
   enrolled triple. The enrolled serial comes from the config
   (`identity.serial`) or, when null there, from `device.json`'s `adb_serial`
   at runtime — no private value is hardcoded in the script. Any mismatch or
   unreadable identity ⇒ the candidate is skipped. If no candidate passes, the
   poll counts as unreachable (offline streak).

This mirrors `bedroom-phone-recovery.py`'s approach (same status file, same
identity triple, same subnet gate) without duplicating its mDNS browse — the
persistent recovery loop keeps `wireless-status.json` fresh, and the watcher
adds the USB fallback for when the phone is plugged in.

### Per-poll probes (all read-only, each timeout-bounded)

- One labeled property batch: serial/device/sku (identity), build fingerprint,
  incremental, build id, security patch, slot suffix, `sys.boot_completed`,
  and `/proc/sys/kernel/random/boot_id`. The sample is only promoted when the
  identity matches, `sys.boot_completed=1`, the fingerprint is nonempty and
  plausibly formatted, and the boot id is a valid UUID — missing values never
  overwrite `last_good_build`.
- Root health: `su -c id` → root present iff output contains `uid=0`. A
  timeout or denial counts as root missing (logged with the raw result).
- Staged-OTA marker (only when root is present):
  `su -c 'cat /data/misc/update_engine/prefs/update-completed-on-boot-id'`.
  STAGED iff the marker is a valid UUID equal to the *current* boot id
  (AOSP's `UPDATED_NEED_REBOOT` restoration semantics). Missing, stale or
  malformed marker ⇒ unknown, never "not staged" by assertion — it simply
  produces no staged event.

### Events (all via `bot-notify hacker --from moto-update-watch`)

| Event | Trigger | Dedupe key |
|---|---|---|
| `new_build` | fingerprint differs from `last_good_build` (with or without root) | fingerprint (each change fires once) |
| `root_missing_after_build` | build change observed while root unavailable → "Path A missed the window, run Path B recovery" | fingerprint; cleared when root is seen again on that build |
| `staged_ota` | marker == current boot id → "OTA staged, reboot pending, Path A should catch it" | (boot_id, fingerprint); fires even on the first poll |
| `offline` | N consecutive unreachable polls (default 4 ≈ 1 h) → single health notice, then quiet | streak; rearmed only after a reachable poll (which sends one recovery notice) |

The first successful build sample is a quiet baseline (no notify), but a
staged marker on that first poll still alerts.

### State, safety, timing

- State file (default `%S/moto-update-watch/state.json` under the systemd user
  state dir, or `~/.local/state/moto-update-watch/state.json` for manual
  runs) holds `last_good_build`, `last_poll`, offline/staged/root-missing
  dedupe keys, a bounded event outbox (`pending_events`) and capped `history`.
- Atomic persistence: tempfile in the same directory, `fsync`, `os.replace`,
  mode 0600 (UMask 0077). A nonblocking `flock` on `<state>.lock` prevents
  overlapping polls (timer catch-up vs. manual run). Corrupt state is
  archived as `.corrupt-<ts>` and rebuilt.
- Events are persisted before dispatch; notify is fire-and-forget
  (`subprocess.run`, `start_new_session=True` so a poller kill cannot take the
  notifier down mid-dispatch), with the return code/receipt logged. Failed
  deliveries retry on later polls, bounded at `event_max_attempts` (3), then
  drop with a log line. `bot-notify` prints `dispatched` + a delivery id, not
  delivery success — the journal and outbox are the audit trail.
- Run ceiling: `Deadline` clamps every adb timeout to the remaining budget
  (default ceiling 45 s, matching `TimeoutStartSec=45s`); adb calls are
  skipped when the budget is exhausted. Notifications are still attempted
  (dispatch is fast; worst case systemd reaps at 45 s).
- Log lines are compact UTC journal lines with device alias and transitions; no
  raw serial, addresses or endpoints are logged (transport kind only).

## Deployment on the host

```sh
# from this directory (on a machine with access to the host)
ssh the host 'mkdir -p ~/.local/bin'
scp moto-update-watch.py the host:~/.local/bin/moto-update-watch   # or: ssh the host 'cat > ~/.local/bin/moto-update-watch' < moto-update-watch.py
ssh the host 'chmod 700 ~/.local/bin/moto-update-watch'
ssh the host 'cp <config template path> ~/.local/bin/moto-update-watch.config.json'  # then edit: serial stays null (device.json is read at runtime)
ssh the host 'mkdir -p ~/.config/systemd/user' ' # place both unit files there
ssh the host 'systemctl --user daemon-reload && systemctl --user enable --now moto-update-watch.timer'
# first run: expect a quiet baseline in the journal
ssh the host 'systemctl --user start moto-update-watch.service; journalctl --user -u moto-update-watch.service -n 20'
```

The timer fires `*:00/15` with `AccuracySec=30s` and `Persistent=true` (one
catch-up after downtime; the state lock makes an overlap harmless). Manual
one-shot: `~/.local/bin/moto-update-watch --once` (uses the default state
path; pass `--state` to target the systemd one).

## Test plan

### A. Mocked adb (executed locally — run with `python3 run-mock-tests.py`)

`mocks/mock-adb.py` emulates `connect`/`devices`/shell-probes from a JSON
scenario; `mocks/mock-bot-notify.py` records messages and can fail on demand.
The driver covers, with assertions on the state file and notify log:

1. **Baseline quiet**: fresh state → `last_good_build` recorded, zero notifies.
2. **New build, root present**: exactly one `new_build` notify (old → new
   build id/incremental/slot/patch), no Path B, `last_good_build` updated.
3. **New build, root missing**: `new_build` + "Path A missed the window, run
   Path B recovery" (two notifies), no repeat on the next poll, dedupe key
   pinned to the new fingerprint.
4. **Staged OTA**: marker == current boot id → "OTA staged, reboot pending,
   Path A should catch it" once, no duplicate while it stays staged; after a
   simulated reboot (new boot id + new build) the stale marker produces no
   staged event.
5. **Offline streak**: 4 unreachable polls → exactly one health notice, quiet
   on the 5th, streak keeps counting; reachable poll → recovery notice +
   streak reset, then quiet.
6. **Wrong device**: serial mismatch → no baseline, counted unreachable, no
   notify (fail closed).
7. **Notifier failure**: rc=1 delivery → event stays in `pending_events`,
   retried next poll, dropped after 3 attempts, no phantom notify after.
8. **Boot in progress**: `sys.boot_completed=0` → reachable but not promoted,
   not counted offline, `last_poll.outcome=booting`.
9. **Advertised endpoint**: `wireless-status.json` with a connected endpoint →
   `adb connect` route resolves, `transport resolved: wireless` logged.

Result on 2026-12-07: **all 34 checks PASS** (see session output). Also
verified directly: state file mode `600`, no raw serial persisted in state,
`systemd-analyze --user verify --man=no` clean on the unit, and
`systemd-analyze calendar '*-*-* *:00/15:00'` resolves quarter-hourly.

### B. Real-device acceptance (later, under Hacker's supervision, phone online)

1. With the phone connected via the bedroom machinery: run `--once` manually;
   confirm identity match, baseline read, and root health in the journal.
2. Confirm the marker read works under `su` on this build (if not, staged
   detection degrades gracefully — build-change events still fire).
3. Correlate one real Motorola OTA: staged marker / reboot / new fingerprint
   sequence vs. the phone's Settings → System updates UI.
4. Confirm `bot-notify` receipt reaches Hacker and the journal/outbox agree.
