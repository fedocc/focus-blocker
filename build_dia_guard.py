"""Build the native Dia document guard."""
from pathlib import Path
import platform
import plistlib
import subprocess
import sys


def build(destination):
    app = Path(destination)
    if app.exists():
        raise RuntimeError('Choose a new build directory.')
    binary = app / 'Contents/MacOS/FocusDiaDocuments'
    binary.parent.mkdir(parents=True)
    identifier = 'local.focus-open.dia-documents'
    (app / 'Contents/Info.plist').write_bytes(plistlib.dumps({
        'CFBundleIdentifier': identifier, 'CFBundleName': 'Focus Dia Guard',
        'CFBundleExecutable': 'FocusDiaDocuments', 'CFBundlePackageType': 'APPL',
        'CFBundleVersion': '2', 'LSUIElement': True, 'LSMinimumSystemVersion': '13.0',
        'NSAccessibilityUsageDescription': 'Читает адрес страницы Dia и закрывает только запрещённую вкладку по проверенному системному запросу.'}))
    arch = platform.machine()
    if arch not in ('arm64', 'x86_64'):
        raise RuntimeError('Unsupported Mac architecture.')
    subprocess.run(['/usr/bin/xcrun', 'swiftc', '-O', '-target', arch + '-apple-macosx13.0',
                    str(Path(__file__).with_name('focus_dia_documents.swift')), '-o', str(binary)], check=True)
    subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', '--identifier', identifier, str(app)], check=True)
    subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(app)], check=True)
    subprocess.run([str(binary), '--self-test'], check=True)
    return app


if __name__ == '__main__':
    print(build(sys.argv[1]))
