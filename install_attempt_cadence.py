#!/usr/bin/python3 -I
"""Install the owner's narrower attempt cadence without changing reservations."""
import ast
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess
import tempfile
import time

BASE = Path('/Library/PrivilegedHelperTools/focus-open')
SOURCE = Path(__file__).resolve().parent
CODE = ('focus_youtube_guard.py', 'focus_service_policy.py', 'focus_open.py')
DATA = ('study.json', 'lease.json', 'youtube-usage.json', 'service-usage.json',
        'youtube-policy.json', 'no-manual-overrides', 'focus-helper', 'focus_study.py',
        'dia-document-guard-required', 'dia-document-guard-identity.json',
        'browser-surfaces-required', 'browser-surfaces-identity.json')
FUNCTIONS = {
    'focus_youtube_guard.py': {'daily_slot_available', 'make_scope'},
    'focus_service_policy.py': {'next_access_day', 'validate'},
    'focus_open.py': {'attempt_blocked_message', 'require_service_slot',
                      'ensure_cooldown_allows', 'run_service', 'print_status'},
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def trusted(path, directory=False):
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError('Недопустимые права: ' + str(path))
    return info


def idle():
    study = json.loads((BASE / 'study.json').read_text())
    if study.get('schema') != 1 or study.get('session') or (BASE / 'lease.json').exists():
        raise RuntimeError('Дождись завершения учебного блока, перерыва или временного сеанса. Они не прерывались.')
    trusted(BASE / 'no-manual-overrides')


def unrelated_ast(data, name):
    tree = ast.parse(data)
    kept = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS[name]:
            continue
        if name == 'focus_youtube_guard.py' and isinstance(node, ast.ImportFrom) and node.module == 'focus_service_policy':
            node.names = [item for item in node.names if item.name != 'next_access_day']
        if name == 'focus_open.py' and isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'RESTRICTED_ATTEMPT_DAYS' for t in node.targets):
            if ast.literal_eval(node.value) != {'youtube': 2, 'instagram': 2}:
                raise RuntimeError('Недопустимые интервалы.')
            continue
        kept.append(node)
    tree.body = kept
    return ast.dump(tree, include_attributes=False)


def protected_snapshot():
    result = {}
    for name in DATA:
        path = BASE / name
        if path.exists():
            trusted(path)
            result[name] = digest(path.read_bytes())
        else:
            result[name] = None
    return result


def replace(path, data, mode, uid, gid):
    if path.is_symlink():
        raise RuntimeError('Недопустимая ссылка: ' + str(path))
    fd, temporary = tempfile.mkstemp(prefix='.attempt-cadence-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(temporary, uid, gid)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main():
    if os.geteuid() != 0:
        raise RuntimeError('Нужно системное подтверждение macOS.')
    for directory in (BASE, BASE / 'backups'):
        trusted(directory, directory=True)
    trusted(BASE / 'lock')
    manifest_bytes = (SOURCE / 'cadence-manifest.json').read_bytes()
    if digest(manifest_bytes) != globals().get('_MANIFEST_SHA'):
        raise RuntimeError('Проверенный комплект изменён.')
    manifest = json.loads(manifest_bytes)
    owner = pwd.getpwnam(json.loads((BASE / 'config.json').read_text())['username'])
    client = Path(owner.pw_dir) / '.local/bin/focus_open.py'
    if any(p.is_symlink() for p in (client, client.parent, client.parent.parent)):
        raise RuntimeError('Недопустимый путь клиента.')
    targets = {name: client if name == 'focus_open.py' else BASE / name for name in CODE}
    payload = {}
    for name, target in targets.items():
        if name != 'focus_open.py':
            trusted(target)
        elif not stat.S_ISREG(target.lstat().st_mode):
            raise RuntimeError('Недопустимый файл клиента.')
        new = (SOURCE / name).read_bytes()
        compile(new, name, 'exec')
        if digest(new) != manifest['new'][name]:
            raise RuntimeError('Подготовленный код изменён: ' + name)
        old = target.read_bytes()
        if digest(old) not in (manifest['old'][name], manifest['new'][name]) or unrelated_ast(old, name) != unrelated_ast(new, name):
            raise RuntimeError('Компонент изменился параллельно: ' + name)
        payload[name] = new
    with (BASE / 'lock').open('rb') as lock:
        end = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise RuntimeError('Служба занята; установка отменена.')
                time.sleep(.1)
        idle()
        before = protected_snapshot()
        prior = {}
        for name, target in targets.items():
            info = target.lstat()
            old = target.read_bytes()
            if digest(old) not in (manifest['old'][name], manifest['new'][name]):
                raise RuntimeError('Компонент изменился параллельно: ' + name)
            prior[name] = (old, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)
        backup = Path(tempfile.mkdtemp(prefix='attempt-cadence-20261210-', dir=BASE / 'backups'))
        backup.chmod(0o700)
        for name, (old, *_) in prior.items():
            replace(backup / name, old, 0o600, 0, 0)
        replace(backup / 'protected-before.json', json.dumps(before, indent=2).encode(), 0o600, 0, 0)
        try:
            for name, target in targets.items():
                old, mode, uid, gid = prior[name]
                replace(target, payload[name], mode, uid, gid)
            if protected_snapshot() != before:
                raise RuntimeError('Защищённые данные изменились параллельно.')
        except BaseException:
            for name, target in targets.items():
                replace(target, *prior[name])
            raise
        began = time.time()
        subprocess.run(['/bin/launchctl', 'kickstart', '-k', 'system/local.focus-open.timer'], check=True, timeout=10)
    end = time.monotonic() + 35
    while True:
        health = json.loads((BASE / 'youtube-guard-health.json').read_text())
        if health.get('ok') and health.get('checked_at', 0) >= began:
            break
        if time.monotonic() >= end:
            raise RuntimeError('Код установлен; исправность наблюдателя пока не подтверждена.')
        time.sleep(.5)
    after = protected_snapshot()
    # The existing daemon can refresh approved playlist metadata normally.
    if any(after[name] != value for name, value in before.items() if name != 'youtube-policy.json'):
        raise RuntimeError('Защищённые данные изменились после запуска; они не перезаписывались установщиком.')
    report = {'installed': True, 'observer_healthy': True, 'protected_reservations_unchanged': True,
              'youtube_regular_interval_days': 2, 'instagram_interval_days': 2,
              'youtube_feed_and_saved_interval_days': 1, 'lease_granted': False,
              'backup': str(backup), 'new_sha256': manifest['new']}
    replace(backup / 'verification.json', json.dumps(report, indent=2).encode(), 0o600, 0, 0)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
