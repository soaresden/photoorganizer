"""Portable zip for a computer without Python: python tools/make_zip.py [--ffmpeg FOLDER]

Bundles this Python (Windows, 64 bits), the four dependencies and ffmpeg next to the
app: the user unzips, double-clicks TriPhoto.bat and chooses a photo folder.
Only files tracked by git are taken from the project, so no config, log, tag or
cache of the person building it can leak into the zip.
"""

import argparse
import importlib.metadata
import os
import subprocess
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from triphoto import __version__, core  # noqa: E402

APP = ('TriPhoto.bat', 'TriPhoto.ps1', 'LICENSE', 'requirements.txt', 'triphoto/')
PACKAGES = ('pillow', 'pillow-heif', 'send2trash', 'cryptography', 'cffi', 'pycparser')
PY_FILES = ('python.exe', 'pythonw.exe', 'python3.dll', f'python3{sys.version_info[1]}.dll',
            'vcruntime140.dll', 'vcruntime140_1.dll', 'LICENSE.txt')
SKIP_LIB = {'site-packages', 'test', 'idlelib', 'ensurepip', 'turtledemo', '__pycache__'}


def tree(folder, skip=()):
    for current, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in skip and d != '__pycache__']
        for f in files:
            p = os.path.join(current, f)
            yield p, os.path.relpath(p, folder)


def entries(ffmpeg):
    """(source file, path inside the zip)"""
    tracked = subprocess.run(['git', '-C', ROOT, 'ls-files', '-z', *APP], check=True,
                             capture_output=True, text=True, encoding='utf-8').stdout
    for name in filter(None, tracked.split('\0')):
        yield os.path.join(ROOT, name), name
    for p, rel in tree(os.path.join(ROOT, 'tools', 'portable')):
        yield p, rel

    for name in PY_FILES:
        yield os.path.join(sys.base_prefix, name), f'python/{name}'
    for part, skip in (('DLLs', ()), ('tcl', ()), ('Lib', SKIP_LIB)):
        for p, rel in tree(os.path.join(sys.base_prefix, part), skip):
            yield p, f'python/{part}/{rel}'
    for package in PACKAGES:
        for f in importlib.metadata.distribution(package).files:
            if '..' not in f.parts and '__pycache__' not in f.parts:
                yield str(f.locate()), f'python/Lib/site-packages/{f}'

    if ffmpeg:
        for e in os.scandir(ffmpeg):
            if e.name.lower().endswith(('.exe', '.dll')) and e.name.lower() != 'ffplay.exe':
                yield e.path, f'ffmpeg/{e.name}'


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--ffmpeg', help="dossier de ffmpeg.exe et ffprobe.exe (défaut : celui de TriPhoto)")
    args = parser.parse_args()
    folder = args.ffmpeg
    if not folder:
        exe = core.resolve_ffmpeg(core.load_json(core.CONFIG_FILE, {}).get('ffmpeg_dir'))[0]
        folder = os.path.dirname(exe) if exe else None
    if not folder:
        print("ffmpeg introuvable : le zip n'aura pas d'aperçu des vidéos")

    out = os.path.join(ROOT, 'dist', f'TriPhoto-{__version__}.zip')
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for source, name in entries(folder):
            z.write(source, 'TriPhoto/' + name.replace('\\', '/'))
    print(f'{out} : {os.path.getsize(out) / 1e6:.0f} Mo')


if __name__ == '__main__':
    main()
