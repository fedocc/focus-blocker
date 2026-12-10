"""Root-owned YouTube policy and browser observer; no browser extension required."""
import json
import contextlib
import signal
import hashlib
import stat
import ctypes
import socket
import uuid
import math
import os
import pwd
import re
import subprocess
import tempfile
import time
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse, unquote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from focus_service_policy import service_for_url, day_at, next_access_day
import focus_series_policy as series
import focus_gui_script as gui_script

BASE = Path('/Library/PrivilegedHelperTools/focus-open')
POLICY = BASE / 'youtube-policy.json'
USAGE = BASE / 'youtube-usage.json'
HEALTH = BASE / 'youtube-guard-health.json'
LAST_EVENT = BASE / 'youtube-last-event.json'
VIDEO_ID = re.compile(r'^[A-Za-z0-9_-]{11}$')
CHANNEL_ID = re.compile(r'^UC[A-Za-z0-9_-]{22}$')
COOLDOWN = 6 * 60 * 60
VIDEO_BUFFER_SECONDS = 120
FEED_SECONDS = 5 * 60
# Keep the legacy feed timestamp so an opening before the upgrade still counts.
BROWSING_USAGE_KEYS = {'feed': 'last_feed_opened_at', 'saved': 'last_saved_opened_at'}
LIBRARY_PAGES = ('/feed/you', '/feed/playlists', '/feed/history')
LIBRARY_PLAYLIST_QUERY = re.compile(r'list=(?:WL|LL|PL[A-Za-z0-9_-]{8,78})')
SCRIPT_TIMEOUT = 5
BROWSERS = {
    'Arc': ('company.thebrowser.Browser', 'id'),
    'Google Chrome': ('com.google.Chrome', 'id'),
    'Google Chrome Canary': ('com.google.Chrome.canary', 'id'),
    'Microsoft Edge': ('com.microsoft.edgemac', 'id'),
    'Brave Browser': ('com.brave.Browser', 'id'),
    'Dia': ('company.thebrowser.dia', 'id'),
    'Safari': ('com.apple.Safari', 'index'),
}
UNSUPPORTED = {'firefox', 'Firefox', 'Tor Browser', 'TorBrowser', 'Chromium', 'Opera', 'Vivaldi', 'Yandex', 'Yandex Browser'}


class ForbiddenNavigation(RuntimeError):
    def __init__(self, targets):
        super().__init__('Переход на запрещённое видео завершил доступ к YouTube. Вернуться: youtube --course dl')
        self.browsers = sorted({target['application'] for target in targets})
        self.targets = targets


class BrowserReport(list):
    def __init__(self, values=(), errors=None):
        super().__init__(values)
        self.errors = dict(errors or {})


class BrowserObservationError(RuntimeError):
    def __init__(self, errors, report):
        super().__init__('; '.join(name + ': ' + str(error)[:200] for name, error in errors.items()))
        self.browsers = set(errors)
        self.report = report


class BrowserScriptTimeout(RuntimeError):
    pass


class SessionClosed(RuntimeError):
    pass


def atomic_json(path, value, mode=0o600):
    fd, name = tempfile.mkstemp(prefix=path.name + '.', dir=str(path.parent))
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        tmp.chmod(mode)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def validate_approved_videos(videos):
    if not isinstance(videos, list):
        raise RuntimeError('Invalid approved video list')
    for video in videos:
        video_id = video.get('id') if isinstance(video, dict) else None
        if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id):
            raise RuntimeError('Invalid approved video')
        seconds = video.get('duration_seconds')
        if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= 86400):
            raise RuntimeError('Invalid approved video')


