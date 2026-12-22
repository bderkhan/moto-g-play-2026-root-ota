#!/usr/bin/env python3
"""One read-only, identity-checked Fire HD 10 poll on mower-host."""
import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time

ENDPOINT = '192.168.1.50:5555'  # EDIT: your tablet's adb tcp endpoint
BRIDGE = str(Path.home() / 'bedroom-phone/tools/ota-keeper/notify-bridge.sh')
OFFLINE_THRESHOLD = 4
# Repeat before every command, including after a transport reconnect.
GUARD = ('[ "$(getprop ro.product.device)" = trona ] && '
         '[ "$(getprop ro.product.model)" = KFTRWI ] && '
         '[ "$(getprop ro.serialno)" = G8S1LV06239700WT ] || exit 94; ')
CHARGE_KEYS = 'battery_percent state pause_reason pause_at resume_at temperature_deci_c monthly_enabled'.split()
MODULES = '''
cd /data/adb || exit 1
if [ -d modules/fire_home_access ]; then
  if [ -f modules/fire_home_access/module.prop ]; then echo installed; else echo incomplete; fi
else echo absent; fi
if [ -d modules/fire_ota_block ]; then echo yes; else echo no; fi
p=$(cat /data/local/tmp/fire_access/watchdog.pid 2>/dev/null)
case "$p" in ''|*[!0-9]*|0) echo no;; *) if [ -d "/proc/$p" ]; then echo yes; else echo no; fi;; esac
log=/data/local/tmp/fire_access/re-enable.log
if [ -f "$log" ]; then wc -l < "$log"; else echo 0; fi
'''


class WrongDevice(Exception):
    pass


def run(args, deadline, limit=5):
    timeout = min(limit, deadline - time.monotonic())
    if timeout <= 0:
        return None
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, errors='replace', timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f'{args[0]}: {type(exc).__name__}', file=sys.stderr)
        return None


def observe(deadline):
    def shell(cmd):
        proc = run(['adb', '-s', ENDPOINT, 'shell', GUARD + cmd], deadline)
        if proc is not None and proc.returncode == 94:
            raise WrongDevice
        if proc is not None and proc.returncode == 0:
            return proc.stdout.rstrip('\r\n')
        return None

    props = ('getprop ro.build.display.id; getprop ro.build.version.incremental; '
             'getprop sys.boot_completed; getprop service.adb.tcp.port; cat /proc/uptime')
    data = shell(props)
    if data is None:
        run(['adb', 'connect', ENDPOINT], deadline)
        data = shell(props)
    if data is None:
        return {'outcome': 'offline'}
    lines = data.splitlines()
    if len(lines) != 5 or not all(re.fullmatch(r'[A-Za-z0-9_.:/+ -]{1,128}', x) for x in lines[:2]):
        return {'outcome': 'unreadable'}
    if lines[2] != '1':
        return {'outcome': 'booting'}
    up = re.match(r'\d+', lines[4])
    root_id = shell('su -c id 2>&1; echo')  # missing su is a result, unlike transport loss
    root = None if root_id is None else 'uid=0(root)' in root_id
    def privileged(cmd):
        return 'su -c ' + shlex.quote(cmd) if root else cmd

    tcp = shell(privileged('cat /proc/net/tcp /proc/net/tcp6'))
    tcp_ok = True if lines[3] == '5555' else (None if tcp is None else ':15B3' in tcp.upper())
    # Keep ps separate from the probes mentioning the process names.
    ps = shell(privileged('ps -A -o PID,ARGS'))
    if not ps or not re.search(r'(?m)^\s*\d+\s+\S', ps):
        ps = None
    daemon = None if ps is None else bool(re.search(r'(?:80-home-panel-charge\.sh|home-panel-charge/control\.sh)\s+--daemon(?:\s|$)', ps))
    mods = (shell(privileged(MODULES)) or '').splitlines() if root else []
    access = ota_module = count = None
    note = 'unknown'
    if len(mods) == 4:
        marker, ota, pid, n = mods
        ota_module = ota == 'yes'
        count = int(n) if n.strip().isdigit() else None
        note = {'absent': 'not_installed', 'installed': 'installed'}.get(marker, 'incomplete')
        if note == 'installed':
            if pid == 'yes':
                access = True
            elif ps is not None:
                access = 'fire_home_access' in ps
    apk = shell('if [ -f /system/priv-app/DeviceSoftwareOTA/DeviceSoftwareOTA.apk ]; '
                'then echo visible; else echo hidden; fi')
    blocked = False if apk == 'visible' or ota_module is False else (ota_module if apk == 'hidden' else None)
    raw = shell(privileged('cat /data/local/tmp/home-app-charge/status.json'))
    try:
        obj = json.loads(raw or 'null')
    except ValueError:
        obj = None
    charge = {k: obj.get(k) for k in CHARGE_KEYS} if isinstance(obj, dict) else None
    resumed = shell('dumpsys activity activities | grep -m1 ResumedActivity')
    kiosk = None if not resumed else 'com.bder.homepanel/' in resumed
    complete = None not in (root, tcp_ok, daemon, blocked, charge, kiosk, up) and (
        access is not None or note == 'not_installed')
    return dict(outcome='ok' if complete else 'partial', build_id=lines[0], incremental=lines[1],
                uptime_seconds=int(up[0]) if up else None, root_ok=root, adb_tcp_ok=tcp_ok,
                access_watchdog_ok=access, access_note=note, reassert_count=count,
                ota_module_installed=ota_module, ota_apk_visible=None if not apk else apk == 'visible',
                ota_blocked=blocked, charge=charge, charge_daemon_ok=daemon, kiosk_foreground=kiosk)


