"""Privileged cadence updates refuse unrelated code and active sessions."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import install_attempt_cadence as install


class CadenceInstallTests(unittest.TestCase):
    def test_idle_check_never_interrupts_focus_break_or_a_lease(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(install, 'BASE', Path(directory)), patch.object(install, 'trusted'):
            base = Path(directory)
            for session in ({'phase': 'focus'}, {'phase': 'break'}, None):
                (base / 'study.json').write_text(json.dumps({'schema': 1, 'session': session}))
                before = (base / 'study.json').read_bytes()
                if session:
                    with self.assertRaises(RuntimeError):
                        install.idle()
                else:
                    install.idle()
                self.assertEqual((base / 'study.json').read_bytes(), before)
            (base / 'lease.json').write_text('{"service":"telegram"}')
            with self.assertRaises(RuntimeError):
                install.idle()
            self.assertTrue((base / 'lease.json').exists())

    def test_only_cadence_functions_may_differ(self):
        old = 'def validate():\n    return 1\ndef service_for_url():\n    return "old"\n'
        allowed = old.replace('return 1', 'return 2')
        unrelated = allowed.replace('return "old"', 'return "changed"')
        self.assertEqual(install.unrelated_ast(old, 'focus_service_policy.py'),
                         install.unrelated_ast(allowed, 'focus_service_policy.py'))
        self.assertNotEqual(install.unrelated_ast(old, 'focus_service_policy.py'),
                            install.unrelated_ast(unrelated, 'focus_service_policy.py'))
        self.assertEqual(set(install.CODE), {'focus_youtube_guard.py', 'focus_service_policy.py', 'focus_open.py'})
        for name in ('youtube-usage.json', 'service-usage.json', 'study.json', 'lease.json', 'no-manual-overrides'):
            self.assertIn(name, install.DATA)