def read_policy():
    value = json.loads(POLICY.read_text())
    if value.get('schema_version') != 1 or not isinstance(value.get('playlists'), list):
        raise RuntimeError('Invalid YouTube policy')
    for playlist in value['playlists']:
        if not isinstance(playlist.get('id'), str) or not playlist.get('videos'):
            raise RuntimeError('Invalid approved playlist')
        validate_approved_videos(playlist['videos'])
    validate_approved_videos(value.get('standalone_videos', []))
    channels = value.get('channels', [])
    if not isinstance(channels, list):
        raise RuntimeError('Invalid approved channels')
    for channel in channels:
        channel_id = channel.get('id', '')
        handle = channel.get('handle', '')
        if not isinstance(channel_id, str) or not CHANNEL_ID.fullmatch(channel_id) or not isinstance(handle, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{3,100}', handle):
            raise RuntimeError('Invalid approved channel identity')
        uploads = 'UU' + channel_id[2:]
        if channel.get('uploads_playlist_id') != uploads or not any(p['id'] == uploads and p.get('owner_id') == channel_id and p.get('auto_refresh') is True for p in value['playlists']):
            raise RuntimeError('Approved channel requires its verified uploads playlist')
    return value


def read_usage():
    return json.loads(USAGE.read_text()) if USAGE.exists() else {'last_regular_opened_at': None, 'counts': {}}


def daily_slot_available(usage, key, now):
    last = usage.get(key)
    interval = 2 if key == 'last_regular_opened_at' else 1
    return last is None or day_at(now) >= next_access_day(day_at(float(last)), interval)


def standalone_video_ids(policy):
    return {video['id'] for video in policy.get('standalone_videos', [])}


def study_scope(policy, playlist_id=None):
    playlists = policy['playlists']
    allowed_ids = sorted(standalone_video_ids(policy) | {v['id'] for p in playlists for v in p['videos']})
    channels = policy.get('channels', [])
    uploads = {c['uploads_playlist_id'] for c in channels}
    paths = []
    for channel in channels:
        for base in ('/channel/' + channel['id'], '/@' + channel['handle'].lower()):
            paths.extend(base + suffix for suffix in ('', '/featured', '/videos', '/streams', '/shorts', '/playlists'))
    if not playlists:
        return {'mode': 'playlist', 'allowed_ids': allowed_ids, 'playlist_ids': [], 'seconds': None, 'persistent_study': True}
    return {'mode': 'playlist', 'playlist_id': playlist_id or playlists[0]['id'],
            'playlist_ids': [p['id'] for p in playlists],
            'channel_ids': [c['id'] for c in channels], 'channel_paths': paths,
            'channel_video_ids': sorted({v['id'] for p in playlists if p['id'] in uploads for v in p['videos']}),
            'allowed_ids': allowed_ids,
            'seconds': None, 'persistent_study': True}


def _search_video_seconds(video_id, html):
    """Accept only YouTube's timed video renderer for the exact requested ID."""
    durations = set()

    def visit(value):
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            renderer = value.get('videoRenderer')
            if isinstance(renderer, dict) and renderer.get('videoId') == video_id:
                endpoint = renderer.get('navigationEndpoint', {}).get('watchEndpoint', {})
                length = renderer.get('lengthText', {})
                text = length.get('simpleText') if isinstance(length, dict) else None
                if text is None and isinstance(length, dict):
                    runs = length.get('runs', [])
                    if isinstance(runs, list) and all(isinstance(r, dict) and isinstance(r.get('text'), str) for r in runs):
                        text = ''.join(r['text'] for r in runs)
                if endpoint.get('videoId') == video_id and isinstance(text, str) and re.fullmatch(r'[0-9]{1,3}:[0-5][0-9](?::[0-5][0-9])?', text):
                    seconds = 0
                    for part in text.split(':'):
                        seconds = seconds * 60 + int(part)
                    if 1 <= seconds <= 86400:
                        durations.add(seconds)
            for item in value.values():
                if isinstance(item, (dict, list)):
                    visit(item)

    for match in re.finditer(r'(?:var\s+)?ytInitialData\s*=\s*', html):
        try:
            data, _ = json.JSONDecoder().raw_decode(html[match.end():])
            contents = data.get('contents', {}).get('twoColumnSearchResultsRenderer', {})
            visit(contents.get('primaryContents', {}))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return next(iter(durations)) if len(durations) == 1 else None


def verified_video_seconds(video_id, fetch=None, search_fetch=None):
    """Read public watch/search metadata, never cookies or playback streams."""
    if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id):
        return None
    class NoRedirects(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            raise ValueError('Unexpected video metadata redirect')
    def public_page(path):
        opener = build_opener(ProxyHandler({}), NoRedirects())
        url = 'https://www.youtube.com' + path
        request = Request(url, headers={'User-Agent': 'Mozilla/5.0',
                          'Accept-Encoding': 'identity', 'Accept-Language': 'en-US'})
        maximum = 8 * 1024 * 1024
        with opener.open(request, timeout=5) as response:
            raw = response.read(maximum + 1)
        if len(raw) > maximum:
            raise ValueError('Video metadata exceeded size limit')
        return raw.decode('utf-8')
    try:
        html = fetch() if fetch is not None else public_page('/watch?v=' + video_id + '&hl=en')
        for match in re.finditer(r'(?:var\s+)?ytInitialPlayerResponse\s*=\s*', html):
            try:
                player, _ = json.JSONDecoder().raw_decode(html[match.end():])
                details = player['videoDetails']
                seconds = details.get('lengthSeconds')
                if (player.get('playabilityStatus', {}).get('status') != 'OK' or
                        details.get('videoId') != video_id or not isinstance(seconds, str) or
                        not re.fullmatch(r'[0-9]{1,6}', seconds) or not 1 <= int(seconds) <= 86400):
                    continue
                return min(int(seconds) + VIDEO_BUFFER_SECONDS, COOLDOWN)
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    except (OSError, ValueError, TypeError, TimeoutError):
        pass
    # Watch pages can require a bot sign-in while public search still carries
    # independently verified ID/duration pairs. Injected watch-only tests never
    # perform an unexpected network call; production uses at most two pages.
    if search_fetch is not None or fetch is None:
        try:
            html = search_fetch() if search_fetch is not None else public_page('/results?search_query=' + video_id + '&hl=en')
            seconds = _search_video_seconds(video_id, html)
            if seconds is not None:
                return min(seconds + VIDEO_BUFFER_SECONDS, COOLDOWN)
        except (OSError, ValueError, TypeError, TimeoutError):
            pass
    return None


def make_scope(request, policy, usage, now, *, verified_seconds=None):
    if not isinstance(request, dict):
        raise ValueError('YouTube requires a specific video or an approved playlist')
    browsing = next((mode for mode in BROWSING_USAGE_KEYS if mode in request), None)
    if browsing:
        if set(request) != {browsing} or request[browsing] is not True:
            raise ValueError('Для ленты и списков YouTube действует фиксированный доступ на 5 минут.')
        if not daily_slot_available(usage, BROWSING_USAGE_KEYS[browsing], now):
            pages = 'ленту' if browsing == 'feed' else 'сохранённое и историю'
            raise RuntimeError(f'Пять минут на {pages} YouTube уже использованы. Следующий доступ — после полуночи по Москве.')
        study = study_scope(policy)
        return {'mode': browsing, 'allowed_ids': [], 'seconds': FEED_SECONDS,
                'study_ids': study['allowed_ids'], 'playlist_ids': study['playlist_ids'],
                'channel_ids': study.get('channel_ids', []), 'channel_paths': study.get('channel_paths', []),
                'channel_video_ids': study.get('channel_video_ids', [])}
    playlist_id = request.get('playlist_id')
    video_id = request.get('video_id')
    channel_id = request.get('channel_id')
    if channel_id is not None:
        if not isinstance(channel_id, str) or not CHANNEL_ID.fullmatch(channel_id):
            raise ValueError('Invalid YouTube channel ID')
        if video_id is not None or playlist_id:
            raise ValueError('Choose a channel, a playlist or a video, not a combination')
        if channel_id not in {c['id'] for c in policy.get('channels', [])}:
            raise ValueError('This channel is not approved')
        return study_scope(policy)
    if video_id is not None and not isinstance(video_id, str):
        raise ValueError('Invalid YouTube video ID')
    if video_id is not None and not VIDEO_ID.fullmatch(video_id):
        raise ValueError('Invalid YouTube video ID')
    if playlist_id and video_id:
        raise ValueError('Choose a playlist or a video, not both')
    approved = None
    for playlist in policy['playlists']:
        if playlist_id == playlist['id'] or (video_id and video_id in {v['id'] for v in playlist['videos']}):
            approved = playlist
            break
    if approved:
        return study_scope(policy, approved['id'])
    if playlist_id:
        raise ValueError('This playlist is not approved')
    if not video_id:
        raise ValueError('YouTube requires a specific video ID')
    if video_id in standalone_video_ids(policy):
        return study_scope(policy)
    if not daily_slot_available(usage, 'last_regular_opened_at', now):
        raise RuntimeError('YouTube: попытка открыть обычное видео доступна раз в два календарных дня. '
                           'Следующая попытка — ' + next_access_day(day_at(float(usage['last_regular_opened_at'])), 2) + ' с 00:00 по Москве.')
    if int(usage.get('counts', {}).get(video_id, 0)) >= 2:
        raise RuntimeError('Эта ссылка уже использована 2 раза. Повторный доступ закрыт.')
    # Refuse before reserving the daily slot rather than silently replacing an
    # unknown duration with a short session. Only root-fetched metadata counts;
    # duration fields in the caller's request cannot authorize any access.
    if type(verified_seconds) is not int or not 1 <= verified_seconds <= COOLDOWN:
        raise RuntimeError('Не удалось подтвердить длительность видео на YouTube. '
                           'Сеанс не запущен, попытка не использована. Повтори команду позже.')
    limit = verified_seconds
    seconds = request.get('seconds', limit)
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not 1 <= seconds <= COOLDOWN:
        raise ValueError('Invalid YouTube session duration')
    seconds = min(seconds, limit)
    study = study_scope(policy)
    return {'mode': 'video', 'allowed_ids': [video_id], 'seconds': seconds,
            'study_ids': study['allowed_ids'], 'playlist_ids': study['playlist_ids'],
            'channel_ids': study.get('channel_ids', []), 'channel_paths': study.get('channel_paths', []),
            'channel_video_ids': study.get('channel_video_ids', [])}


# Google video viewers embed YouTube without changing the top-level hostname.
# They are never a grant surface: URL fragments can be changed independently
# of an already-loaded player, so an apparent approved `vid` is not trusted.
GOOGLE_HOST = re.compile(r'^(?:[a-z0-9-]+\.)*google\.(?:[a-z]{2,3}|(?:co|com)\.[a-z]{2})$')


def is_video_preview_url(value):
    parsed = urlparse(value)
    host = (parsed.hostname or '').lower().rstrip('.')
    if not GOOGLE_HOST.fullmatch(host):
        return False
    params = parse_qs(parsed.query, keep_blank_values=True)
    fragment = parse_qs(unquote(parsed.fragment), keep_blank_values=True)
    if any(v in ('ive', 'v') for v in fragment.get('fpstate', [])) or 'vld' in fragment:
        return True
    if parsed.path.rstrip('/') in ('/videohp', '/video', '/videos'):
        return True
    return (parsed.path.rstrip('/') == '/search' and
            (any(v in ('vid', 'vids', '7') for v in params.get('tbm', []) + params.get('udm', []))
             or 'vld' in params or any(v in ('ive', 'v') for v in params.get('fpstate', []))))


def is_youtube_surface(value):
    return is_youtube_url(value) or is_video_preview_url(value)


def is_youtube_url(value):
    host = (urlparse(value).hostname or '').lower().rstrip('.')
    return any(host == domain or host.endswith('.' + domain) for domain in ('youtube.com', 'youtu.be', 'youtube-nocookie.com'))


def temporary_full_access_active(scope):
    # Only an administrator may place this window in the protected lease.
    # make_scope never copies it from an ordinary terminal request.
    window = scope.get('temporary_full_access')
    fields = ('started_at', 'deadline', 'started_monotonic', 'deadline_monotonic')
    if scope.get('mode') != 'video' or not isinstance(window, dict):
        return False
    seconds = window.get('seconds')
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not 1 <= seconds <= COOLDOWN:
        return False
    if any(isinstance(window.get(k), bool) or not isinstance(window.get(k), (int, float)) or
           not math.isfinite(window[k]) for k in fields):
        return False
    if (abs(window['deadline'] - window['started_at'] - seconds) > .01 or
            abs(window['deadline_monotonic'] - window['started_monotonic'] - seconds) > .01):
        return False
    now, mono = time.time(), time.clock_gettime(time.CLOCK_MONOTONIC)
    return (window['started_at'] <= now < window['deadline'] and
            window['started_monotonic'] <= mono < window['deadline_monotonic'])


def url_allowed(scope, value):
    parsed = urlparse(value)
    host = (parsed.hostname or '').lower().rstrip('.')
    if is_video_preview_url(value):
        return False
    if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password or parsed.port:
        return False
    # An embedded player can change its playing video without updating the
    # document URL. Approved lectures use canonical watch/playlist pages.
    if is_youtube_url(value) and parsed.path.rstrip('/').startswith('/embed'):
        return False
    if is_youtube_url(value) and temporary_full_access_active(scope):
        return True
    if scope['mode'] in BROWSING_USAGE_KEYS and parsed.scheme == 'https' and parsed.netloc.lower() in ('youtube.com', 'www.youtube.com'):
        if not parsed.params and not parsed.fragment:
            if scope['mode'] == 'feed' and parsed.path in ('', '/') and not parsed.query:
                return True
            if scope['mode'] == 'saved':
                if parsed.path in LIBRARY_PAGES and not parsed.query:
                    return True
                if parsed.path == '/playlist' and LIBRARY_PLAYLIST_QUERY.fullmatch(parsed.query):
                    return True
    params = parse_qs(parsed.query)
    if host in ('youtube.com', 'www.youtube.com', 'm.youtube.com'):
        path = parsed.path.rstrip('/')
        if path.startswith('/@'):
            path = path.lower()
        if path in set(scope.get('channel_paths', [])):
            return True
    if host in ('youtube.com', 'www.youtube.com', 'm.youtube.com') and parsed.path == '/playlist':
        ids = params.get('list', [])
        approved = set(scope.get('playlist_ids', []))
        if scope['mode'] == 'playlist' and scope.get('playlist_id'):
            approved.add(scope['playlist_id'])
        return len(ids) == 1 and ids[0] in approved
    if host == 'youtu.be':
        video_id = parsed.path.strip('/')
    elif host in ('youtube.com', 'www.youtube.com', 'm.youtube.com') and parsed.path == '/watch':
        values = params.get('v', [])
        if len(set(values)) != 1 or not values:
            return False
        video_id = values[0]
    elif host in ('youtube.com', 'www.youtube.com', 'm.youtube.com') and parsed.path.startswith('/shorts/'):
        video_id = parsed.path[len('/shorts/'):].strip('/')
        return bool(VIDEO_ID.fullmatch(video_id)) and video_id in set(scope.get('channel_video_ids', []))
    elif host in ('youtube.com', 'www.youtube.com', 'youtube-nocookie.com', 'www.youtube-nocookie.com') and parsed.path.startswith('/embed/'):
        video_id = parsed.path[len('/embed/'):].strip('/')
    else:
        return False
    return bool(VIDEO_ID.fullmatch(video_id)) and video_id in set(scope['allowed_ids']) | set(scope.get('study_ids', []))


def username():
    return json.loads((BASE / 'config.json').read_text())['username']


def browser_processes():
    uid = pwd.getpwnam(username()).pw_uid
    result = subprocess.run(['/bin/ps', '-axo', 'uid=,comm='], capture_output=True, text=True, timeout=3, check=True)
    found = set()
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0] == str(uid):
            name = Path(parts[1]).name
            if name in BROWSERS or name in UNSUPPORTED:
                found.add(name)
    return found


