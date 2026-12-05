"""Copy Lignd's rule engine from the server (app/) into the plugin, byte for byte.

    python plugin/build_engine.py            copy
    python plugin/build_engine.py --check    exit 1 if the plugin's copy differs from the server's

The plugin decides with the same code the Lignd server uses, so a decision made inside a customer's app and one
made by the hosted gate can never drift apart. Only these modules are copied; the small files in _engine/ that
are NOT in this list (db.py, config.py, crypto.py, http.py) are stand-ins that keep the engine free of the
server's database, secrets and network code.
"""
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent / 'app'
ENGINE = HERE / 'lignd' / '_engine'
MODULES = ['gate.py', 'checks.py', 'facts.py', 'labeler.py', 'manifest.py', 'timeparse.py', 'extract.py']


def main() -> int:
    check = '--check' in sys.argv
    bad = []
    for m in MODULES:
        src, dst = APP / m, ENGINE / m
        if check:
            if not dst.exists() or src.read_bytes() != dst.read_bytes():
                bad.append(m)
        else:
            shutil.copyfile(src, dst)
    if check and bad:
        print('plugin engine is out of date: ' + ', '.join(bad) + ' (run python plugin/build_engine.py)')
        return 1
    print('engine up to date' if check else f'copied {len(MODULES)} modules')
    return 0


if __name__ == '__main__':
    sys.exit(main())
