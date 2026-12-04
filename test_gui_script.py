"""Exercise the real persistent interpreter without opening or changing apps."""
import os
import sys
import time
import unittest
from unittest.mock import patch
import focus_youtube_guard as guard

try:
    import focus_gui_script as gui
except ModuleNotFoundError:
    gui = None


PID_SCRIPT = '''use framework "Foundation"
return (current application's NSProcessInfo's processInfo()'s processIdentifier()) as text'''


@unittest.skipUnless(sys.platform == 'darwin', 'macOS interpreter required')
class GuiScriptTests(unittest.TestCase):
    def session(self, command=None):
        self.assertIsNotNone(gui, 'Persistent GUI interpreter has not been implemented')
        session = gui.ScriptSession(command or gui.worker_command())
        self.addCleanup(session.close)
        return session

    def test_fresh_answers_share_one_process_for_sixty_requests(self):
        session = self.session()
        pids = []
        for number in range(60):
            pids.append(session.run(PID_SCRIPT, timeout=5).strip())
            self.assertEqual(session.run('return "ответ ' + str(number) + '"', timeout=5),
                             'ответ ' + str(number) + '\n')
        self.assertEqual(len(set(pids)), 1)
        self.assertGreater(int(pids[0]), 0)

    def test_applescript_error_preserves_retry_code_and_same_worker_recovers(self):
        session = self.session()
        pid = session.run(PID_SCRIPT, timeout=5)
        with self.assertRaisesRegex(RuntimeError, r'\(-1728\)'):
            session.run('error "test failure" number -1728', timeout=5)
        self.assertEqual(session.run(PID_SCRIPT, timeout=5), pid)

    def test_string_output_matches_osascript_for_unicode_and_line_breaks(self):
        import subprocess
        session = self.session()
        for script in ['return ""', 'return "строка 😀"',
                       'return "one" & linefeed & "two" & return & "three"']:
            with self.subTest(script=script):
                expected = subprocess.run(['/usr/bin/osascript', '-e', script],
                    capture_output=True, text=True, check=True, timeout=5).stdout
                self.assertEqual(session.run(script, timeout=5), expected)

    def test_timeout_reaps_worker_and_cannot_return_previous_success(self):
        session = self.session()
        pid = int(session.run(PID_SCRIPT, timeout=5))
        began = time.monotonic()
        with self.assertRaises(gui.ScriptTimeout):
            session.run('delay 5\nreturn "stale success"', timeout=.15)
        self.assertLess(time.monotonic() - began, 1.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        with self.assertRaisesRegex(RuntimeError, 'restarting'):
            session.run('return "OK"', timeout=5)
        session.last_start -= 5
        self.assertNotEqual(int(session.run(PID_SCRIPT, timeout=5)), pid)

    def test_stale_malformed_and_oversized_replies_fail_closed(self):
        replies = ['{"schema":1,"id":999,"ok":true,"output":"OK\\n"}',
                   '{"schema":1,"id":1,"ok":1,"output":"OK\\n"}',
                   '{"schema":1,"id":1,"ok":true,"output":null}',
                   '{}\n{}', 'not json', 'x' * (4 * 1024 * 1024 + 1)]
        for reply in replies:
            with self.subTest(reply=reply[:60]):
                program = 'import sys;sys.stdin.buffer.readline();sys.stdout.write(' + repr(reply + '\n') + ');sys.stdout.flush()'
                if len(reply) > 4194304:
                    program = 'import sys;sys.stdin.buffer.readline();sys.stdout.write("x"*4194305+"\\n");sys.stdout.flush()'
                session = self.session([sys.executable, '-u', '-c', program])
                with self.assertRaises(RuntimeError):
                    session.run('return "OK"', timeout=5)

    def test_guard_uses_persistent_transport_with_same_user_identity(self):
        session = self.session()
        commands = []
        def create_session(command):
            commands.append(command)
            return session
        with patch.object(guard, '_USER_SCRIPT_SESSIONS', {}, create=True), \
             patch.object(guard, 'username', return_value='test_owner'), \
             patch.object(guard.pwd, 'getpwnam', return_value=type('Owner', (), {'pw_uid': 501})()), \
             patch.object(gui, 'ScriptSession', side_effect=create_session), \
             patch.object(guard.subprocess, 'run', side_effect=AssertionError('One-shot GUI subprocess used')):
            first = guard.user_script(PID_SCRIPT)
            self.assertEqual(guard.user_script(PID_SCRIPT), first)
            self.assertEqual(commands[0][:7], ['/bin/launchctl', 'asuser', '501', '/usr/bin/sudo', '-n', '-u', 'test_owner'])
            with patch.object(session, 'run', side_effect=gui.ScriptTimeout('timed out')):
                with self.assertRaises(guard.BrowserScriptTimeout):
                    guard.user_script('return "OK"')

    def test_close_reaps_worker_even_if_launcher_has_already_exited(self):
        import signal
        program = '''import os,sys,json,time
if os.fork(): sys.exit(0)
request=json.loads(sys.stdin.readline())
print(json.dumps(dict(schema=1,id=request['id'],ok=True,output=str(os.getpid())+'\\n')),flush=True)
sys.stdin.readline()
time.sleep(30)
'''
        session = self.session([sys.executable, '-u', '-c', program])
        pid = int(session.run('return "PID"', timeout=5))
        try:
            session.process.wait(timeout=1)
            session.close()
            deadline = time.monotonic() + .8
            while time.monotonic() < deadline:
                try: os.kill(pid, 0)
                except ProcessLookupError: break
                time.sleep(.02)
            else: self.fail('Worker survived its launcher and the session shutdown')
        finally:
            try: os.kill(pid, signal.SIGKILL)
            except ProcessLookupError: pass

    def test_timeout_terminates_sudo_style_child_in_another_process_group(self):
        import signal
        child = '''import os,sys,json,time
request=json.loads(sys.stdin.readline())
print(json.dumps(dict(schema=1,id=request['id'],ok=True,output=str(os.getpid())+'\\n')),flush=True)
sys.stdin.readline()
time.sleep(30)
'''
        launcher = '''import subprocess,signal,sys
p=subprocess.Popen([sys.executable,'-u','-c',CHILD],start_new_session=True)
def terminate(sig,frame):
    p.send_signal(sig)
    p.wait()
    sys.exit(0)
signal.signal(signal.SIGTERM,terminate)
p.wait()
'''.replace('CHILD', repr(child))
        session = self.session([sys.executable, '-u', '-c', launcher])
        pid = int(session.run('return "PID"', timeout=5))
        try:
            self.assertNotEqual(os.getpgid(pid), os.getpgid(session.process.pid))
            with self.assertRaises(gui.ScriptTimeout):
                session.run('delay 30', timeout=.15)
            with self.assertRaises(ProcessLookupError): os.kill(pid, 0)
        finally:
            try: os.kill(pid, signal.SIGKILL)
            except ProcessLookupError: pass

    def test_real_interpreter_termination_is_confirmed_by_kernel_across_groups(self):
        import contextlib
        import select
        import signal
        launcher = '''import subprocess,signal,sys
p=subprocess.Popen(sys.argv[1:],start_new_session=True)
def terminate(sig,frame):
    p.send_signal(sig)
    p.wait()
    sys.exit(0)
signal.signal(signal.SIGTERM,terminate)
p.wait()
'''
        session = self.session([sys.executable, '-u', '-c', launcher] + gui.worker_command())
        pid = int(session.run(PID_SCRIPT, timeout=5))
        try:
            self.assertNotEqual(os.getpgid(pid), os.getpgid(session.process.pid))
            with contextlib.closing(select.kqueue()) as queue:
                queue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT)], 0, 0)
                with self.assertRaises(gui.ScriptTimeout): session.run('delay 10', timeout=.15)
                events = queue.control(None, 1, 1)
                self.assertTrue(any(e.ident == pid and e.fflags & select.KQ_NOTE_EXIT for e in events))
        finally:
            try: os.kill(pid, signal.SIGKILL)
            except ProcessLookupError: pass


if __name__ == '__main__':
    unittest.main()
