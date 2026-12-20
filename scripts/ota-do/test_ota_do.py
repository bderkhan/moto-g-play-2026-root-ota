"""Offline tests only. No production ADB, UI, service, or filesystem writes."""
from pathlib import Path
import importlib.util
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch, call

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('ota_do', HERE/'ota-do.py')
assert spec is not None and spec.loader is not None
ota = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ota)
LINES = (HERE/'samples/engine-111-3.log').read_text().splitlines(True)
REC = json.loads((HERE/'samples/keeper-111-3.json').read_text())
LOG = REC['log']
OLD = dict(slot='_a', build='W1WNS36.18-111-1', boot_id='old', unlocked=True,
           fingerprint=REC['20261219-204358']['device']['build_fingerprint'], root=True, adb_wifi_enabled='1', endpoint='mock')
ARGS = SimpleNamespace(max_verify_rounds=4, apply_timeout=1800, no_reboot=True, skip_post=False)
VERIFY = ''.join(LINES[:6])
LK = ''.join(LINES[12:18])
GOOD = ''.join(LINES[18:20])
APPLY = ''.join(LINES[20:])
LIVE = (HERE/'samples/check-111-3.logcat').read_text()
# Align the newer B-side sample with the A-side mock drill only.
INIT = LIVE.replace('init_boot_b', 'init_boot_a')


class Clock:
    def __init__(self):
        self.now = 0

    def monotonic(self):
        return self.now

    def sleep(self, n):
        self.now += n

    def strftime(self, *_):
        return str(self.now)


class Stream:
    def __init__(self, *chunks):
        self.chunks = iter(chunks)

    def read(self):
        return next(self.chunks, '')


def keeper():
    return Stream('', '', LOG[0], LOG[1], LOG[2], '', LOG[3], LOG[4])


def mocked():
    p = Mock()
    p.helper = {'guard': Mock()}
    p.status.return_value = OLD
    p.receipts.return_value = []
    p.receipt.side_effect = lambda path: REC[path.split('/')[-2][:-2]]
    p.restore.side_effect = lambda old, f: f['part']+'.img'
    return p


