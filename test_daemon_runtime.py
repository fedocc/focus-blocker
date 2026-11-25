"""The daemon must retain Python's real signing identity across launchd restarts."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import stat
import subprocess
import unittest

import install


class DaemonRuntimeTests(unittest.TestCase):
    def resolve(self, uid=0, mode=stat.S_IFREG | 0o755):
        return patch.multiple(install.Path,
                              resolve=lambda *a, **kw: Path('/protected/Python/bin/python3'),
                              lstat=lambda *a, **kw: SimpleNamespace(st_uid=uid, st_mode=mode))

    def test_resolves_tool_symlink_and_requires_apple_python_signature(self):
        with self.resolve(), patch.object(install.subprocess, 'run') as run:
            self.assertEqual(install.daemon_python(), '/protected/Python/bin/python3')
        self.assertEqual(run.call_args.args[0], [
            '/usr/bin/codesign', '--verify', '--strict', '--test-requirement',
            '=anchor apple and identifier "com.apple.python3"', '/protected/Python/bin/python3'])
        self.assertTrue(run.call_args.kwargs['check'])

    def test_rejects_user_owned_or_writable_runtime_before_signature_check(self):
        for uid, mode in [(501, stat.S_IFREG | 0o755), (0, stat.S_IFREG | 0o775),
                          (0, stat.S_IFREG | 0o757), (0, stat.S_IFDIR | 0o755)]:
            with self.subTest(uid=uid, mode=mode), self.resolve(uid, mode), \
                    patch.object(install.subprocess, 'run') as run:
                with self.assertRaises(RuntimeError): install.daemon_python()
                run.assert_not_called()

    def test_invalid_signature_never_falls_back_to_tool_shim(self):
        with self.resolve(), patch.object(install.subprocess, 'run',
                side_effect=subprocess.CalledProcessError(1, 'codesign')):
            with self.assertRaises(subprocess.CalledProcessError): install.daemon_python()


if __name__ == '__main__':
    unittest.main()
