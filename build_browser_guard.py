"""Build the native Dia menu / downloader browser guard beside existing helpers."""
from pathlib import Path
import platform
import plistlib
import subprocess
import sys


def build(destination, worker=False):
    app = Path(destination)
    if app.exists():
        raise RuntimeError('Choose a new build directory.')
    binary = app / 'Contents/MacOS/FocusBrowserGuard'
    binary.parent.mkdir(parents=True)
    identifier = 'local.focus-open.browser-worker' if worker else 'local.focus-open.browser-guard'
    (app / 'Contents/Info.plist').write_bytes(plistlib.dumps({
        'CFBundleIdentifier': identifier, 'CFBundleName': 'Focus Browser Worker' if worker else 'Focus Browser Guard',
        'CFBundleExecutable': 'FocusBrowserGuard', 'CFBundlePackageType': 'APPL',
        'CFBundleVersion': '2', 'LSUIElement': True, 'LSMinimumSystemVersion': '13.0',
        'NSAccessibilityUsageDescription': 'Закрывает меню YouTube в Dia и запрещает YouTube во встроенном браузере 4K Downloader.'}))
    arch = platform.machine()
    if arch not in ('arm64', 'x86_64'):
        raise RuntimeError('Unsupported Mac architecture.')
    subprocess.run(['/usr/bin/xcrun', 'swiftc', '-O', '-target', arch + '-apple-macosx13.0',
                    str(Path(__file__).with_name('focus_browser_guard.swift')), '-o', str(binary)], check=True)
    subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', '--identifier', identifier, str(app)], check=True)
    subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(app)], check=True)
    subprocess.run([str(binary), '--self-test'], check=True)
    return app


if __name__ == '__main__':
    print(build(sys.argv[1], worker='--worker' in sys.argv))