class TestOTA(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.enterContext(patch.object(ota, 'time', self.clock))
        self.enterContext(patch.object(ota, 'wireless', return_value={'boot_id':'old'}))
        self.enterContext(patch.object(ota.subprocess, 'run', side_effect=AssertionError('external call')))
        self.p = mocked()

    def test_archived_and_logcat_messages(self):
        for data, part in [(VERIFY,'md1img'), (LK,'lk'), (INIT,'init_boot')]:
            e = ota.Engine('_a')
            for msg in data.splitlines():
                e.feed('I update_engine: '+msg)
            self.assertEqual(e.fault['part'], part)
            self.assertNotEqual(e.fault['Expected'], e.fault['Calculated'])
            self.assertIn(':', e.fault['blocks'])
        e = ota.Engine('_a')
        e.feed(GOOD + APPLY.split('Update successfully')[0])
        self.assertTrue(e.download)
        self.assertFalse(e.applied)
        e.feed('sessionAttemptResult 0')
        self.assertTrue(e.applied)
        with self.assertRaises(ota.Stop):
            e.feed('"sessionAttemptResult": 7,')

    def test_live_error_dialog_and_extents(self):
        self.p.texts.side_effect = [['Verifying that your device is ready to be updated…','Got it'],
                                    ['Package verification failed','Got it']]
        fault, engine = ota.offer(self.p, Stream('', LIVE), dict(OLD, slot='_b'), 60)
        self.assertIsNone(engine)
        self.assertEqual(fault['part'],'init_boot')
        self.assertEqual(fault['blocks'],'0:1,803:1')
        self.assertIn('skip=803 count=1',ota.region_cmd('/image',fault['blocks'],8388608))
        self.p.tap.assert_called_once_with('Got it')

    def test_untrusted_faults(self):
        for data in (VERIFY.replace('md1img_a','md1img_b'), VERIFY.replace('md1img','dtbo'),
                     VERIFY.replace('/dev/block','/not/block'), VERIFY+LK, APPLY+VERIFY):
            with self.assertRaises(ota.Stop):
                ota.Engine('_a').feed(data)
        e = ota.Engine('_a')
        e.feed(VERIFY.splitlines()[-1])
        self.assertIsNone(e.fault)
        with self.assertRaises(ota.Stop):
            ota.region_cmd('/image','0:4',4096)
        with self.assertRaises(ota.Stop):
            ota.image_name('lk','_b',['lk_a.img','lk_b_patched.img'])

    def test_four_checks_and_permission_retry(self):
        p = self.p
        p.texts.side_effect = [['Check for updates now'],['Check again']]*3 + [
            ['Check for updates'],['Got it!'],["See what's new",'Update now!']]
        tails = []
        for fault in [INIT,VERIFY,LK]:
            tails.extend([Stream(),Stream(fault)])
        tails.extend([keeper(),Stream('', '',GOOD, APPLY)])
        result = {}
        with patch.object(ota, 'Tail', side_effect=tails):
            self.assertIn('staged', ota.run(p,ARGS,result))
        self.assertEqual(result['backups'], ['init_boot.img','md1img.img','lk.img'])
        self.assertEqual(p.tap.call_args_list[-2:], [call('Got it!'),call('Update now!')])
        self.assertEqual(p.tap.call_count, 6)
        self.assertEqual(p.compatible.call_count, 2)
        p.allow_retry.assert_called_once_with('_b')
        p.verify_target.assert_called_once_with(REC['20261219-204358'],'_b')
        p.root.assert_not_called()

    def test_no_update_idle_and_explicit(self):
        for text in [['System is up-to-date'],['Check for updates']]:
            p = mocked()
            p.texts.side_effect = [['Check for updates']]+[text]*40
            with patch.object(ota, 'Tail', return_value=Stream()):
                self.assertEqual(ota.run(p, ARGS, {}), 'no update offered')
            p.tap.assert_called_once_with('Check for updates')
            p.start.assert_called_once_with(ota.KIOSK)
            p.restore.assert_not_called()

    def test_error_not_no_offer(self):
        self.p.texts.return_value = ['Network error','Check again']
        with self.assertRaises(ota.Stop):
            ota.offer(self.p, Stream(), OLD, 15)

    def test_no_write_last_round(self):
        self.p.texts.return_value = ['Check for updates']
        with patch.object(ota, 'Tail', side_effect=[Stream(),Stream(INIT)]), self.assertRaises(ota.Stop):
            ota.apply(self.p, SimpleNamespace(max_verify_rounds=1), OLD, {})
        self.p.restore.assert_not_called()

    def test_timeout_during_download(self):
        self.p.texts.side_effect = [['Check again'], ['Update now']]
        with patch.object(ota,'Tail', side_effect=[Stream(), Stream('', GOOD+'Completed DownloadAction')]), \
                self.assertRaises(ota.Stop) as ctx:
            ota.apply(self.p, ARGS, OLD, {})
        self.assertEqual(ctx.exception.code,3)

    def test_stale_or_unconfirmed_keeper(self):
        stale = {REC['20261219-204043']['evidence']['dir']+'/receipt.json'}
        for stream, paths in [(keeper(),stale), (Stream(LOG[4]),set()),
                              (Stream(LOG[0],LOG[2]),set()),(Stream(LOG[0].replace('_b','_a')),set())]:
            with self.assertRaises(ota.Stop):
                ota.wait_keeper(self.p, OLD, '_b', stream, paths)
        self.p.allow_retry.assert_not_called()
        with self.assertRaises(ota.Stop) as ctx:
            ota.wait_keeper(self.p, OLD, '_b', Stream(), set(), 90)
        self.assertEqual(ctx.exception.code,3)

    def test_modem_mismatch_never_retries_or_reboots(self):
        p = self.p
        p.compatible.side_effect = lambda r: ota.Phone.compatible(p,r)
        p.image.return_value = ('evidence','hash')
        p.baseband.side_effect = ['MT6835N_A.1R','MT6835N_B.2R']
        with patch.object(ota,'apply',return_value=(keeper(),set())), \
                patch.object(ota,'reboot') as reboot, self.assertRaisesRegex(ota.Stop,'baseband differs'):
            ota.run(p,SimpleNamespace(no_reboot=False),{})
        p.allow_retry.assert_not_called()
        reboot.assert_not_called()

    def test_source_backup_before_write(self):
        r = REC['20261219-204358']
        p = self.p
        p.receipts.return_value = [r['evidence']['dir']+'/receipt.json']
        p.image.return_value = ('/stock',r['evidence']['init_boot_stock_sha256'])
        p.root.side_effect = ['8388608','8388608','','']
        patched = r['actions']['init_boot']['patched_sha256']
        p.digest.side_effect = [patched, '1'*64,'2'*64,patched]
        fault = dict(part='init_boot',started=True,Expected='1'*64,Calculated='2'*64,blocks='0:2')
        path = ota.Phone.restore(p, dict(OLD,slot='_b'),fault)
        backup, restore = [c.args[0] for c in p.root.call_args_list[-2:]]
        self.assertIn('dd if=/dev/block/by-name/init_boot_b',backup)
        self.assertNotIn('of=/dev/block',backup)
        self.assertIn('sha256sum '+path,backup)
        self.assertIn('of=/dev/block/by-name/init_boot_b',restore)
        self.assertNotIn('init_boot_a',restore)
        self.assertLess(restore.index('sha256sum '+path),restore.index('of=/dev/block'))
        self.assertIn('sha256sum /dev/block/by-name/init_boot_b',restore.split('conv=fsync')[-1])

    def test_backup_failure_stops_before_write(self):
        p = self.p
        r = REC['20261219-204358']
        p.receipts.return_value = [r['evidence']['dir']+'/receipt.json']
        p.image.return_value = ('/stock',r['evidence']['md1img_sha256'])
        p.root.side_effect = ['209715200','209715200',ota.Stop('backup failed')]
        e = ota.Engine('_b')
        e.feed(VERIFY.replace('md1img_a','md1img_b'))
        p.digest.side_effect = [r['actions']['init_boot']['patched_sha256'],e.fault['Expected'],
                                e.fault['Calculated'],r['actions']['md1img']['staged_sha256']]
        with self.assertRaisesRegex(ota.Stop, 'backup failed'):
            ota.Phone.restore(p,dict(OLD,slot='_b'),e.fault)
        self.assertFalse(any('of=/dev/block' in c.args[0] for c in p.root.call_args_list))

    def test_retry_devices(self):
        ota.Phone.allow_retry(self.p,'_b')
        cmd = self.p.root.call_args.args[0]
        self.assertIn('init_boot_b',cmd)
        self.assertIn('md1img_b',cmd)
        self.assertNotIn('dtbo',cmd)
        self.assertNotIn('dd ',cmd)

    def test_allowlist_exact_idempotent(self):
        a,b,c = [f'W1WNS36.18-111-{n}' for n in (1,3,5)]
        for text,py,end in [(f"expected={{'ro.build.display.id':('{a}','{b}'),'other':0}}",True,f"'{b}','{c}')"),
                            (f'case "$(getprop ro.build.display.id)" in {a}|{b}) ;; esac',False,f'{b}|{c})')]:
            new = ota.extend(text,c,py)
            self.assertIn(end,new)
            self.assertEqual(ota.extend(new,c,py),new)
            with self.assertRaises(ota.Stop):
                ota.extend(text,'bad;cmd',py)
            with self.assertRaises(ota.Stop):
                ota.extend(text+text,c,py)

    def test_post_order_and_nonfatal_watch(self):
        order = []
        def host(*args, **kwargs):
            order.append(args[-1])
            return SimpleNamespace(returncode=1 if args[0]=='systemctl' else 0)
        result = {'new': {'build': 'NEXT'}}
        self.p.start.side_effect = order.append
        with patch.object(ota, 'allowlists', side_effect=order.append), patch.object(ota,'host',side_effect=host):
            ota.post(self.p, result)
        self.assertEqual(order,['NEXT','recover',ota.KIOSK,'moto-update-watch.service'])
        self.assertEqual(result['watch_rc'],1)

    def test_skip_post(self):
        args = SimpleNamespace(no_reboot=False,skip_post=True)
        with patch.object(ota,'apply',return_value=(keeper(),set())), \
                patch.object(ota,'reboot',return_value=(self.p,{'build':'NEXT'})) as restart, \
                patch.object(ota,'post') as post:
            self.assertIn('post skipped',ota.run(self.p,args,{}))
        restart.assert_called_once_with(self.p, OLD, '_b')
        post.assert_not_called()

    def test_reboot_requires_new_boot_and_flip(self):
        fresh = mocked()
        fresh.identity.return_value = dict(OLD,slot='_b',build='NEXT',boot_id='new',fingerprint='new')
        fresh.root.side_effect = ['uid=0(root)','moto_bedroom_access\nmoto_bedroom_bloat']
        fresh.call.return_value = '1'
        with patch.object(ota,'Tail',return_value=Stream(LOG[-1])), patch.object(ota,'Phone',return_value=fresh), \
                patch.object(ota,'wireless',side_effect=[{'boot_id':'old'},{'boot_id':'new'}]):
            self.assertTrue(ota.reboot(self.p,OLD,'_b')[1]['active_slot_flip'])
        with patch.object(ota,'Tail',return_value=Stream()), patch.object(ota,'host') as host, \
                self.assertRaises(ota.Stop) as ctx:
            ota.reboot(self.p,OLD,'_b')
        self.assertEqual(ctx.exception.code,4)
        self.assertTrue(host.called)


if __name__ == '__main__':
    unittest.main()