_USER_SCRIPT_SESSIONS = {}
_USER_SCRIPT_SESSION_LOCK = threading.Lock()


def user_script(script):
    guard_browser_surfaces()
    owner = username()
    uid = pwd.getpwnam(owner).pw_uid
    key = (owner, uid)
    with _USER_SCRIPT_SESSION_LOCK:
        session = _USER_SCRIPT_SESSIONS.get(key)
        if session is None:
            prefix = ['/bin/launchctl', 'asuser', str(uid), '/usr/bin/sudo', '-n', '-u', owner]
            session = _USER_SCRIPT_SESSIONS[key] = gui_script.ScriptSession(gui_script.worker_command(prefix))
    try:
        return session.run(script, timeout=SCRIPT_TIMEOUT)
    except gui_script.ScriptTimeout:
        # A native menu can stall Apple Events. Dismiss that menu before the
        # bounded retry, rather than immediately reaching the browser reset.
        guard_browser_surfaces(recover_menus=True)
        raise BrowserScriptTimeout('Браузер не ответил за ' + str(SCRIPT_TIMEOUT) + ' секунд') from None



# Only the dedicated native helper receives Accessibility permission. It reads
# window IDs and close controls, never page text, credentials or browser DOM.
def guard_arc_previews():
    if not (BASE / 'arc-preview-guard-required').exists():
        return
    executable = Path('/Applications/Focus Preview Guard.app/Contents/MacOS/FocusWindowGuard')
    identity_path = BASE / 'arc-peek-guard-identity.json'
    check_native_previews(executable, identity_path)
    if (BASE / 'series-schedule-enabled').exists():
        check_native_previews(Path('/Applications/Focus Series Guard.app/Contents/MacOS/FocusWindowGuard'),
                              BASE / 'series-window-guard-identity.json')


