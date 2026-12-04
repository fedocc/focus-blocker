"""Private, bounded pipes to one reusable AppleScript interpreter.

Only the supervising process can submit scripts. The worker has the same
osascript identity and user as before; no socket, permissions or policy API.
Every request compiles and executes the original script afresh.
"""
import atexit
import json
import math
import os
import select
import signal
import subprocess
import threading
import time


MAX_BYTES = 4 * 1024 * 1024
RESTART_INTERVAL = 5

WORKER_SOURCE = r'''
use framework "Foundation"
use scripting additions

on executeRequest(request)
    set reply to current application's NSMutableDictionary's dictionary()
    reply's setObject:1 forKey:"schema"
    reply's setObject:(request's objectForKey:"id") forKey:"id"
    try
        set resultText to run script ((request's objectForKey:"script") as text)
        if class of resultText is not text then error "AppleScript returned no text"
        reply's setObject:(current application's NSNumber's numberWithBool:true) forKey:"ok"
        reply's setObject:(resultText & linefeed) forKey:"output"
    on error errorMessage number errorNumber
        if length of errorMessage > 400 then set errorMessage to text 1 thru 400 of errorMessage
        reply's setObject:(current application's NSNumber's numberWithBool:false) forKey:"ok"
        reply's setObject:(errorMessage & " (" & errorNumber & ")") forKey:"error"
    end try
    return reply
end executeRequest

on run
    set inputHandle to current application's NSFileHandle's fileHandleWithStandardInput()
    set outputHandle to current application's NSFileHandle's fileHandleWithStandardOutput()
    set pending to ""
    repeat
        set inputData to inputHandle's availableData()
        if (inputData's |length|() as integer) = 0 then return
        -- The supervisor sends ASCII JSON: UTF-8 characters cannot straddle reads.
        set chunk to current application's NSString's alloc()'s initWithData:inputData encoding:(current application's NSUTF8StringEncoding)
        set pending to pending & (chunk as text)
        if length of pending > 4194304 then error "Oversized request"
        repeat
            set endPosition to offset of linefeed in pending
            if endPosition = 0 then exit repeat
            set requestText to text 1 thru (endPosition - 1) of pending
            if endPosition = length of pending then
                set pending to ""
            else
                set pending to text (endPosition + 1) thru -1 of pending
            end if
            set requestData to (current application's NSString's stringWithString:requestText)'s dataUsingEncoding:(current application's NSUTF8StringEncoding)
            set request to current application's NSJSONSerialization's JSONObjectWithData:requestData options:0 |error|:(missing value)
            if request is missing value then error "Invalid request"
            if (request's objectForKey:"schema") as integer is not 1 then error "Invalid schema"
            set reply to my executeRequest(request)
            set replyData to current application's NSJSONSerialization's dataWithJSONObject:reply options:0 |error|:(missing value)
            if replyData is missing value then error "Invalid response"
            outputHandle's writeData:replyData
            outputHandle's writeData:((current application's NSString's stringWithString:linefeed)'s dataUsingEncoding:(current application's NSUTF8StringEncoding))
        end repeat
    end repeat
end run
'''



def worker_command(prefix=()):
    return list(prefix) + ['/usr/bin/osascript', '-l', 'AppleScript', '-e', WORKER_SOURCE]


class ScriptTimeout(RuntimeError):
    pass


class ScriptSession:
    def __init__(self, command):
        self.command = list(command)
        self.process = None
        self.last_start = -math.inf
        self.sequence = 0
        self.lock = threading.Lock()
        atexit.register(self.close)

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        # sudo may put the interpreter in another session/process group. Let
        # sudo relay SIGTERM and reap its command before retiring the launcher:
        # SIGKILL would kill sudo before it could forward the signal.
        try:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try: os.killpg(process.pid, sig)
                except (ProcessLookupError, PermissionError): pass
                try:
                    process.wait(timeout=.5)
                    break
                except subprocess.TimeoutExpired:
                    if sig == signal.SIGKILL: raise
        finally:
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()

    def _start(self):
        if time.monotonic() - self.last_start < RESTART_INTERVAL:
            raise RuntimeError('GUI interpreter is restarting; inspection not completed')
        self.last_start = time.monotonic()
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True, bufsize=0)
        os.set_blocking(self.process.stdin.fileno(), False)
        os.set_blocking(self.process.stdout.fileno(), False)

    def _ready(self, stream, deadline, writing=False):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ScriptTimeout('GUI request timed out')
        readable, writable, _ = select.select([] if writing else [stream],
                                             [stream] if writing else [], [], remaining)
        if not (writable if writing else readable):
            raise ScriptTimeout('GUI request timed out')

    def run(self, script, *, timeout):
        with self.lock:
            deadline = time.monotonic() + timeout
            self.sequence += 1
            payload = (json.dumps({'schema': 1, 'id': self.sequence, 'script': script},
                                  ensure_ascii=True) + '\n').encode('ascii')
            if len(payload) > MAX_BYTES:
                raise RuntimeError('GUI request too large')
            try:
                if self.process is None:
                    self._start()
                sent = 0
                while sent < len(payload):
                    self._ready(self.process.stdin, deadline, writing=True)
                    sent += os.write(self.process.stdin.fileno(), payload[sent:])
                data = bytearray()
                while b'\n' not in data and len(data) <= MAX_BYTES:
                    self._ready(self.process.stdout, deadline)
                    chunk = os.read(self.process.stdout.fileno(), min(65536, MAX_BYTES + 1 - len(data)))
                    if not chunk:
                        raise RuntimeError('GUI interpreter closed the connection')
                    data.extend(chunk)
                if len(data) > MAX_BYTES or not data.endswith(b'\n') or data.count(b'\n') != 1:
                    raise ValueError('Invalid GUI response framing')
                reply = json.loads(data)
                if (not isinstance(reply, dict) or reply.get('schema') != 1
                        or type(reply.get('id')) is not int or reply['id'] != self.sequence
                        or type(reply.get('ok')) is not bool
                        or not isinstance(reply.get('output') if reply['ok'] else reply.get('error'), str)):
                    raise ValueError('Invalid GUI response')
            except ScriptTimeout:
                self.close()
                raise
            except (OSError, ValueError, RuntimeError) as error:
                self.close()
                raise RuntimeError('GUI inspection not completed: ' + str(error)[:200]) from None
            if not reply['ok']:
                # Permission/race errors keep their codes and do not churn workers.
                raise RuntimeError('Нет доступа macOS к вкладкам браузера: ' + reply['error'][:400])
            return reply['output'].replace('\r\n', '\n').replace('\r', '\n')
