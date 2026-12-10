"""Root-owned limits for temporary social access; user state is display-only."""
import datetime as dt
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from zoneinfo import ZoneInfo

BASE = Path('/Library/PrivilegedHelperTools/focus-open')
USAGE = BASE / 'service-usage.json'
DURATIONS = {'instagram': 120, 'x': 120, 'telegram': 420, 'tiktok': 300}
SERVICE_NAMES = {'instagram': 'Instagram', 'x': 'X', 'telegram': 'Telegram', 'tiktok': 'TikTok'}
PERMANENT_DOMAINS = {
    'vkvideo': ('vkvideo.ru', 'www.vkvideo.ru', 'm.vkvideo.ru', 'api.vkvideo.ru',
                'live.vkvideo.ru', 'api.live.vkvideo.ru', 'video.vk.com',
                'vkvideo.com', 'www.vkvideo.com', 'm.vkvideo.com', 'api.vkvideo.com'),
    'rutube': ('rutube.ru', 'www.rutube.ru', 'm.rutube.ru', 'api.rutube.ru',
               'studio.rutube.ru', 'player.rutube.ru',
               'rutube.sport', 'www.rutube.sport'),
}
X_HOSTS = ('x.com', 'www.x.com', 'm.x.com', 'mobile.x.com', 'api.x.com',
           'twitter.com', 'www.twitter.com', 'm.twitter.com', 'mobile.twitter.com',
           'api.twitter.com', 'tweetdeck.x.com', 'tweetdeck.twitter.com',
           'platform.twitter.com', 'syndication.twitter.com', 'twimg.com',
           'pbs.twimg.com', 'video.twimg.com', 'abs.twimg.com', 'ton.twimg.com',
           'cdn.syndication.twimg.com')
TIKTOK_DOMAINS = ('tiktok.com', 'tiktokv.com', 'tiktokcdn.com', 'tiktokcdn-us.com',
                  'tiktokcdn-eu.com', 'musical.ly', 'byteoversea.com', 'ibytedtos.com', 'ibyteimg.com')
TIKTOK_HOSTS = tuple(dict.fromkeys(('tiktok.com', 'www.tiktok.com', 'm.tiktok.com', 'vm.tiktok.com', 'vt.tiktok.com') +
                                  tuple(host for domain in TIKTOK_DOMAINS for host in (domain, 'www.' + domain))))
TIMEZONE = ZoneInfo('Europe/Moscow')


def read_usage():
    value = json.loads(USAGE.read_text())
    if value.get('schema_version') != 1 or not isinstance(value.get('services'), dict):
        raise RuntimeError('Protected service limits unavailable')
    return value


def day_at(now):
    return dt.datetime.fromtimestamp(now, TIMEZONE).date().isoformat()


def next_access_day(last_day, days=1):
    return (dt.date.fromisoformat(last_day) + dt.timedelta(days=days)).isoformat()


def validate(service, seconds, usage, now):
    if service not in DURATIONS or isinstance(seconds, bool) or not isinstance(seconds, int) or seconds != DURATIONS[service]:
        raise ValueError('Защищённый лимит: Instagram и X 2 минуты, Telegram 7 минут, TikTok 5 минут.')
    previous = usage['services'].get(service, {})
    last_day = previous.get('last_day')
    if not last_day and previous.get('last_started_at') is not None:
        last_day = day_at(float(previous['last_started_at']))
    interval = 2 if service == 'instagram' else 1
    if last_day and day_at(now) < next_access_day(last_day, interval):
        if interval == 2:
            raise RuntimeError('Instagram: попытка доступна раз в два календарных дня. '
                               'Следующая попытка — ' + next_access_day(last_day, interval) + ' с 00:00 по Москве.')
        raise RuntimeError(SERVICE_NAMES[service] + ' уже открывался сегодня; повторный доступ после полуночи по Москве.')


def reserve(service, usage, now):
    value = json.loads(json.dumps(usage))
    value['services'][service] = {'last_started_at': now, 'last_day': day_at(now)}
    return value


def migrate_client_state(state):
    result = {'schema_version': 1, 'services': {}}
    for name in DURATIONS:
        dates = []
        value = state.get('services', {}).get(name, {}).get('last_opened_at')
        if value:
            dates.append(value)
        for entry in state.get('history', []):
            if entry.get('service') == name and entry.get('access_granted', True) and entry.get('opened_at'):
                dates.append(entry['opened_at'])
        parsed = []
        for value in dates:
            try:
                date = dt.datetime.fromisoformat(value)
                if date.tzinfo is None:
                    raise ValueError('Missing timezone in legacy service use')
                parsed.append(date.timestamp())
            except (ValueError, TypeError):
                raise RuntimeError('Cannot safely migrate existing service limits')
        if parsed:
            last = max(parsed)
            result['services'][name] = {'last_started_at': last, 'last_day': day_at(last)}
    return result


def service_for_url(value):
    parsed = urlparse(value)
    host = (parsed.hostname or '').lower().rstrip('.')
    if any(host == d or host.endswith('.' + d) for d in ('rutube.ru', 'rutube.sport')):
        return 'rutube'
    if any(host == d or host.endswith('.' + d) for d in ('vkvideo.ru', 'vkvideo.com', 'video.vk.com')):
        return 'vkvideo'
    if any(host == d or host.endswith('.' + d) for d in ('vk.com', 'vkontakte.ru')):
        # VK also opens videos inside a feed/profile modal via ?z=video… .
        # Keep unrelated messages, profiles and photos outside this rule.
        path = unquote(parsed.path).lower()
        modal = parse_qs(parsed.query).get('z', [])
        if (re.match(r'^/(?:videos?|clips?)(?:[\W\d_]|$)', path) or
                any(re.match(r'^(?:video|clip)(?:[\W\d_]|$)', item.lower()) for item in modal)):
            return 'vkvideo'
    if any(host == d or host.endswith('.' + d) for d in ('instagram.com', 'cdninstagram.com', 'ig.me')):
        return 'instagram'
    if any(host == d or host.endswith('.' + d) for d in ('x.com', 'twitter.com', 'twimg.com')):
        return 'x'
    if any(host == d or host.endswith('.' + d) for d in ('web.telegram.org', 't.me', 'telegram.me')):
        return 'telegram'
    if any(host == d or host.endswith('.' + d) for d in TIKTOK_DOMAINS):
        return 'tiktok'
    return None
