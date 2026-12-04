"""IPC regression tests. Fake signed peers inspect only test data, never UI."""
import contextlib
import hashlib
import json
from pathlib import Path
import socket
import stat
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
import focus_youtube_guard as guard

REPLY = {'schema': 2, 'kind': 'inspection', 'ok': True, 'closed': 0}


class PersistentPreviewTests(unittest.TestCase):
    def setUp(self):
        self.session = guard.NativePreviewSession(Path('/signed/Test.app/Contents/MacOS/Guard'), 'a' * 40, 'test', 501)
        self.addCleanup(self.session.close)
        self.peers = []
        self.threads = []
        self.calls = []
        self.responses = []
        self.requests = []
        self.trust = patch.object(guard, 'native_peer_matches', return_value=True)
        self.trust.start()
        self.addCleanup(self.trust.stop)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.session.close()
        for peer in self.peers:
            try: peer.close()
            except OSError: pass
        for thread in self.threads: thread.join(1)

    @contextlib.contextmanager
    def launch(self, command):
        self.calls.append(command)
        endpoint = command[-1]
        peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.peers.append(peer)
        peer.connect(endpoint)
        def worker():
            try:
                while True:
                    request = peer.recv(1)
                    if request not in (b'1',b'2'): break
                    self.requests.append(request)
                    value = self.responses.pop(0) if self.responses else dict(REPLY)
                    if value is None: break
                    peer.sendall(value if isinstance(value, bytes) else json.dumps(value).encode() + b'\n')
            except OSError: pass
            finally: peer.close()
        thread = threading.Thread(target=worker, daemon=True)
        self.threads.append(thread)
        thread.start()
        yield

    def test_one_launch_for_many_fresh_inspections(self):
        self.responses = [dict(REPLY, closed=n) for n in range(60)]
        with patch.object(guard, 'preview_launcher', self.launch):
            self.assertEqual([self.session.inspect()['closed'] for _ in range(60)], list(range(60)))
        self.assertEqual(len(self.calls), 1)
        self.assertIn('--serve-socket', self.calls[0])

    def test_denial_and_recovery_are_fresh_without_restarting(self):
        self.responses = [dict(REPLY), dict(REPLY, ok=False, error='permission lost'), dict(REPLY, closed=3)]
        with patch.object(guard, 'preview_launcher', self.launch):
            self.session.inspect()
            with self.assertRaisesRegex(RuntimeError, 'permission lost'): self.session.inspect()
            self.assertEqual(self.session.inspect()['closed'], 3)
        self.assertEqual(len(self.calls), 1)

    def test_menu_recovery_uses_the_same_authenticated_connection(self):
        with patch.object(guard, 'preview_launcher', self.launch):
            self.session.inspect()
            self.session.inspect(request=b'2')
            self.session.inspect()
        self.assertEqual(self.requests,[b'1',b'2',b'1'])
        self.assertEqual(len(self.calls),1)

    def test_unrecognized_native_operation_is_rejected_before_it_is_sent(self):
        with self.assertRaises(ValueError): self.session.exchange(b'3')
        self.assertEqual(self.requests,[])

    def test_eof_is_not_cached_success_and_retry_is_throttled(self):
        self.responses = [dict(REPLY), None]
        with patch.object(guard, 'preview_launcher', self.launch):
            self.session.inspect()
            with self.assertRaises(RuntimeError): self.session.inspect()
            with self.assertRaisesRegex(RuntimeError, 'повторного'): self.session.inspect()
            self.assertEqual(len(self.calls), 1)
            self.session.last_start -= guard.SCRIPT_TIMEOUT
            self.assertTrue(self.session.inspect()['ok'])
            self.assertEqual(len(self.calls), 2)

    def test_peer_identity_is_rechecked_on_every_request(self):
        with patch.object(guard, 'preview_launcher', self.launch): self.session.inspect()
        with patch.object(guard, 'native_peer_matches', return_value=False):
            with self.assertRaises(RuntimeError): self.session.inspect()
        self.assertIsNone(self.session.connection)

    def test_malformed_oversized_and_test_responses_cannot_authorize(self):
        values = [b'{}\n{}\n', b'not-json\n', b'x' * 4096,
                  {'schema': 2, 'kind': 'transport-test', 'ok': True},
                  dict(REPLY, ok=1), [], {'ok': True}]
        for value in values:
            with self.subTest(value=str(value)[:50]):
                self.session.close()
                self.session.last_start -= guard.SCRIPT_TIMEOUT
                self.responses = [value]
                with patch.object(guard, 'preview_launcher', self.launch):
                    with self.assertRaises(RuntimeError): self.session.inspect()
                self.assertIsNone(self.session.connection)

    def test_timeout_cannot_authorize(self):
        peer = types.SimpleNamespace(settimeout=lambda value: None, sendall=lambda value: None,
                    recv=lambda size: (_ for _ in ()).throw(socket.timeout()),
                    shutdown=lambda value: None, close=lambda: None)
        self.session.connection, self.session.pid = peer, 123
        with self.assertRaises(RuntimeError): self.session.inspect()
        self.assertIsNone(self.session.connection)


class NativeIdentityTests(unittest.TestCase):
    def test_tampering_or_writable_identity_is_rejected_before_any_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable, identity = root / 'guard', root / 'identity.json'
            executable.write_bytes(b'protected-binary')
            data = {'cdhash': 'a' * 40, 'sha256': hashlib.sha256(executable.read_bytes()).hexdigest()}
            identity.write_text(json.dumps(data))
            original = Path.lstat
            def protected(path, *args, **kwargs):
                info = original(path, *args, **kwargs)
                if path in (executable, identity):
                    return types.SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_size=info.st_size)
                return info
            with patch.object(Path, 'lstat', protected), patch.object(guard, 'NativePreviewSession') as session:
                identity.chmod(0o666)
                with self.assertRaisesRegex(RuntimeError, 'права'): guard.check_native_previews(executable, identity)
                identity.chmod(0o644)
                executable.write_bytes(b'tampered')
                with self.assertRaisesRegex(RuntimeError, 'изменено'): guard.check_native_previews(executable, identity)
                data['executable'] = '/tmp/forged.app/Contents/MacOS/Guard'
                identity.write_text(json.dumps(data))
                with self.assertRaisesRegex(RuntimeError, 'путь'): guard.check_native_previews(executable, identity)
                session.assert_not_called()

if __name__ == '__main__': unittest.main()
