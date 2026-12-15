"""Regression cases for the USB boundary. Never touch a real gadget or disk."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import controller
from common import SafetyError


class StabilityTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.cfg = {key: str(self.base / key) for key in
                    ('state', 'requests', 'image', 'mount', 'incoming')}
        self.cfg.update(uid=os.getuid(), gid=os.getgid())
        for key in ('state', 'requests', 'mount', 'incoming'):
            Path(self.cfg[key]).mkdir()
        Path(self.cfg['image']).write_text('fixture')
        self.state = self.base / 'state'
        self.queue = self.base / 'requests'
        self.marker = self.state / 'recovery-required.json'
        self.ejected = dict(module_loaded=True, host_ejected=True,
                            udc={'usb': 'configured'}, lun_files={'/fake/lun0/file': ''})
        self.online = dict(self.ejected, host_ejected=False,
                           lun_files={'/fake/lun0/file': self.cfg['image']})
        self.live = stack.enter_context(patch.object(controller, 'usb_state', return_value=self.ejected))
        self.run = stack.enter_context(patch.object(controller, 'run', side_effect=AssertionError('unexpected command')))
        self.disconnect = stack.enter_context(patch.object(controller, 'disconnect'))
        self.present = stack.enter_context(patch.object(controller, 'present'))
        stack.enter_context(patch.object(controller, 'assert_our_image'))
        stack.enter_context(patch.object(controller, 'ensure_not_local'))
        stack.enter_context(patch.object(controller.os, 'sync'))

    def queue_request(self, action, age=0):
        item = {'time': time.time() - age, 'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}
        if action == 'sync':
            name = 'refresh.json'
            item['host_ejected'] = True
        else:
            name = 'control.json'
            item.update(action=action, target_safe=True)
        (self.queue / name).write_text(json.dumps(item))

    def status(self):
        return json.loads((self.state / 'status.json').read_text())

    def test_eject_held_without_reconnect_even_with_pending_work(self):
        (self.queue / 'pending').write_text('{}')
        with patch.object(controller, 'sync_once') as sync:
            for _ in range(12):
                controller.poll(self.cfg)
            sync.assert_not_called()
        self.assertEqual(self.status()['phase'], 'ejected')
        self.assertTrue(self.status()['pending'])
        self.disconnect.assert_not_called()
        self.present.assert_not_called()

    def test_conflicting_commands_both_discarded(self):
        self.queue_request('present')
        self.queue_request('sync')
        with patch.object(controller, 'sync_once') as sync:
            controller.poll(self.cfg)
            controller.poll(self.cfg)
            sync.assert_not_called()
        self.present.assert_not_called()
        self.disconnect.assert_not_called()
        self.assertEqual(list(self.queue.iterdir()), [])

    def test_malformed_command_does_not_wedge_poll(self):
        self.live.return_value = self.online
        for body in [b'{', b'[]', b'null', b'\xff', b'{"time":[]}', b' ' * 5000]:
            for name in ('refresh.json', 'control.json'):
                with self.subTest(body=body[:12], name=name):
                    p = self.queue / name
                    p.write_bytes(body)
                    controller.poll(self.cfg)
                    self.assertFalse(p.exists())
                    self.assertTrue(self.status().get('error'))
                    controller.poll(self.cfg)
        self.present.assert_not_called()
        self.disconnect.assert_not_called()

    def test_directory_in_queue_preserved_without_wedging_timer(self):
        invalid = self.queue / 'control.json'
        invalid.mkdir()
        (invalid / 'example').write_text('keep')
        controller.poll(self.cfg)
        self.assertFalse(invalid.exists())
        self.assertTrue(self.status().get('error'))
        self.assertEqual(next(self.queue.glob('*/example')).read_text(), 'keep')
        controller.poll(self.cfg)
        self.disconnect.assert_not_called()
        self.present.assert_not_called()

    def test_busy_control_lock_does_not_overwrite_status(self):
        controller.status_write(self.cfg, phase='syncing')
        expected = self.status()
        with patch.object(controller, 'load_config', return_value=self.cfg), \
                patch.object(controller.os, 'geteuid', return_value=0), \
                patch.object(sys, 'argv', ['controller.py', 'present']), \
                patch.object(controller, 'lock', side_effect=SafetyError('Storage is busy')), \
                patch.object(sys, 'stderr'):
            self.assertEqual(controller.main(), 1)
        self.assertEqual(self.status(), expected)
        self.present.assert_not_called()

    def test_stale_refresh_never_falls_through_to_auto_eject(self):
        self.queue_request('sync', age=121)
        with patch.object(controller, 'sync_once') as sync:
            controller.poll(self.cfg)
            sync.assert_not_called()

    def test_cli_presentation_invalidates_old_web_handoff(self):
        self.queue_request('sync')
        with patch.object(controller, 'load_config', return_value=self.cfg), \
                patch.object(controller.os, 'geteuid', return_value=0), \
                patch.object(sys, 'argv', ['controller.py', 'present']):
            self.assertEqual(controller.main(), 0)
        self.assertFalse((self.queue / 'refresh.json').exists())
        self.present.assert_called_once_with(self.cfg)

    def test_host_ownership_checked_inside_data_lock(self):
        @contextmanager
        def delayed_lock(*args, **kwargs):
            self.live.return_value = self.online
            yield
        with patch.object(controller, 'lock', delayed_lock), self.assertRaises(SafetyError):
            controller.sync_once(self.cfg)
        self.disconnect.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_expired_after_wait_is_not_authority_to_detach(self):
        self.live.return_value = self.online
        @contextmanager
        def slow_lock(*args, **kwargs):
            with patch.object(time, 'time', return_value=time.time() + 180):
                yield
        for action in ('disconnect', 'sync'):
            with self.subTest(action=action), patch.object(controller, 'lock', slow_lock):
                self.queue_request(action)
                try:
                    controller.poll(self.cfg)
                except SafetyError:
                    pass
                self.disconnect.assert_not_called()

    def test_marker_precedes_detach_and_survives_probe_failures(self):
        self.disconnect.side_effect = lambda cfg: self.assertTrue(self.marker.exists())
        for result in [subprocess.CompletedProcess([], 0, 'ext4\n'),
                       subprocess.CompletedProcess([], 2, 'vfat\n'),
                       subprocess.TimeoutExpired('blkid', 120)]:
            with self.subTest(result=result):
                self.marker.unlink(missing_ok=True)
                self.run.side_effect = [result]
                with self.assertRaises((SafetyError, subprocess.TimeoutExpired)):
                    controller.sync_once(self.cfg)
                self.assertTrue(self.marker.exists())
                self.present.assert_not_called()

    def test_interrupted_unmount_never_commits_or_presents(self):
        def fake_run(cmd, *args, **kwargs):
            if cmd == 'umount' and kwargs.get('check', True):
                raise SafetyError('busy')
            return subprocess.CompletedProcess([], 0, 'vfat\n' if cmd == 'blkid' else '')
        self.run.side_effect = fake_run
        with self.assertRaisesRegex(SafetyError, 'busy'):
            controller.sync_once(self.cfg, acknowledged=True)
        self.assertTrue(self.marker.exists())
        self.assertFalse((self.state / 'manifest.json').exists())
        self.present.assert_not_called()

    def test_idle_sysfs_read_does_not_hold_control_lock_indefinitely(self):
        from threading import Event
        unblock = Event()
        def slow_status(cfg):
            unblock.wait(0.5)
            return self.online
        self.live.side_effect = slow_status
        try:
            with patch.object(controller, 'IDLE_READ_TIMEOUT', 0.02, create=True):
                with self.assertRaisesRegex(SafetyError, 'timed out'):
                    controller.poll(self.cfg)
        finally:
            unblock.set()
        self.disconnect.assert_not_called()
        self.present.assert_not_called()

    def test_idle_scan_budget_and_immediate_web_pending(self):
        self.cfg['runtime'] = str(self.base / 'runtime')
        self.live.return_value = self.online
        with patch.object(controller, 'scan', wraps=controller.scan) as scan:
            for _ in range(12):
                controller.poll(self.cfg)
            self.assertEqual(scan.call_count, 1)
            stamp = Path(self.cfg['runtime']) / 'scan.stamp'
            os.utime(stamp, (1, 1))
            controller.poll(self.cfg)
            self.assertEqual(scan.call_count, 2)
            (self.queue / 'pending').touch()
            controller.poll(self.cfg)
            self.assertTrue(self.status()['pending'])
            self.assertEqual(scan.call_count, 2)

    def test_boot_does_not_recycle_a_preexisting_ejected_module(self):
        with self.assertRaises(SafetyError):
            controller.sync_once(self.cfg, boot=True)
        self.disconnect.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_controller_reports_uncertain_media_instead_of_ready(self):
        self.live.return_value = dict(self.online, lun_files={})
        controller.poll(self.cfg)
        self.assertEqual(self.status()['phase'], 'media-unknown')
        self.disconnect.assert_not_called()

    def test_single_acknowledged_sync_and_then_idle(self):
        def fake_run(cmd, *args, **kwargs):
            return subprocess.CompletedProcess([], 0, 'vfat\n' if cmd == 'blkid' else '')
        self.run.side_effect = fake_run
        self.queue_request('sync')
        controller.poll(self.cfg)
        self.assertFalse(self.marker.exists())
        self.assertTrue((self.state / 'manifest.json').exists())
        for _ in range(3):
            controller.poll(self.cfg)
        self.disconnect.assert_called_once()
        self.present.assert_called_once()


if __name__ == '__main__':
    unittest.main()
