"""Build the plugin wheel with the standard library only (a wheel is a zip with three metadata files).

    python plugin/make_wheel.py        writes plugin/dist/lignd-<version>-py3-none-any.whl

`pip wheel plugin/` gives the same result where setuptools works; this script exists for machines where it does not.
"""
import base64
import hashlib
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def main() -> int:
    if subprocess.run([sys.executable, str(HERE / 'build_engine.py'), '--check']).returncode:
        return 1
    from lignd.core import VERSION
    dist = f'lignd-{VERSION}'
    info = f'{dist}.dist-info'
    files = {str(p.relative_to(HERE)).replace('\\', '/'): p.read_bytes()
             for p in sorted((HERE / 'lignd').rglob('*.py')) if '__pycache__' not in p.parts}
    files[f'{info}/METADATA'] = (
        f'Metadata-Version: 2.1\nName: lignd\nVersion: {VERSION}\n'
        'Summary: Keep a voice agent inside the rules its business approved.\n'
        'Requires-Python: >=3.10\nRequires-Dist: cryptography>=42\nRequires-Dist: tzdata>=2024.1\n'
        'Description-Content-Type: text/markdown\n\n' + (HERE / 'README.md').read_text(encoding='utf-8')).encode()
    files[f'{info}/WHEEL'] = b'Wheel-Version: 1.0\nGenerator: lignd-make-wheel\nRoot-Is-Purelib: true\nTag: py3-none-any\n'
    files[f'{info}/entry_points.txt'] = b'[console_scripts]\nlignd = lignd.cli:main\n'
    files[f'{info}/top_level.txt'] = b'lignd\n'
    record = []
    for name, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()
        record.append(f'{name},sha256={digest},{len(data)}')
    record.append(f'{info}/RECORD,,')
    files[f'{info}/RECORD'] = ('\n'.join(record) + '\n').encode()
    out = HERE / 'dist' / f'{dist}-py3-none-any.whl'
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), data)
    print(f'wrote {out} ({len(files)} files)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
