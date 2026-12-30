"""Build the Windows x64 executable from the project root."""
from pathlib import Path
import sys

import PyInstaller.__main__
from PySide6.QtGui import QGuiApplication, QIcon

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent


def main():
    if sys.platform != 'win32' or sys.maxsize < 2**32:
        raise SystemExit('请使用 64 位 Windows 和 64 位 Python。')
    app = QGuiApplication([])
    work = PROJECT / 'build' / 'windows'
    work.mkdir(parents=True, exist_ok=True)
    icon = work / 'mydrclient.ico'
    if not QIcon(str(PROJECT / 'mydrclient.svg')).pixmap(256, 256).save(str(icon), 'ICO'):
        raise SystemExit('无法生成 Windows 图标。')
    assets = [(ROOT / name, '.') for name in ('style.qss', 'arrow.svg', 'COPYING')]
    assets.append((PROJECT / 'mydrclient.svg', '.'))
    assets.extend((path, 'icons') for path in sorted((PROJECT / 'icons').glob('mydrclient-tray-*.svg')))
    options = ['--onefile', '--windowed', '--noconfirm', '--name', 'MyDrClient',
               '--icon', str(icon), '--specpath', str(work), '--workpath', str(work),
               '--distpath', str(PROJECT / 'dist' / 'windows')]
    for file, directory in assets:
        options.extend(['--add-data', f'{file}:{directory}'])
    PyInstaller.__main__.run([*options, str(ROOT / 'app.py')])


if __name__ == '__main__':
    main()
