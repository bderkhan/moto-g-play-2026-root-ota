#!/usr/bin/env python3
"""Supervise the bedroom XT2615V's stock Motorola updater on mower-host."""
import argparse
import ast
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import subprocess
import sys
import tempfile
import time

BASE = Path('/home/bder/bedroom-phone')
LOCAL = BASE / '.local/moto-g-play'
CONTROL = LOCAL / 'phone-control.py'
CHARGE = BASE / 'app/charge-control.sh'
UI = BASE / 'tools/ota-keeper/ota_ui.py'
OTA = 'com.motorola.ccc.ota/.ui.SettingsActivity'
KIOSK = 'com.bder.bedroom/.BedroomActivity'
TMP = '/data/local/tmp'
KEEP = TMP + '/moto-ota-keeper'
EVID = TMP + '/ota-evidence'
CACHE = TMP + '/ota-do'
STAGED = TMP + '/md1img-patched.signed.img'
ENGINE = '/data/misc/update_engine_log/update_engine.log'
KLOG = KEEP + '/keeper.log'
BOOTCTL = '/data/adb/magisk/bootctl get-active-boot-slot'
BOOT = '/proc/sys/kernel/random/boot_id'
PARTS = {'init_boot': 'init_boot_stock_sha256', 'md1img': 'md1img_sha256', 'lk': 'lk_sha256'}
STAMP = r'\d{8}-\d{6}_[ab]'
BUILD = r'[A-Z0-9][A-Z0-9._-]{1,90}'
HEX = r'[a-f0-9]{64}'


class Stop(Exception):
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


def need(ok, message):
    if not ok:
        raise Stop(message)


def log(*args):
    print(time.strftime('%H:%M:%S'), *args, file=sys.stderr, flush=True)


