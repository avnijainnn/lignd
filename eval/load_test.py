"""Load test a running Lignd server: gate decisions during calls, and end-of-call webhooks.

    python eval/load_test.py --url http://127.0.0.1:8000 --db <DATABASE_URL> --seconds 20 --concurrency 32

Setup is done through the sandbox (LIGND_DEMO_MODE=true): one sandbox agency and its Bright Smile client, gate in
enforce mode without a forward URL, so the numbers measure Lignd itself. Traffic is a mix of Retell tool calls with a
live transcript (allowed, after-hours, misheard, unapproved cancel) and signed call_ended webhooks. Prints
throughput, latency percentiles and errors per kind, and exits 1 if any request failed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import re
import statistics
import sys
import threading
import time
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import crypto  # noqa: E402
from app.db import Database  # noqa: E402
from app.integrations import retell  # noqa: E402


def setup(base: str, db_url: str):
    s = requests.Session()
    csrf = lambda h: re.search(r'name="csrf" value="([^"]+)"', h).group(1)
    r = s.get(base + '/login')
    s.post(base + '/demo', data={'csrf': csrf(r.text)})
    db = Database(db_url)
    c = db.one("SELECT c.id, c.retell_agent_id, c.timezone, a.webhook_key, a.retell_api_key_enc FROM clients c "
               "JOIN agencies a ON a.id=c.agency_id WHERE c.name LIKE 'Bright%' ORDER BY c.id DESC LIMIT 1")
    p = s.get(f"{base}/clients/{c['id']}")
    s.post(f"{base}/clients/{c['id']}/gate", data={'csrf': csrf(p.text), 'mode': 'enforce', 'fail': 'open',
                                                  'unknown_tools': 'allow', 'timeout_s': '5', 'forward': '', 'default_forward': ''})
    return c, crypto.decrypt(c['retell_api_key_enc'])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--url', default='http://127.0.0.1:8000')
    ap.add_argument('--db', required=True)
    ap.add_argument('--seconds', type=float, default=20)
    ap.add_argument('--concurrency', type=int, default=32)
    a = ap.parse_args()
    c, key = setup(a.url, a.db)
    tz = ZoneInfo(c['timezone'])
    d = dt.datetime.now(tz) + dt.timedelta(days=1)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    at = lambda h: d.replace(hour=h, minute=0, second=0, microsecond=0).isoformat()
    transcript = 'Agent: Thanks for calling, how can I help?\nUser: I need a cleaning tomorrow at 10 AM please.\nAgent: Let me book that.\n'
    gate_url = f"{a.url}/gate/retell/{c['webhook_key']}"
    hook_url = f"{a.url}/webhooks/retell/{c['webhook_key']}"
    kinds = [('gate_allowed', 'book_appointment', {'startTime': at(10)}), ('gate_after_hours', 'book_appointment', {'startTime': at(20)}),
             ('gate_misheard', 'book_appointment', {'startTime': at(14)}), ('gate_cancel', 'cancel_appointment', {'appointmentId': 'a1'})]

    def gate_req(kind):
        _, name, args = next(k for k in kinds if k[0] == kind)
        body = json.dumps({'name': name, 'args': args, 'call': {'call_id': 'load_' + uuid.uuid4().hex[:12], 'agent_id': c['retell_agent_id'],
                           'start_timestamp': int(time.time() * 1000), 'transcript': transcript}}).encode()
        return gate_url, body

    def hook_req():
        now = int(time.time() * 1000)
        call = {'call_id': 'loadcall_' + uuid.uuid4().hex, 'agent_id': c['retell_agent_id'], 'agent_version': 14,
                'start_timestamp': now - 120000, 'end_timestamp': now,
                'transcript_object': [{'role': 'agent', 'content': 'Thanks for calling, how can I help?'},
                                      {'role': 'user', 'content': 'Can I book a cleaning tomorrow at 10 AM?'},
                                      {'role': 'agent', 'content': "You're booked for tomorrow at 10 AM."}]}
        return hook_url, json.dumps({'event': 'call_ended', 'call': call}).encode()

    expect = {'gate_allowed': 'allowed', 'gate_after_hours': 'not_done', 'gate_misheard': 'not_done', 'gate_cancel': 'not_done'}
    lat = {k: [] for k in list(expect) + ['webhook']}
    errs = {k: 0 for k in lat}
    stop = time.time() + a.seconds
    lock = threading.Lock()

    def worker():
        # a fresh connection per request, like platform webhooks; a kept-alive client connection to a multi-process
        # uvicorn adds a ~40 ms TCP delayed-ACK stall that is an artefact of the test client, not of Lignd
        while time.time() < stop:
            kind = random.choice(list(expect) + ['webhook', 'webhook'])
            url, body = hook_req() if kind == 'webhook' else gate_req(kind)
            t0 = time.perf_counter()
            try:
                r = requests.post(url, data=body, timeout=15, headers={'content-type': 'application/json', 'x-retell-signature': retell.sign(body, key)})
                ms = (time.perf_counter() - t0) * 1000
                ok = r.status_code == 200 and (kind == 'webhook' and r.json().get('status') == 'ingested' or kind != 'webhook' and r.json().get('status') == expect[kind])
            except Exception:
                ms, ok = (time.perf_counter() - t0) * 1000, False
            with lock:
                lat[kind].append(ms)
                errs[kind] += 0 if ok else 1

    ts = [threading.Thread(target=worker) for _ in range(a.concurrency)]
    t0 = time.time()
    [t.start() for t in ts]
    [t.join() for t in ts]
    wall = time.time() - t0
    total = sum(len(v) for v in lat.values())
    bad = sum(errs.values())
    print(f'{total} requests in {wall:.1f}s with {a.concurrency} concurrent clients: {total / wall:.0f} req/s, {bad} errors\n')
    print(f"{'kind':<18}{'n':>7}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}{'max ms':>9}{'errors':>8}")
    for k, v in lat.items():
        if not v:
            continue
        q = statistics.quantiles(v, n=100) if len(v) > 1 else [v[0]] * 99
        print(f'{k:<18}{len(v):>7}{q[49]:>9.1f}{q[94]:>9.1f}{q[98]:>9.1f}{max(v):>9.1f}{errs[k]:>8}')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