def update(state, sample, at, notify):
    streaks = state.setdefault('streaks', {})
    history = state.setdefault('history', [])
    pending = state.setdefault('pending_events', [])
    prev = state.setdefault('last_good_build', None)
    state['last_poll'] = {'at': at, **sample}

    def event(kind, message):
        entry = dict(at=at, kind=kind, message='Fire HD 10: ' + message)
        history.append(entry)
        if notify:
            pending.append(dict(entry, attempts=0))
        del history[:-25]

    outcome = sample['outcome']
    if outcome in ('offline', 'identity_mismatch'):
        streaks['offline'] = streaks.get('offline', 0) + 1
        if streaks['offline'] == OFFLINE_THRESHOLD:
            event('offline', f'No verified ADB connection for {OFFLINE_THRESHOLD} polls ({outcome}).')
        return
    if streaks.get('offline', 0) >= OFFLINE_THRESHOLD:
        event('recovery', 'Verified ADB connection restored.')
    streaks['offline'] = 0
    if 'build_id' not in sample:
        return
    build = dict(id=sample['build_id'], incremental=sample['incremental'], at=at)
    if prev and (prev['id'], prev['incremental']) != (build['id'], build['incremental']):
        event('build_change', f"Build {prev['id']} / {prev['incremental']} → {build['id']} / {build['incremental']}.")
    state['last_good_build'] = build
    # A failed read neither clears an incident nor starts one.
    for key, down, lost, restored, back in (
        ('root_ok', 'root_lost', 'Root unavailable.', 'root_restored', 'Root restored.'),
        ('charge_daemon_ok', 'charge_daemon_down', 'Charge daemon missing.', 'charge_recovered', 'Charge daemon restored.'),
        ('access_watchdog_ok', 'access_down', 'Access watchdog missing.', None, None),
    ):
        value = sample.get(key)
        old = streaks.get(down, 0)
        if value is False:
            streaks[down] = old + 1
            if not old:
                event(down, lost)
        elif value is True or (key == 'access_watchdog_ok' and sample.get('access_note') == 'not_installed'):
            streaks[down] = 0
            if old and restored:
                event(restored, back)
    if sample.get('ota_blocked') is not None:
        if state.get('last_ota_blocked') and not sample['ota_blocked']:
            event('ota_block_lost', 'OTA block no longer active.')
        state['last_ota_blocked'] = sample['ota_blocked']


def save(path, state):
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', required=True, action='store_true')
    parser.add_argument('--state-dir', type=Path, default=os.getenv('FIRE_NODE_STATE_DIR', '~/.local/state/fire-node'))
    parser.add_argument('--no-notify', action='store_true', help='record test events without queueing or relaying')
    args = parser.parse_args()
    deadline = time.monotonic() + 45
    path = args.state_dir.expanduser() / 'state.json'
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(path.read_text()) if path.exists() else {}
        try:
            sample = observe(deadline - 3)
        except WrongDevice:
            sample = {'outcome': 'identity_mismatch'}
        update(state, sample, dt.datetime.now(dt.timezone.utc).isoformat(), not args.no_notify)
        save(path, state)
        for entry in list(state['pending_events']):
            if args.no_notify or deadline - time.monotonic() < 1:
                break
            proc = run([BRIDGE, '--message', entry['message']], deadline, 8)
            entry['attempts'] += 1
            if proc is not None and proc.returncode == 0:
                state['pending_events'].remove(entry)
            else:
                print(f"Notify failed: {entry['kind']} attempt {entry['attempts']}", file=sys.stderr)
                if entry['attempts'] >= 3:
                    state['pending_events'].remove(entry)
            save(path, state)
        print(json.dumps(state, indent=2, ensure_ascii=False))
        return 2 if sample['outcome'] == 'identity_mismatch' else 0


if __name__ == '__main__':
    sys.exit(main())