def host(*args, timeout=60, optional=False):
    try:
        p = subprocess.run(args, cwd=BASE, capture_output=True, text=True,
                           errors='replace', timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Stop(f'{Path(args[0]).name} timeout', 3) from None
    if not optional:
        need(not p.returncode, f'{Path(args[0]).name} exited {p.returncode}')
    return p


def wireless():
    return json.loads((LOCAL / 'wireless-status.json').read_text())


def block(part, slot):
    need(part in PARTS and slot in ('_a', '_b'), 'unsafe partition or slot')
    return '/dev/block/by-name/' + part + slot


def checked_hash(value):
    need(re.fullmatch(HEX, value or ''), 'missing or malformed SHA-256')
    return value


def summary(r):
    a = r['actions']
    return dict(path=r['evidence']['dir'] + '/receipt.json', generated=r['generated'],
                target=r['device']['target_slot'], dry_run=r['dry_run'],
                actions={k: a[k]['status'] for k in PARTS},
                init_verified=a['init_boot']['write_verified'],
                modem_rebuild_needed=r['flags']['modem_rebuild_needed'])


class Tail:
    """Device-side byte cursor: no log clearing, no replay from a prior attempt."""
    def __init__(self, phone, path):
        self.phone, self.path = phone, path
        self.inode, self.pos = self.stat()
        self.partial = b''

    def stat(self):
        return tuple(map(int, self.phone.root(f'stat -Lc "%i %s" {self.path}').split()))

    def read(self):
        inode, end = self.stat()
        need(inode == self.inode and end >= self.pos, f'{self.path} rotated/truncated; inspect manually')
        if end == self.pos:
            return ''
        size = end - self.pos
        data = self.phone.raw(f'tail -c +{self.pos+1} {self.path} | head -c {size}')
        need(len(data) == size and self.stat()[0] == inode, 'inconsistent log read')
        self.pos = end
        full, _, self.partial = (self.partial + data).rpartition(b'\n')
        return full.decode(errors='replace') + ('\n' if full else '')


class Engine:
    """Parse both Android logcat messages and their untruncated on-device originals."""
    def __init__(self, slot):
        self.slot = slot
        self.verifying = self.verified = self.streaming = self.download = self.applied = False
        self.pending = self.fault = None

    def feed(self, chunk):
        for line in chunk.splitlines():
            if 'Starting VerifyPayloadApplicable' in line:
                need(not (self.pending or self.fault or self.streaming), 'overlapping verifies')
                self.verifying = True
            if 'End of VerifyPayloadApplicable' in line:
                self.verified = True
            if 'hash of the source data on disk' in line and "doesn't match" in line:
                need(not (self.pending or self.fault or self.streaming), 'ambiguous/late source mismatch')
                self.pending = {'started': self.verifying}
            if self.pending is not None:
                m = re.search(r'(Expected|Calculated):\s*sha256\|hex\s*=\s*([0-9A-Fa-f]{64})\b', line)
                if m:
                    self.pending[m[1]] = m[2].lower()
                if 'Operation source (offset:size) in blocks:' in line:
                    self.pending['blocks'] = line.split('in blocks:', 1)[1].strip()
                m = re.search(r'Trying to open ECC source partition for (\w+)\s*\(([^)]+)\)', line)
                if m:
                    need(m[2] == block(m[1], self.slot), 'ECC device is not the running source')
                    self.fault = dict(self.pending, part=m[1])
                    self.pending = None
            m = re.search(r'Completed (\d+)/(\d+|\?) operations', line)
            if m:
                log('apply:', m[1] + '/' + m[2], 'operations')
                self.streaming = True
            if 'Completed DownloadAction' in line:
                self.download = self.streaming = True
            m = re.search(r'sessionAttemptResult["\s:=]+(-?\d+)\b', line)
            if m:
                need(int(m[1]) == 0, 'update_engine result ' + m[1])
            if m or 'Update successfully applied, waiting to reboot' in line:
                need(self.download, 'unpaired update completion')
                self.applied = True
            need(not re.search(r'finished .* with code ErrorCode::(?!kSuccess)|Update failed|Processing Failed', line, re.I),
                 'update_engine failed')
        need(not ((self.fault or self.pending) and (self.streaming or self.verified)),
             'verification no longer in failed state')


def region_cmd(path, ranges, size):
    need(re.fullmatch(r'\d+:\d+(?:[, ]+\d+:\d+)*', ranges), 'missing/unknown source extents')
    cmds = []
    for start, length in re.findall(r'(\d+):(\d+)', ranges):
        off, n = int(start), int(length)
        need(0 < n and (off+n)*4096 <= size, 'source extent outside partition')
        cmds.append(f'dd if={path} bs=4096 skip={off} count={n} 2>/dev/null')
    return '( ' + ' && '.join(cmds) + ' ) | sha256sum'


def image_name(part, slot, names):
    block(part, slot)
    matches = [n for n in names if re.fullmatch(part + r'(?:_stock)?(?:' + slot + r')?\.img', n)]
    need(len(matches) == 1, f'missing or ambiguous {part} stock evidence')
    return matches[0]


class Phone:
    def __init__(self):
        self.helper = runpy.run_path(str(CONTROL))
        self.endpoint = self.helper['transport'](wireless=True)

    def call(self, cmd, binary=False, timeout=45):
        need(self.helper['transport'](wireless=True) == self.endpoint, 'paired endpoint changed')
        try:
            return self.helper['adb']('shell', cmd, timeout=timeout, binary=binary, wireless=True)
        except RuntimeError as e:
            raise Stop('guarded ADB command failed', 3 if 'timed out' in str(e) else 2) from None

    def raw(self, cmd):
        return self.call('su -c ' + shlex.quote(cmd), binary=True)

    def root(self, cmd, timeout=45):
        return self.call('su -c ' + shlex.quote(cmd), timeout=timeout)

    def identity(self):
        lines = self.call(f'getprop ro.build.display.id; getprop ro.boot.slot_suffix; '
                          f'cat {BOOT}; getprop ro.build.fingerprint; getprop ro.boot.flash.locked').splitlines()
        build, slot, boot, fp, locked = lines
        need(re.fullmatch(BUILD, build) and slot in ('_a','_b') and re.fullmatch(r'[a-f0-9-]{36}', boot),
             'unexpected phone identity')
        return dict(build=build, slot=slot, boot_id=boot, fingerprint=fp, unlocked=locked == '0')

    def keeper(self):
        text = self.root(f'cd {KEEP} || exit 1; p=$(cat keeper.pid); echo "$p"; '
                         'case "$p" in ""|*[!0-9]*) echo missing;; *) cat /proc/$p/comm || echo missing;; esac; '
                         'grep -E "^(ACTIVE_SLOT_SUFFIX|BUILD_FP)=" baseline.env || true')
        pid, name, *lines = text.splitlines()
        env = dict(x.split('=', 1) for x in lines)
        return dict(pid=pid, running=name.startswith('moto-ota-root-k'),
                    baseline=env.get('ACTIVE_SLOT_SUFFIX'), fingerprint=env.get('BUILD_FP','').strip('"'))

    def receipts(self):
        files = self.root(f'for f in {EVID}/*/receipt.json; do if [ -f "$f" ]; then echo "$f"; fi; done')
        return sorted(x for x in files.splitlines() if re.fullmatch(EVID+'/'+STAMP+'/receipt.json', x))

    def receipt(self, path):
        need(re.fullmatch(EVID+'/'+STAMP+'/receipt.json', path), 'unexpected receipt path')
        r = json.loads(self.root('cat '+path))
        need(r['schema'] == 'moto-ota-keeper-receipt/1' and r['evidence']['dir'] + '/receipt.json' == path,
             'unbound receipt')
        return r

    def status(self):
        info = dict(self.identity(), endpoint=self.endpoint)
        info['root'] = 'uid=0(' in self.root('id')
        info['keeper'] = self.keeper()
        paths = self.receipts()
        info['last_receipt'] = summary(self.receipt(paths[-1])) if paths else None
        info['adb_wifi_enabled'] = self.call('settings get global adb_wifi_enabled')
        return info

    def ready(self, old, next_slot):
        current = self.identity()
        need(all(current[k] == old[k] for k in current), 'running phone changed')
        need(self.root(BOOTCTL) == ('0' if next_slot == '_a' else '1'), 'unexpected next boot slot')
        k = self.keeper()
        need(k['running'] and k['baseline'] == old['slot'] and k['fingerprint'] == old['fingerprint'],
             'keeper missing or wrong baseline')

    def ui(self, *args):
        # The existing helper ignores adb errors. Remove its stale dump before each call.
        focus = self.call('dumpsys window | grep mCurrentFocus')
        need('com.motorola.ccc.ota/' in focus, 'updater not in foreground; refusing UI action')
        self.call('rm -f /data/local/tmp/ui.xml')
        p = host(sys.executable, str(UI), *args, timeout=75, optional=True)
        need(not p.returncode and p.stdout.strip(), 'OTA UI unavailable or button disappeared')
        return p.stdout

    def texts(self):
        return [ast.literal_eval(x) for x in self.ui('texts').splitlines()]

    def tap(self, label):
        log('tap:', label)
        need('tapped' in self.ui('tap', label), 'tap failed')

    def start(self, activity):
        result = self.call('am start -W -n '+activity)
        need('Error' not in result and 'Status: ok' in result, 'failed to start '+activity)

    def wake(self):
        self.call('input keyevent KEYCODE_WAKEUP')
        time.sleep(1.2)
        # The bedroom screen is 720x1604. Starting the swipe at y=1800 can leave it locked.
        self.call('input swipe 360 1430 360 350 180')
        time.sleep(0.7)
        self.start(OTA)
        time.sleep(0.7)

    def digest(self, cmd):
        return checked_hash(self.root(cmd, timeout=120).split()[0])

    def image(self, r, part, slot):
        directory = r['evidence']['dir']
        need(re.fullmatch(EVID+'/'+STAMP, directory) and directory.endswith(slot), 'wrong evidence directory')
        name = image_name(part, slot, self.root('ls -1 '+directory).splitlines())
        path = directory+'/'+name
        sha = checked_hash(r['evidence'][PARTS[part]])
        need(self.digest(f'test -f {path} && test ! -L {path} && sha256sum {path}') == sha,
             'stock evidence SHA-256 mismatch')
        return path, sha

    def baseband(self, path):
        result = self.root(f"grep -aoE 'MT6835N_[A-Za-z0-9.]+[0-9]R' {path} | sort -u", timeout=120)
        need(re.fullmatch(r'MT6835N_[A-Za-z0-9.]+[0-9]R', result), 'missing/ambiguous modem baseband')
        return result

    def compatible(self, r):
        md, _ = self.image(r, 'md1img', r['device']['target_slot'])
        stock, staged = self.baseband(md), self.baseband(STAGED)
        log('modem baseband: evidence', stock, 'staged', staged)
        if stock == staged:
            return
        if getattr(self, 'reuse_old_modem', False) is True:
            self.modem_kept_staged_for = stock
            log('modem baseband differs — reuse-old-modem: keeping staged patched modem; rebuild flag stays for', stock)
            return
        need(False, 'modem baseband differs; do not reboot')

    def restore(self, old, fault):
        part, slot = fault['part'], old['slot']
        dev = block(part, slot)
        need(fault['started'] and old['unlocked'], 'no fresh verify or device locked')
        self.ready(old, slot)
        paths = [p for p in self.receipts() if p.endswith(slot+'/receipt.json')]
        need(paths, 'no stock evidence for source slot')
        r = self.receipt(paths[-1])
        ib = r['actions']['init_boot']
        need(r['dry_run'] is False and r['device']['target_slot'] == slot and
             ib['status'] == 'patched-verified' and ib['write_verified'] is True,
             'source receipt did not verify the running slot')
        patched = checked_hash(ib['patched_sha256'])
        original = checked_hash(r['evidence']['init_boot_stock_sha256'])
        need(self.digest('sha256sum '+block('init_boot', slot)) in (patched, original),
             'running init_boot not tied to source receipt')
        image, sha = self.image(r, part, slot)
        size = int(self.root(f'test -b {dev} && blockdev --getsize64 {dev}'))
        need(0 < size == int(self.root('stat -c %s '+image)), 'stock size mismatch')
        expected = checked_hash(fault.get('Expected'))
        calculated = checked_hash(fault.get('Calculated'))
        ranges = fault.get('blocks', '')
        need(expected != calculated and self.digest(region_cmd(image, ranges, size)) == expected and
             self.digest(region_cmd(dev, ranges, size)) == calculated, 'source extents do not match OTA evidence')
        current = self.digest('sha256sum '+dev)
        need(current != sha, 'source already stock')
        if part == 'init_boot':
            need(current == patched, 'unexpected source boot image')
        if part == 'md1img':
            need(current == checked_hash(r['actions']['md1img']['staged_sha256']), 'unexpected source modem')
        if part == 'lk':
            need(self.root('getprop ro.boot.vbmeta.device_state') == 'unlocked', 'LK recovery guard failed')
        folder = CACHE+'/pre-'+old['build']
        backup, cache = folder+'/'+part+'.img', CACHE+'/stock/'+part+'.img'
        log('backup', dev, 'to', backup, 'and stage verified stock from', image)
        # Reject symlinked/shared workdirs and never replace a previous rollback image.
        self.root(f"""set -e; umask 077
for d in {CACHE} {CACHE}/stock {folder}; do
    if [ ! -e "$d" ]; then mkdir "$d"; fi
    test -d "$d" && test ! -L "$d" && test "$(stat -c %u:%a "$d")" = 0:700 || exit 11
done
test ! -L {backup}; test ! -L {cache}
if [ ! -e {backup} ]; then
    tmp=$(mktemp {folder}/save.XXXXXX)
    dd if={dev} of="$tmp" bs=1048576 conv=fsync
    test "$(sha256sum "$tmp" | cut -d' ' -f1)" = {current}
    ln "$tmp" {backup}; rm "$tmp"
fi
test -f {backup}; test "$(sha256sum {backup} | cut -d' ' -f1)" = {current}
tmp=$(mktemp {CACHE}/stock/copy.XXXXXX)
dd if={image} of="$tmp" bs=1048576 conv=fsync
test "$(sha256sum "$tmp" | cut -d' ' -f1)" = {sha}
mv -f "$tmp" {cache}""", timeout=180)
        self.ready(old, slot)
        log('restore SOURCE only:', dev, 'backup sha256', current)
        self.root(f"""set -e
test "$(cat {BOOT})" = {old['boot_id']}
test "$(getprop ro.boot.slot_suffix)" = {slot}
test "$(getprop ro.build.display.id)" = {old['build']}
test "$(blockdev --getro {dev})" = 0
test "$(sha256sum {backup} | cut -d' ' -f1)" = {current}
test "$(sha256sum {cache} | cut -d' ' -f1)" = {sha}
test "$(sha256sum {dev} | cut -d' ' -f1)" = {current}
test "$({BOOTCTL})" = {'0' if slot == '_a' else '1'}
dd if={cache} of={dev} bs=4096 conv=fsync
test "$(sha256sum {dev} | cut -d' ' -f1)" = {sha}""", timeout=180)
        log('source readback verified:', part)
        return backup

    def allow_retry(self, slot):
        # Only change block flags for keeper's two devices. No target image writes here.
        paths = ' '.join(block(p, slot) for p in ('init_boot','md1img'))
        source = '_a' if slot == '_b' else '_b'
        self.root(f'set -e; test "$(getprop ro.boot.slot_suffix)" = {source}; '
                  f'for d in {paths}; do blockdev --setrw "$d"; test "$(blockdev --getro "$d")" = 0; done')

    def verify_target(self, r, slot):
        a = r['actions']
        for part, key in [('init_boot','patched_sha256'), ('md1img','staged_sha256')]:
            if part == 'md1img' and a[part]['status'].startswith('left-stock-'):
                expected = r['evidence']['md1img_sha256']
            else:
                expected = a[part][key]
            need(self.digest('sha256sum '+block(part,slot)) == checked_hash(expected),
                 part+' target readback differs from receipt')


def button(labels, *variants):
    return next((s for s in labels if len(s) < 50 and any(v in s.casefold() for v in variants)), None)


CHECK = ('check for update', 'check for system update', 'check for software update',
         'check now', 'check again')
FAILED = re.compile(r'verification failed|not compatible with the current|couldn.t verify|unable to verify', re.I)
CLEAN = re.compile(r'up[ -]to[ -]date|no (?:new |system |software )?updates? (?:are |is )?available|latest (?:software|version)', re.I)


def offer(phone, tail, old, timeout):
    """Return (fault, streaming). A timeout in a real verification is never 'no update'."""
    engine = Engine(old['slot'])
    started = time.monotonic()
    notes = False
    while time.monotonic()-started < timeout:
        labels = phone.texts()
        text = ' '.join(labels).casefold().replace('’', "'")
        engine.feed(tail.read())
        if engine.fault:
            # The verifier shows the same Got it label for an error as for release notes.
            if FAILED.search(text):
                dismiss = button(labels, 'got it', 'understood', 'okay')
                if dismiss:
                    phone.tap(dismiss)
                return engine.fault, None
            if button(labels, *CHECK) and 'verifying' not in text:
                return engine.fault, None
            time.sleep(2)
            continue
        if engine.streaming:
            return None, engine
        if engine.pending or FAILED.search(text) or 'verifying' in text or 'checking for updates' in text:
            time.sleep(2)
            continue
        need(not re.search(r'couldn.t check|unable to check|check failed|try again later|network error|'
                           r'no internet|installation failed|restart now|reboot now|download failed', text),
             'updater reports an error or pending restart')
        now = button(labels, 'update now','install now')
        got = button(labels, 'got it', 'understood')
        if got and not notes:
            phone.tap(got)
            if CLEAN.search(text) and not (engine.verifying or engine.verified):
                return None, None
            notes = True
        elif now:
            seen = set(re.findall(r'\b[A-Z][0-9A-Z]{2,8}[0-9]+\.[0-9]+(?:\.?[0-9]+)?-[0-9A-Za-z]+(?:-[0-9A-Za-z]+)?\b', ' '.join(labels)))
            if seen and old['build'] in seen:
                later = button(labels, 'update later', 'remind me later', 'not now', 'later')
                if later:
                    phone.tap(later)
                log('updater re-offers current build', old['build'], '— nothing to install')
                return 'same_build', None
            phone.tap(now)
            return None, engine
        if not (notes or engine.verifying or engine.verified):
            elapsed = time.monotonic()-started
            busy = re.search(r'checking|verifying|downloading|installing|preparing|update available|what.s new',text)
            if not busy and ((CLEAN.search(text) and elapsed >= 10) or
                             (elapsed >= 75 and button(labels, *CHECK))):
                return None, None
        time.sleep(3)
    raise Stop('timed out waiting for OTA offer or verify result', 3)


def apply(phone, args, old, result):
    phone.wake()
    restored = set()
    for attempt in range(1, args.max_verify_rounds+1):
        log('verify round', attempt, 'of', args.max_verify_rounds)
        if attempt > 1:
            phone.wake()
        labels = phone.texts()
        if FAILED.search(' '.join(labels)):
            dismiss = button(labels, 'got it', 'understood', 'okay')
            need(dismiss, 'cannot dismiss prior failed verification')
            phone.tap(dismiss)
            time.sleep(1)
            phone.start(OTA)
            labels = phone.texts()
            need(not FAILED.search(' '.join(labels)), 'prior failure still visible')
        check = button(labels, *CHECK)
        known = set(phone.receipts())
        keeper = Tail(phone, KLOG)
        tail = Tail(phone, ENGINE)
        if check:
            phone.tap(check)
        elif not button(labels, 'got it','update now','install now','understood'):
            if not restored and CLEAN.search(' '.join(labels)):
                return None
            raise Stop('missing Check button or recognized offer')
        fault, engine = offer(phone, tail, old, 180)
        if fault == 'same_build':
            return 'same_build'
        if fault:
            need(attempt < args.max_verify_rounds, 'verify rounds exhausted; no further writes')
            need(fault['part'] not in restored, 'repeat mismatch after verified restore')
            result['backup_attempt'] = CACHE+'/pre-'+old['build']+'/'+fault['part']+'.img'
            result['backups'].append(phone.restore(old, fault))
            del result['backup_attempt']
            restored.add(fault['part'])
            continue
        if not engine:
            need(not restored, 'offer vanished after source restore; inspect backups')
            return None
        deadline = time.monotonic()+args.apply_timeout
        while not engine.applied:
            if time.monotonic() >= deadline:
                raise Stop('apply timeout; updater may still be running', 3)
            engine.feed(tail.read())
            if engine.fault:
                break
            if not engine.applied:
                time.sleep(4)
        if engine.fault:
            # Update-now re-runs VerifyPayloadApplicable: a mismatch here is just the next pin.
            fault = engine.fault
            log('fault after Update now:', fault.get('part'), '— restore and retry')
            need(attempt < args.max_verify_rounds, 'verify rounds exhausted; no further writes')
            need(fault['part'] not in restored, 'repeat mismatch after verified restore')
            result['backup_attempt'] = CACHE+'/pre-'+old['build']+'/'+fault['part']+'.img'
            result['backups'].append(phone.restore(old, fault))
            del result['backup_attempt']
            restored.add(fault['part'])
            continue
        log('apply complete; waiting for keeper')
        return keeper, known
    raise Stop('no verify rounds')


def wait_keeper(phone, old, target, tail, known, timeout=600):
    deadline = time.monotonic()+timeout
    retried = False
    trigger = None
    denied = False
    phone.ready(old, target)
    while time.monotonic() < deadline:
        for line in tail.read().splitlines():
            m = re.search(r'===== TRIGGER \((\d{8}-\d{6})\): OTA applied to slot (_[ab])', line)
            if m:
                need(m[2] == target, 'wrong keeper trigger slot')
                trigger = f'{EVID}/{m[1]}{target}/receipt.json'
                need(trigger not in known, 'keeper reused old evidence')
                denied = False
                log('keeper trigger:', m[1], target)
            if trigger and 'Operation not permitted' in line and 'dd:' in line:
                denied |= any(block(p,target) + ':' in line for p in ('init_boot','md1img'))
            if 'TRIGGER complete:' not in line:
                continue
            need(trigger and 'receipt='+trigger in line, 'unmatched keeper completion')
            r = phone.receipt(trigger)
            known.add(trigger)
            trigger = None
            d, t, a = r['device'], r['trigger'], r['actions']
            ib, md = a['init_boot'], a['md1img']
            log('keeper:', ib['status'], md['status'], a['lk']['status'])
            need(r['dry_run'] is False and d['active_slot'] == old['slot'] and d['target_slot'] == target
                 and d['build_fingerprint'] == old['fingerprint'] and t['s1_init_boot_changed'] is True
                 and t['s2_readonly'] is True and t['confirm_polls'] >= 2
                 and t['bootctl_active_slot'] == target and ib['partition'] == 'init_boot'+target,
                 'unconfirmed, simulated or unrelated keeper receipt')
            flag = r['flags']['modem_rebuild_needed']
            need(type(flag) is bool, 'missing modem decision')
            if flag or md['status'].startswith('left-stock-'):
                phone.compatible(r)
            if 'write-failed' in (ib['status'], md['status']):
                need(denied and not retried, 'keeper write failed without recoverable permission error')
                phone.ready(old, target)
                log('keeper dd denied; enabling init_boot/md1img retry only, leaving dtbo alone')
                phone.allow_retry(target)
                retried = True
                continue
            need(ib['status'] == 'patched-verified' and ib['write_verified'] is True,
                 'keeper did not verify init_boot')
            need((md['status'] == 'flashed-staged-patched' and md['write_verified'] is True)
                 or md['status'].startswith('left-stock-'), 'modem write not verified')
            need(a['lk']['status'] in ('unchanged','overwritten-by-ota'), 'missing LK evidence')
            phone.verify_target(r, target)
            phone.ready(old, target)
            return summary(r)
        time.sleep(6)
    raise Stop('keeper timeout; no reboot', 3)


def reboot(phone, old, target):
    log('requesting reboot; waiting for fresh wireless boot_id')
    flip = Tail(phone, KLOG)
    try:
        phone.root('svc power reboot', timeout=15)
    except (Stop, RuntimeError):
        log('reboot command lost transport; will not resend')
    deadline, probe = time.monotonic()+300, time.monotonic()+45
    seen = False
    reason = 'wireless boot_id unchanged'
    while time.monotonic() < deadline:
        try:
            state = wireless()
            if state.get('boot_id') and state['boot_id'] != old['boot_id']:
                new = Phone()
                ident = new.identity()
                need(ident['boot_id'] == state['boot_id'], 'kernel boot_id differs from recovery')
                need(ident['slot'] == target and ident['build'] != old['build'] and
                     ident['fingerprint'] != old['fingerprint'], 'slot/build did not flip')
                need('uid=0(' in new.root('id'), 'root missing')
                flip.phone = new
                seen |= ('ACTIVE SLOT FLIP: '+old['slot']+' -> '+target) in flip.read()
                need(seen, 'waiting for fresh ACTIVE SLOT FLIP')
                new.ready(ident, target)
                need(new.call('settings get global adb_wifi_enabled') == '1', 'wireless debugging off')
                modules = new.root('ls -1 /data/adb/modules').splitlines()
                need({'moto_bedroom_access','moto_bedroom_bloat'} <= set(modules), 'bedroom modules missing')
                return new, dict(ident, endpoint=new.endpoint, modules=modules, root=True,
                                 adb_wifi_enabled='1', active_slot_flip=seen)
        except (Stop, RuntimeError, ValueError, OSError, KeyError, subprocess.TimeoutExpired) as e:
            reason = str(e) if isinstance(e, Stop) else 'waiting for guarded wireless connection'
        if time.monotonic() >= probe:
            try:
                host(sys.executable, 'tools/bedroom-phone-recovery.py', '--once', timeout=35, optional=True)
            except (Stop, OSError):
                pass
            probe = time.monotonic()+30
        time.sleep(5)
    raise Stop('reboot verification failed: '+reason, 4)


def extend(text, build, python):
    need(re.fullmatch(BUILD, build), 'unsafe build ID')
    if python:
        pattern = r"('ro\.build\.display\.id'\s*:\s*\()('"+BUILD+r"'(?:\s*,\s*'"+BUILD+r"')*)(\))"
    else:
        pattern = r'(case\s+(?:"\$\(getprop ro\.build\.display\.id\)"|"\$build")\s+in\s+)('+BUILD+r'(?:\|'+BUILD+r')*)(\))'
    matches = list(re.finditer(pattern, text))
    need(len(matches) == 1, 'unrecognized/ambiguous build allowlist')
    m = matches[0]
    items = ast.literal_eval('['+m[2]+']') if python else m[2].split('|')
    if build in items:
        return text
    return text[:m.end(2)] + (','+repr(build) if python else '|'+build) + text[m.end(2):]


def allowlists(build):
    changes = []
    for path in (CONTROL, CHARGE):
        need(not path.is_symlink(), 'symlinked allowlist')
        old = path.read_text()
        updated = extend(old, build, path == CONTROL)
        if path == CONTROL:
            compile(updated, str(path), 'exec')
        else:
            need(subprocess.run(['sh','-n'], input=updated, text=True, capture_output=True).returncode == 0,
                 'updated charge script failed syntax check')
        if updated != old:
            changes.append((path,old,updated))
    for path,old,updated in changes:
        with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as f:
            temp = Path(f.name)
            f.write(updated)
        try:
            temp.chmod(path.stat().st_mode & 0o777)
            need(path.read_text() == old, 'concurrent allowlist edit')
            os.replace(temp,path)
            need(path.read_text() == updated, 'allowlist readback failed')
        finally:
            temp.unlink(missing_ok=True)
    return [p.name for p,_,_ in changes]


def post(phone, result):
    log('post: extend build allowlists and recover charging')
    result['allowlists_changed'] = allowlists(result['new']['build'])
    charging = host(sys.executable, 'tools/charging-control.py','recover', timeout=240, optional=True)
    result['charging_rc'] = charging.returncode
    phone.start(KIOSK)
    result['kiosk'] = 'started'
    try:
        watch = host('systemctl','--user','start','moto-update-watch.service', optional=True)
        result['watch_rc'] = watch.returncode
    except (Stop, OSError):
        result['watch_rc'] = 'unavailable or timed out'
    log('watch service result:', result['watch_rc'])
    need(not charging.returncode, 'charging recover failed')


def run(phone, args, result):
    old = result['old'] = phone.status()
    log('source', old['build'], old['slot'], old['endpoint'])
    need(old['root'] and old['unlocked'] and old['boot_id'] == wireless().get('boot_id'), 'root/boot guard failed')
    phone.helper['guard'](unlocked=True)
    phone.ready(old, old['slot'])
    need(old['adb_wifi_enabled'] == '1', 'wireless debugging off')
    target = '_b' if old['slot'] == '_a' else '_a'
    result['backups'] = []
    pending = apply(phone, args, old, result)
    if pending in (None, 'same_build'):
        log('no update offered' if pending is None else 'no update offered (current build re-offered)')
        phone.start(KIOSK)
        return 'no update offered' if pending is None else 'no update offered (current build)'
    result['receipt'] = wait_keeper(phone, old, target, *pending)
    if args.no_reboot:
        return 'staged; no reboot requested'
    new, result['new'] = reboot(phone, old, target)
    if not args.skip_post:
        post(new, result)
    return 'reboot verified; post skipped' if args.skip_post else 'OTA verified'


def positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError('must be positive')
    return n


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status', help='read-only device and keeper summary')
    update = commands.add_parser('run', help='perform a real OTA if offered')
    update.add_argument('--no-reboot', action='store_true')
    update.add_argument('--max-verify-rounds', type=positive, default=4)
    update.add_argument('--apply-timeout', type=positive, default=1800, metavar='SECONDS')
    update.add_argument('--skip-post', action='store_true')
    update.add_argument('--reuse-old-modem', action='store_true',
                        help='new build ships a newer baseband: flash the staged patched modem anyway (keeper re-triggers after setrw) and keep the rebuild flag')
    args = parser.parse_args()
    result = {'command':args.command, 'exit':0}
    try:
        if args.command == 'status':
            result.update(Phone().status())
            result['result'] = 'status'
        else:
            with (LOCAL/'ota-do.lock').open('a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise Stop('another OTA runner is active') from None
                ph = Phone()
                ph.reuse_old_modem = bool(getattr(args, 'reuse_old_modem', False))
                result['result'] = run(ph, args, result)
                if getattr(ph, 'modem_kept_staged_for', None):
                    result['modem_kept_staged_for'] = ph.modem_kept_staged_for
    except (Exception, KeyboardInterrupt) as e:
        code = e.code if isinstance(e, Stop) else 3 if isinstance(e, subprocess.TimeoutExpired) else 2
        message = str(e) if isinstance(e, Stop) else type(e).__name__+'; inspect device/host state'
        log('STOP:', message)
        result.update(exit=code, result=message)
    print(json.dumps(result, sort_keys=True), flush=True)
    return result['exit']


if __name__ == '__main__':
    sys.exit(main())
