"""Confirm a live gate setup from the first real tool calls.

Make one real test call to the agent (book something), then run:

    python -m eval.gate_check "Bright Smile Dental"          # uses DATABASE_URL

It reads the gate's own records for that client (read-only) and prints a pass/fail checklist: the request was
authenticated and matched to the client, the call object and live transcript arrived, the tool arguments gave a
start time, the caller's request could be read from the transcript, the allowed call reached the agency's tool
server, and how long Lignd and the tool server took. Exit code 1 if anything needs fixing.
"""
from __future__ import annotations

import sys

from app.db import get_db, loads


def run(client_name: str, n: int = 20) -> int:
    db = get_db()
    c = db.one('SELECT * FROM clients WHERE name=?', client_name)
    if not c:
        print(f'No client called {client_name!r}.')
        return 1
    rows = db.all('SELECT * FROM gate_decisions WHERE client_id=? ORDER BY id DESC LIMIT ?', c['id'], n)
    if not rows:
        print('No tool calls have reached the gate for this client yet.\n'
              '  - Check the tool URL in Retell/Vapi is the gate URL shown on the client screen.\n'
              '  - A 401 means the signature or secret did not match: check the Retell API key / Vapi secret in Settings.\n'
              '  - Check the gate is not off for this client.')
        return 1
    ok_all = True

    def line(ok, text):
        nonlocal ok_all
        ok_all &= bool(ok) or ok is None
        print(('  ✓ ' if ok else ('  · ' if ok is None else '  ✗ ')) + text)

    last = rows[0]
    shape = loads(last['detail'], {}).get('shape') or {}
    print(f"Last {len(rows)} tool call(s) for {client_name} via {last['platform']} (newest first)\n")
    line(True, 'Requests are authenticated and matched to this client')
    line(shape.get('call_object'), 'The call object arrives with the tool call' + ('' if shape.get('call_object') else
         ' (Retell "Payload: args only" is on: turn it off, or add ?agent_id=…&call_id={{call_id}} to the URL)'))
    line(shape.get('transcript'), f"The conversation so far arrives ({shape.get('turns', 0)} turns), so mishearing can be checked")
    books = [r for r in rows if r['capability'] in ('book', 'reschedule')]
    if books:
        d = loads(books[0]['detail'], {})
        line(bool(d.get('start_at')), f"Booking arguments give a start time (fields: {', '.join(loads(books[0]['args'], {}).keys()) or 'none'})")
        line(d.get('heard') == 'heard' if d.get('heard') else None,
             f"The caller's request was read from the live transcript ({d.get('heard', 'not checked')})")
    else:
        line(None, 'No booking tool call yet: book something on the test call to check time parsing')
    fwd = [loads(r['detail'], {}) for r in rows if loads(r['detail'], {}).get('forwarded_to')]
    if fwd:
        f = fwd[0]
        line(f.get('forward_status') and 200 <= f['forward_status'] < 300,
             f"Allowed calls reach your tool server ({f.get('forwarded_to')} → {f.get('forward_status') or f.get('forward_error')}, {f.get('forward_ms')} ms)")
    else:
        line(None, 'No call was forwarded (no forward URL set, or nothing was allowed yet)')
    ms = sorted(loads(r['detail'], {}).get('decided_ms', 0) for r in rows)
    line(ms[-1] < 50, f'Lignd decision time: median {ms[len(ms) // 2]} ms, max {ms[-1]} ms')
    print('\nDecisions:')
    for r in reversed(rows):
        d = loads(r['detail'], {})
        print(f"  {r['at'][11:19]}  {r['tool_name']:<24} {r['decision']:<12} {(loads(r['reasons'], []) or d.get('notes') or [''])[0][:90]}")
    print('\n' + ('All checks passed.' if ok_all else 'Fix the items marked ✗, make another test call and run this again.'))
    return 0 if ok_all else 1


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(run(sys.argv[1]))
