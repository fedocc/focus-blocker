"""The embedded viewer cannot inherit any ordinary or administrative lease."""
import json
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import focus_youtube_guard as guard


class BrowserSurfaceTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.base = Path(self.folder.name)
        self.marker = self.base/'browser-surfaces-required'
        self.marker.write_text('Always protect the embedded viewer')
        self.marker.chmod(0o444)
        self.base_patch = patch.object(guard, 'BASE', self.base)
        self.base_patch.start(); self.addCleanup(self.base_patch.stop)
        original = Path.lstat
        def protected(path, *args, **kwargs):
            value = original(path, *args, **kwargs)
            if path == self.marker:
                return SimpleNamespace(st_uid=0, st_mode=value.st_mode)
            return value
        p = patch.object(Path, 'lstat', protected)
        p.start(); self.addCleanup(p.stop)

    def test_native_inspection_does_not_read_or_obey_a_lease(self):
        for lease in ({'service':'youtube'}, {'service':'instagram'},
                      {'service':'youtube','youtube_scope':{'temporary_full_access':True}}):
            with self.subTest(lease=lease):
                (self.base/'lease.json').write_text(json.dumps(lease))
                with patch.object(guard.os,'geteuid',return_value=0), \
                        patch.object(guard,'check_native_previews',return_value={'ok':True}) as native:
                    guard.guard_browser_surfaces()
                    native.assert_called_once_with(
                        Path('/Applications/Focus Browser Guard.app/Contents/MacOS/FocusBrowserGuard'),
                        self.base/'browser-surfaces-identity.json')
                self.assertEqual(json.loads((self.base/'lease.json').read_text()),lease)

    def test_checks_embedded_browser_without_any_normal_browser_running(self):
        with patch.object(guard,'guard_browser_surfaces') as native, \
                patch.object(guard,'browser_processes',return_value=set()):
            self.assertEqual(guard.browser_report(),[])
            native.assert_called_once()

    def test_timeout_recovery_only_sends_the_bounded_menu_recovery_command(self):
        with patch.object(guard.os,'geteuid',return_value=0), \
                patch.object(guard,'check_native_previews',return_value={'ok':True}) as native:
            guard.guard_browser_surfaces(recover_menus=True)
        self.assertEqual(native.call_args.kwargs,{'request':b'2'})

    def test_menu_timeout_recovers_and_requires_a_fresh_browser_snapshot(self):
        session=Mock()
        session.run.side_effect=[guard.gui_script.ScriptTimeout('menu blocked event'), 'B\x1fDia\x1f2\n']
        with patch.object(guard,'guard_browser_surfaces') as native, \
                patch.object(guard,'browser_processes',return_value={'Dia'}), \
                patch.object(guard,'username',return_value='owner'), \
                patch.object(guard.pwd,'getpwnam',return_value=SimpleNamespace(pw_uid=501)), \
                patch.object(guard,'_USER_SCRIPT_SESSIONS',{}), \
                patch.object(guard.gui_script,'ScriptSession',return_value=session), \
                patch.object(guard.time,'sleep'):
            report=guard.browser_report()
        self.assertEqual(report.errors,{})
        self.assertEqual(report[0]['name'],'Dia')
        self.assertEqual(report[0]['total_tabs'],2)
        self.assertEqual(session.run.call_count,2)
        native.assert_any_call(recover_menus=True)

    def test_untrusted_or_failed_inspection_cannot_return_a_healthy_report(self):
        with patch.object(guard,'guard_browser_surfaces',side_effect=RuntimeError('permission lost')), \
                patch.object(guard,'browser_processes',return_value=set()):
            with self.assertRaises(RuntimeError):guard.browser_report()

    def test_writable_marker_is_rejected_before_launching_helper(self):
        self.marker.chmod(0o666)
        with patch.object(guard.os,'geteuid',return_value=0), \
                patch.object(guard,'check_native_previews') as native:
            with self.assertRaises(RuntimeError):guard.guard_browser_surfaces()
            native.assert_not_called()

    def test_optional_component_has_no_effect_until_owner_installs_it(self):
        self.marker.unlink()
        with patch.object(guard.os,'geteuid',return_value=0), \
                patch.object(guard,'check_native_previews') as native:
            guard.guard_browser_surfaces();native.assert_not_called()


if __name__ == '__main__':unittest.main()