@contextlib.contextmanager
def preview_launcher(command):
    # The signed app waits for our socket acknowledgement. Waiting for open
    # first can deadlock that handshake while LaunchServices waits for the app.
    launcher = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    try:
        yield
    finally:
        try:
            launcher.wait(timeout=.25)
        except subprocess.TimeoutExpired:
            # Only our fresh launchctl/sudo/open process group is retired.
            # LaunchServices launches the signed app in its own GUI session.
            try: os.killpg(launcher.pid, signal.SIGTERM)
            except ProcessLookupError: pass
            try: launcher.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                try: os.killpg(launcher.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                launcher.wait(timeout=.5)


# Optional side-by-side upgrade paths let the owner approve the new signed
# workers before the running protection is switched over.
NATIVE_WORKER_PATHS = {
    '/Applications/Focus Preview Guard.app/Contents/MacOS/FocusWindowGuard':
        '/Applications/Focus Preview Worker.app/Contents/MacOS/FocusWindowGuard',
    '/Applications/Focus Series Guard.app/Contents/MacOS/FocusWindowGuard':
        '/Applications/Focus Series Worker.app/Contents/MacOS/FocusWindowGuard',
    '/Applications/Focus Browser Guard.app/Contents/MacOS/FocusBrowserGuard':
        '/Applications/Focus Browser Worker.app/Contents/MacOS/FocusBrowserGuard',
}
_NATIVE_PREVIEW_SESSIONS = {}


def native_peer_matches(pid, executable, cdhash):
    library = ctypes.CDLL('/usr/lib/libproc.dylib')
    library.proc_pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    library.proc_pidpath.restype = ctypes.c_int
    code_library = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
    code_library.csops.argtypes = (ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t)
    code_library.csops.restype = ctypes.c_int
    path_buffer = ctypes.create_string_buffer(4096)
    code_hash = ctypes.create_string_buffer(20)
    return (library.proc_pidpath(pid, path_buffer, len(path_buffer)) > 0 and
            Path(os.fsdecode(path_buffer.value)) == executable and
            code_library.csops(pid, 5, code_hash, 20) == 0 and code_hash.raw.hex() == cdhash)


class NativePreviewSession:
    """Keep the signed helper alive; never reuse the result of an inspection."""
    def __init__(self, executable, cdhash, owner, uid):
        self.executable, self.cdhash, self.owner, self.uid = executable, cdhash, owner, uid
        self.connection = None
        self.pid = None
        self.last_start = -math.inf
        self.lock = threading.Lock()

    def close(self):
        if self.connection is not None:
            # EOF retires only this worker, without killing apps or the daemon.
            try: self.connection.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            self.connection.close()
        self.connection, self.pid = None, None

    def exchange(self, request=b'1'):
        if request not in (b'1', b'2'):
            raise ValueError('Invalid native inspection request')
        try:
            if not native_peer_matches(self.pid, self.executable, self.cdhash):
                raise RuntimeError('Focus Window Guard: ответ не подтверждён')
            self.connection.settimeout(SCRIPT_TIMEOUT)
            self.connection.sendall(request)
            data = b''
            while b'\n' not in data and len(data) < 4096:
                chunk = self.connection.recv(4096 - len(data))
                if not chunk: raise RuntimeError('Focus Window Guard: соединение закрыто')
                data += chunk
            if not data.endswith(b'\n') or data.count(b'\n') != 1:
                raise RuntimeError('Focus Window Guard: некорректный ответ')
            value = json.loads(data)
            if (not isinstance(value, dict) or value.get('schema') != 2 or
                    value.get('kind') != 'inspection' or not isinstance(value.get('ok'), bool)):
                raise RuntimeError('Focus Window Guard: некорректный ответ')
            return value
        except (OSError, ValueError, RuntimeError) as error:
            self.close()
            raise RuntimeError('Focus Window Guard: проверка не выполнена') from error

    def start_and_inspect(self, request=b'1'):
        now = time.monotonic()
        if now - self.last_start < SCRIPT_TIMEOUT:
            raise RuntimeError('Focus Window Guard: ожидание повторного запуска; проверка не выполнена')
        self.last_start = now
        with tempfile.TemporaryDirectory(prefix='focus-arc-', dir='/private/tmp') as directory:
            os.chmod(directory, 0o711)
            endpoint = str(Path(directory) / 'result.sock')
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(endpoint)
                os.chmod(endpoint, 0o622)
                server.listen(4)
                deadline = time.monotonic() + SCRIPT_TIMEOUT
                command = ['/bin/launchctl', 'asuser', str(self.uid), '/usr/bin/sudo', '-n', '-u', self.owner,
                           '/usr/bin/open', '-g', '-n', str(self.executable.parents[2]),
                           '--args', '--serve-socket', endpoint]
                with preview_launcher(command):
                    while True:
                        server.settimeout(max(.01, deadline - time.monotonic()))
                        try: connection, _ = server.accept()
                        except socket.timeout:
                            raise RuntimeError('Focus Window Guard не ответил; проверка не выполнена') from None
                        try:
                            pid = connection.getsockopt(0, 2)  # SOL_LOCAL / LOCAL_PEERPID (kernel).
                            if native_peer_matches(pid, self.executable, self.cdhash):
                                self.connection, self.pid = connection, pid
                                break
                        except BaseException:
                            connection.close()
                            raise
                        connection.close()
                        if time.monotonic() >= deadline:
                            raise RuntimeError('Focus Window Guard: ответ не подтверждён')
                    return self.exchange(request)

    def inspect(self, request=b'1'):
        with self.lock:
            value = self.exchange(request) if self.connection is not None else self.start_and_inspect(request)
            # A denied inspection keeps the process alive and remains a denial.
            # Missing Accessibility permission must not cause a relaunch loop.
            if value['ok'] is not True:
                raise RuntimeError('Focus Window Guard: ' + str(value.get('error', 'проверка не пройдена'))[:200])
            return value


def check_native_previews(executable, identity_path, request=b'1'):
    identity_info = identity_path.lstat()
    if (not stat.S_ISREG(identity_info.st_mode) or identity_info.st_uid != 0 or
            identity_info.st_mode & 0o022 or identity_info.st_size > 4096):
        raise RuntimeError('Focus Window Guard: нарушены права защищённого помощника')
    identity = json.loads(identity_path.read_text())
    alternate = identity.get('executable')
    if alternate is not None:
        if alternate not in (str(executable), NATIVE_WORKER_PATHS.get(str(executable))):
            raise RuntimeError('Focus Window Guard: неожиданный путь помощника')
        executable = Path(alternate)
    executable_info = executable.lstat()
    if (not stat.S_ISREG(executable_info.st_mode) or executable_info.st_uid != 0 or executable_info.st_mode & 0o022):
        raise RuntimeError('Focus Window Guard: нарушены права защищённого помощника')
    if (not re.fullmatch(r'[a-f0-9]{40}', identity.get('cdhash', '')) or
            hashlib.sha256(executable.read_bytes()).hexdigest() != identity.get('sha256')):
        raise RuntimeError('Focus Window Guard: приложение изменено')
    owner = username()
    uid = pwd.getpwnam(owner).pw_uid
    key = (str(executable), identity['cdhash'], uid)
    session = _NATIVE_PREVIEW_SESSIONS.get(key)
    if session is None:
        for prior in list(_NATIVE_PREVIEW_SESSIONS):
            if prior[0] == str(executable):
                _NATIVE_PREVIEW_SESSIONS.pop(prior).close()
        session = _NATIVE_PREVIEW_SESSIONS[key] = NativePreviewSession(executable, identity['cdhash'], owner, uid)
    return session.inspect() if request == b'1' else session.inspect(request=request)


def guard_browser_surfaces(recover_menus=False):
    """Independent of leases: 4K's viewer is never a permitted YouTube surface."""
    marker = BASE / 'browser-surfaces-required'
    if os.geteuid() != 0 or not marker.exists():
        return
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError('Нарушены права проверки встроенных браузеров.')
    options = {'request': b'2'} if recover_menus else {}
    result = check_native_previews(
        Path('/Applications/Focus Browser Guard.app/Contents/MacOS/FocusBrowserGuard'),
        BASE / 'browser-surfaces-identity.json', **options)
    if result.get('embedded_blocked', 0) or result.get('embedded_terminated', 0):
        record_event('embedded_blocked', 'YouTube во встроенном браузере 4K закрыт', ['4K Video Downloader+'])


def _dia_document_guard_enabled():
    marker = BASE / 'dia-document-guard-required'
    if os.geteuid() != 0 or not marker.exists():
        return False
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError('Нарушены права проверки текущих страниц Dia.')
    return True


def _dia_document_report():
    try:
        value = check_native_previews(
            Path('/Applications/Focus Dia Guard.app/Contents/MacOS/FocusDiaDocuments'),
            BASE / 'dia-document-guard-identity.json')
    except RuntimeError as error:
        # AX can briefly refuse a busy window while Dia creates or switches a
        # tab. Retry the whole snapshot; never reuse an old document result.
        if any(reason in str(error) for reason in (
                'Не удалось прочитать окна Dia', 'Проверка адресов Dia не завершена',
                'Не удалось определить активную панель Dia')):
            raise RuntimeError(str(error) + ' (-1728)') from error
        raise
    documents = value.get('documents')
    if not isinstance(documents, list) or len(documents) > 8:
        raise RuntimeError('Некорректная проверка текущих страниц Dia.')
    result = {}
    for item in documents:
        if (not isinstance(item, dict) or set(item) != {'window', 'url'} or
                not isinstance(item['window'], str) or not item['window'] or
                item['window'] in result or not isinstance(item['url'], str) or
                len(item['url']) > 2048 or any(ord(c) < 32 for c in item['url'])):
            raise RuntimeError('Некорректный адрес текущей страницы Dia.')
        result[item['window']] = item['url']
    return result


def _dia_native_url_lines(documents):
    # Native window identity and the actual document URL are the authority.
    # Dia's active-tab object can be invalid for a normal empty/new window.
    rows = ['{' + ', '.join(json.dumps(value) for value in (window, url)) + '}'
            for window, url in sorted(documents.items())]
    return [
        'on focusDiaDocumentMetadata(windowIdentifier)',
        'repeat with entry in {' + ', '.join(rows) + '}',
        'if item 1 of entry is windowIdentifier then return item 2 of entry',
        'end repeat',
        'return missing value',
        'end focusDiaDocumentMetadata',
    ]


def _dia_snapshot_lines(url_filter, native=False):
    # Dia's window.tabs omits pinned/favorite tabs. profile.tabs includes them,
    # Pinned addresses can stay stale; native document records supplement them.
    # Keep bulk reads: one Apple Event per tab exceeds the browser watchdog.
    return [
        'if application "Dia" is running then',
        'tell application "Dia"',
        'set totalTabs to 0',
        'set windowIds to get id of every window',
        'repeat with windowIdRef in windowIds',
        'set windowId to windowIdRef as text',
        'set profileNames to get name of every profile of window id windowId',
        'set profileTabIds to {}',
        'repeat with profileIndex from 1 to count profileNames',
        'set end of profileTabIds to (get id of every tab of profile profileIndex of window id windowId)',
        'end repeat',
        'repeat with profileIndex from 1 to count profileNames',
        'set tabIds to item profileIndex of profileTabIds',
        'set tabUrls to get URL of every tab of profile profileIndex of window id windowId',
        'set checkedTabIds to get id of every tab of profile profileIndex of window id windowId',
        'if tabIds is not checkedTabIds or (count tabIds) is not (count tabUrls) then error "Dia tabs changed during inspection" number -1728',
        'set totalTabs to totalTabs + (count tabIds)',
        'repeat with tabIndex from 1 to count tabIds',
        'set tabId to item tabIndex of tabIds as text',
        'set tabUrl to item tabIndex of tabUrls as text',
        url_filter,
        'set reportText to reportText & "T" & sep & "Dia" & sep & windowId & sep & tabId & sep & tabUrl & linefeed',
        'end if',
        'end repeat',
        'end repeat',
        'if profileNames is not (get name of every profile of window id windowId) then error "Dia profiles changed during inspection" number -1728',
        'repeat with profileIndex from 1 to count profileNames',
        'if (item profileIndex of profileTabIds) is not (get id of every tab of profile profileIndex of window id windowId) then error "Dia profile tabs changed during inspection" number -1728',
        'end repeat',
        *([
        'set tabUrl to my focusDiaDocumentMetadata(windowId)',
        # AX can expose fewer windows on the current macOS Space than Dia's
        # scripting API. Keep the full scripted inventory for those windows;
        # supplement it with every actual document the native helper reports.
        'if tabUrl is not missing value then',
        # Only YouTube surfaces use the supplementary native document record.
        # Closing verifies the same native window and actual URL again.
        'if tabUrl contains "youtube.com" or tabUrl contains "youtube-nocookie.com" or tabUrl contains "youtu.be" or tabUrl contains "google." then',
        'set reportText to reportText & "D" & sep & "Dia" & sep & windowId & sep & "native-document" & sep & tabUrl & linefeed',
        'end if',
        'end if',
        ] if native else []),
        'end repeat',
        'set checkedWindowIds to get id of every window',
        'if (count windowIds) is not (count checkedWindowIds) then error "Dia windows changed during inspection" number -1728',
        'repeat with windowIdRef in windowIds',
        'if checkedWindowIds does not contain (contents of windowIdRef) then error "Dia windows changed during inspection" number -1728',
        'end repeat',
        'set reportText to reportText & "B" & sep & "Dia" & sep & (totalTabs as text) & linefeed',
        'end tell',
        'end if',
    ]


def _browser_report(strict_unsupported=True, only_browser=None):
    running = browser_processes()
    if only_browser is not None:
        if only_browser not in BROWSERS:
            raise RuntimeError('Invalid observer browser')
        running.intersection_update({only_browser})
    unsupported = running.intersection(UNSUPPORTED)
    if unsupported and strict_unsupported:
        raise RuntimeError('Для защищённой сессии закрой браузер: ' + ', '.join(sorted(unsupported)))
    running.intersection_update(BROWSERS)
    if not running:
        return []
    dia_documents = None
    if 'Dia' in running and _dia_document_guard_enabled():
        dia_documents = _dia_document_report()
    lines = _dia_native_url_lines(dia_documents) if dia_documents is not None else []
    lines.extend(['set reportText to ""', 'set sep to ASCII character 31'])
    url_filter = 'if tabUrl contains "rutube.ru" or tabUrl contains "rutube.sport" or tabUrl contains "vkvideo.ru" or tabUrl contains "vkvideo.com" or tabUrl contains "vk.com" or tabUrl contains "vkontakte.ru" or tabUrl contains "mirabreakingbad.com" or tabUrl contains "plplayer.online" or tabUrl contains "kalarona.org" or tabUrl contains "tiktok" or tabUrl contains "musical.ly" or tabUrl contains "byteoversea.com" or tabUrl contains "ibytedtos.com" or tabUrl contains "ibyteimg.com" or tabUrl contains "youtube.com" or tabUrl contains "youtu.be" or tabUrl contains "youtube-nocookie.com" or tabUrl contains "instagram.com" or tabUrl contains "cdninstagram.com" or tabUrl contains "ig.me" or tabUrl contains "web.telegram.org" or tabUrl contains "t.me" or tabUrl contains "telegram.me" or tabUrl contains "google." or tabUrl contains "x.com" or tabUrl contains "twitter.com" or tabUrl contains "twimg.com" then'
    for name in sorted(running):
        quoted = json.dumps(name)
        kind = BROWSERS[name][1]
        if name == 'Arc':
            guard_arc_previews()
        if name == 'Dia':
            lines.extend(_dia_snapshot_lines(url_filter, native=dia_documents is not None))
            continue
        lines.extend([
            # Check outside `tell`: resolving a target inside a tell block can
            # launch a browser that exited after the process snapshot.
            'if application ' + quoted + ' is running then',
            'tell application ' + quoted,
            'set totalTabs to 0',
            'repeat with w in windows',
            'set windowId to (id of w) as text',
            'set tabIndex to 0',
            'repeat with t in tabs of w',
            'set totalTabs to totalTabs + 1',
            'set tabIndex to tabIndex + 1',
            'set tabUrl to (URL of t) as text',
            'set tabId to ' + ('(id of t) as text' if kind == 'id' else 'tabIndex as text'),
            url_filter,
            'set reportText to reportText & "T" & sep & ' + quoted + ' & sep & windowId & sep & tabId & sep & tabUrl & linefeed',
            'end if',
            'end repeat',
            'end repeat',
            'set reportText to reportText & "B" & sep & ' + quoted + ' & sep & (totalTabs as text) & linefeed',
            'end tell',
            'end if',
        ])
    lines.append('return reportText')
    output = user_script('\n'.join(lines))
    grouped = {}
    for line in output.splitlines():
        if not line:
            continue
        fields = line.split(chr(31), 4)
        if fields[0] == 'B' and len(fields) == 3 and fields[1] in running:
            browser = grouped.setdefault(fields[1], {'name': fields[1], 'kind': BROWSERS[fields[1]][1], 'tabs': []})
            browser['total_tabs'] = int(fields[2])
        elif fields[0] in ('T', 'D') and len(fields) == 5 and fields[1] in running:
            if fields[0] == 'D' and (fields[1] != 'Dia' or dia_documents is None):
                raise RuntimeError('Unverified document observer output')
            if is_controlled_url(fields[4]):
                browser = grouped.setdefault(fields[1], {'name': fields[1], 'kind': BROWSERS[fields[1]][1], 'tabs': []})
                tab = {'window': fields[2], 'tab': fields[3], 'url': fields[4]}
                if fields[0] == 'D':
                    tab['native_document'] = True
                browser['tabs'].append(tab)
        else:
            raise RuntimeError('Invalid browser observer output')
    return list(grouped.values())



def is_controlled_url(value):
    return is_youtube_surface(value) or service_for_url(value) is not None or series.is_surface(value)


def browser_report(strict_unsupported=True, browsers=None, tolerate_errors=False):
    # Also run with no ordinary browser open: this policy protects 4K itself.
    guard_browser_surfaces()
    # Give each browser its own timeout and retry budget. A slow Chrome must
    # not discard a completed Arc snapshot or cancel an authorized social timer.
    running = browser_processes()
    if browsers is not None:
        if not set(browsers).issubset(BROWSERS):
            raise RuntimeError('Invalid observer browser selection')
        running.intersection_update(browsers)
    errors = {}
    if strict_unsupported:
        for name in sorted(running.intersection(UNSUPPORTED)):
            errors[name] = 'Браузер не поддерживает проверку вкладок'
    report = BrowserReport()
    for name in sorted(running.intersection(BROWSERS)):
        for attempt in range(3):
            try:
                report.extend(_browser_report(False, only_browser=name))
                break
            except RuntimeError as error:
                race = any(code in str(error) for code in ('(-1719)', '(-1728)', '(-600)'))
                timeout = isinstance(error, BrowserScriptTimeout)
                retry = (race and attempt < 2) or (timeout and attempt < 1)
                if not retry:
                    errors[name] = str(error)
                    break
                time.sleep(0.15)
    report.errors = errors
    if errors and not tolerate_errors:
        raise BrowserObservationError(errors, report)
    if os.geteuid() == 0:
        # Latest state only, root-readable: useful when a browser's scripting
        # address disagrees with the document that is actually visible.
        atomic_json(BASE / 'dia-observer-latest.json', {
            'checked_at': time.time(), 'running_browsers': sorted(running),
            'errors': errors,
            'dia': [dict(name=b['name'], total_tabs=b.get('total_tabs'),
                         tabs=[t for t in b['tabs'] if is_youtube_url(t['url'])])
                    for b in report if b['name'] == 'Dia']})
    return report


def _close_dia_document(target):
    documents = _dia_document_report()
    if documents.get(target['window']) != target['url']:
        # Every caller re-observes and validates the resulting page. An
        # expired target must not turn a return to a lecture into an observer
        # failure whose cleanup would close the lecture as well.
        return
    nonce = str(uuid.uuid4())
    request = dict(window=target['window'], url=target['url'], nonce=nonce, issued_at=time.time())
    atomic_json(BASE / 'dia-document-close-request.json', request, mode=0o444)
    try:
        result = check_native_previews(
            Path('/Applications/Focus Dia Guard.app/Contents/MacOS/FocusDiaDocuments'),
            BASE / 'dia-document-guard-identity.json', request=b'2')
    except RuntimeError:
        # The native helper also verifies the URL immediately before acting.
        # A navigation in that interval invalidates only this close request.
        if _dia_document_report().get(target['window']) != target['url']:
            return
        raise
    if result.get('closed') is not True or result.get('nonce') != nonce:
        raise RuntimeError('Dia did not confirm closing the observed document')
    for attempt in range(5):
        if _dia_document_report().get(target['window']) != target['url']:
            return
        if attempt < 4:
            time.sleep(.05)
    raise RuntimeError('Dia document remained open after closing')


def _close_tabs(targets, *, require_unchanged=False):
    if not targets:
        return
    lines = []
    for target in reversed(targets):
        # Targets originate in the observer, never in a caller's request.
        if target['application'] not in BROWSERS or not is_controlled_url(target['url']):
            raise RuntimeError('Invalid browser close target')
        quoted_name = json.dumps(target['application'])
        quoted_window = json.dumps(target['window'])
        quoted_tab = json.dumps(target['tab'])
        native_document = target.get('native_document') is True and target['application'] == 'Dia'
        if native_document:
            _close_dia_document(target)
            continue
        # Stable tab IDs identify the denied tab even if its URL changes
        # between observation and closing. Safari only exposes an index.
        check_url = target['kind'] == 'index' or require_unchanged
        url_check = ' and ((URL of t) as text) is ' + json.dumps(target['url']) if check_url else ''
        if require_unchanged:
            lines.append('set targetClosed to false')
        lines.extend([
            'if application ' + quoted_name + ' is running then',
            'tell application ' + quoted_name,
            'repeat with w in windows',
            'if ((id of w) as text) is ' + quoted_window + ' then',
            *(['repeat with p in profiles of w'] if target['application'] == 'Dia' else []),
            'set tabIndex to 0',
            'repeat with t in tabs of ' + ('p' if target['application'] == 'Dia' else 'w'),
            'set tabIndex to tabIndex + 1',
            'set tabId to ' + ('(id of t) as text' if target['kind'] == 'id' else 'tabIndex as text'),
            'if tabId is ' + quoted_tab + url_check + ' then',
            'close t',
            *(['set targetClosed to true'] if require_unchanged else []),
            'exit repeat',
            'end if',
            'end repeat',
            *(['end repeat'] if target['application'] == 'Dia' else []),
            'end if',
            'end repeat',
            'end tell',
            'end if',
        ])
        if require_unchanged:
            lines.append('if not targetClosed then error "Tab changed before it could be closed"')
    if not lines:
        return
    lines.append('return "OK"')
    if user_script('\n'.join(lines)).strip() != 'OK':
        raise RuntimeError('Browser did not confirm closing the forbidden tab')



def close_tabs(targets, *, require_unchanged=False):
    for attempt in range(3):
        try:
            return _close_tabs(targets, require_unchanged=require_unchanged)
        except RuntimeError as error:
            transient = any(code in str(error) for code in ('(-1719)', '(-1728)', '(-600)'))
            timeout = isinstance(error, BrowserScriptTimeout)
            if not ((transient and attempt < 2) or (timeout and attempt < 1)):
                raise
            time.sleep(0.15)

def targets_for(report, predicate):
    targets = []
    for browser in report:
        for tab in browser['tabs']:
            if predicate(tab['url']):
                targets.append(dict(tab, application=browser['name'], kind=browser['kind']))
    return targets


def prepare_session(scope):
    """Discard old/restored forbidden tabs while YouTube is still blocked."""
    report = browser_report()
    forbidden = targets_for(report, lambda value: is_youtube_surface(value) and not url_allowed(scope, value))
    if forbidden:
        close_tabs(forbidden)
        report = browser_report()
        if targets_for(report, lambda value: is_youtube_surface(value) and not url_allowed(scope, value)):
            raise RuntimeError('Не удалось закрыть прежние вкладки YouTube; доступ остаётся закрыт')
    return report


def inspect_session(scope, now):
    report = browser_report()
    forbidden = targets_for(report, lambda value: is_youtube_surface(value) and not url_allowed(scope, value))
    if forbidden:
        # Never reconsider a denial after another poll. Closing one tab while
        # keeping the global hosts lease open lets rapid navigation race us.
        raise ForbiddenNavigation(forbidden)
    any_allowed = any(url_allowed(scope, tab['url']) for browser in report for tab in browser['tabs'])
    if not any_allowed and not scope.get('persistent_study') and now >= scope.get('grace_until', 0):
        raise SessionClosed('Разрешённое видео или плейлист закрыты')
    return report


def close_youtube_tabs():
    report = browser_report()
    close_tabs(targets_for(report, is_youtube_surface))
    if targets_for(browser_report(), is_youtube_surface):
        raise RuntimeError('YouTube tabs are still open')


def force_stop_browsers(names):
    owner = username()
    running = browser_processes()
    if not set(names).issubset(BROWSERS):
        raise RuntimeError('Invalid browser reset target')
    running.intersection_update(names)
    for name in sorted(running):
        subprocess.run(['/usr/bin/killall', '-KILL', '-u', owner, name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    deadline = time.monotonic() + 2
    while browser_processes().intersection(running):
        if time.monotonic() >= deadline:
            raise RuntimeError('Не удалось остановить соединения браузера с YouTube')
        time.sleep(0.1)


def enforce_idle_youtube(scope=None):
    """The permanent whitelist applies even after an ordinary lease ended."""
    if scope is None:
        scope = study_scope(read_policy())
    report = browser_report()
    targets = targets_for(report, lambda value: is_youtube_surface(value) and not url_allowed(scope, value))
    if targets:
        close_tabs(targets)
        report = browser_report()
        if targets_for(report, lambda value: is_youtube_surface(value) and not url_allowed(scope, value)):
            raise RuntimeError('Не удалось закрыть запрещённую вкладку YouTube')
    return report


def refresh_tabs(targets):
    # A lecture may initially encounter blocked DNS. Reload only the exact
    # approved tab observed before activation, never a newly changed URL.
    lines = []
    for target in targets:
        if target['application'] not in BROWSERS or not is_youtube_url(target['url']):
            raise RuntimeError('Invalid YouTube reload target')
        quoted_name = json.dumps(target['application'])
        quoted_window = json.dumps(target['window'])
        quoted_tab = json.dumps(target['tab'])
        quoted_url = json.dumps(target['url'])
        lines.extend([
            'if application ' + quoted_name + ' is running then',
            'tell application ' + quoted_name,
            'repeat with w in windows',
            'if ((id of w) as text) is ' + quoted_window + ' then',
            *(['repeat with p in profiles of w'] if target['application'] == 'Dia' else []),
            'set tabIndex to 0',
            'repeat with t in tabs of ' + ('p' if target['application'] == 'Dia' else 'w'),
            'set tabIndex to tabIndex + 1',
            'set tabId to ' + ('(id of t) as text' if target['kind'] == 'id' else 'tabIndex as text'),
            'if tabId is ' + quoted_tab + ' and ((URL of t) as text) is ' + quoted_url + ' then',
            'reload t' if target['application'] == 'Arc' else 'set URL of t to ' + quoted_url,
            'exit repeat',
            'end if', 'end repeat',
            *(['end repeat'] if target['application'] == 'Dia' else []),
            'end if', 'end repeat', 'end tell', 'end if',
        ])
    if not targets:
        return
    lines.append('return "OK"')
    if user_script('\n'.join(lines)).strip() != 'OK':
        raise RuntimeError('Не удалось обновить разрешённую лекцию')


def record_event(kind, detail, browsers):
    atomic_json(LAST_EVENT, {'at': time.time(), 'kind': kind, 'detail': detail,
                            'browsers': sorted(browsers)}, mode=0o644)


def publish_health(ok, error=''):
    atomic_json(HEALTH, {'checked_at': time.time(), 'ok': bool(ok), 'error': error}, mode=0o644)
