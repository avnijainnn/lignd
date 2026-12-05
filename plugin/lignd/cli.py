"""Command line for the plugin:

    lignd verify acme.lignd.json [--key <public key>]      check a manifest file and show what it allows
    lignd check acme.lignd.json book_appointment '{"startTime": "2026-11-20T10:00:00-06:00"}'
    lignd instructions acme.lignd.json                     print the rules to add to the model's prompt
"""
from __future__ import annotations

import argparse
import json
import sys

from .bundle import LigndError
from .core import Lignd


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='lignd')
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('verify', 'check', 'instructions'):
        p = sub.add_parser(name)
        p.add_argument('file')
        p.add_argument('--key', help='the public key Lignd gave you; proves who signed the file')
        if name == 'check':
            p.add_argument('tool')
            p.add_argument('args', nargs='?', default='{}', help='the tool arguments as JSON')
            p.add_argument('--transcript', help='the conversation so far, as "User: …" / "Agent: …" lines')
    a = ap.parse_args(argv)
    try:
        lg = Lignd.from_file(a.file, trusted_key=a.key, mode='enforce', report=False)
    except LigndError as e:
        print(f'NOT VALID: {e}', file=sys.stderr)
        return 1
    if a.cmd == 'verify':
        b = lg.body
        print(f"Valid. Manifest v{lg.version} for agent {lg.agent_id} ({lg.timezone}), sha256 {lg.sha256[:16]}…")
        print('Signer checked against your key.' if a.key else 'Signature is intact. Pass --key to also check who signed it.')
        print('Allowed actions: ' + (', '.join(b.get('allowed_actions') or []) or 'none'))
        return 0
    if a.cmd == 'instructions':
        print(lg.instructions())
        return 0
    try:
        args = json.loads(a.args)
    except ValueError:
        print('the tool arguments are not valid JSON', file=sys.stderr)
        return 2
    d = lg.check(a.tool, args, call_id='cli', transcript=a.transcript)
    print(json.dumps({'status': d.status, 'kind': d.kind, 'reason': d.reason, 'say_to_caller': d.say_to_caller, 'notes': d.notes}, indent=2))
    return 0 if d.allowed else 3


if __name__ == '__main__':
    sys.exit(main())
