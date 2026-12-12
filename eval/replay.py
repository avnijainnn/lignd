"""Replay a partner's recent calls through Monitor against their real records, read-only, before going live.

    python -m eval.replay --config partner.json --check-only                  # test the record-system connection only
    python -m eval.replay --config partner.json --calls export.json           # calls exported from Retell or Vapi
    python -m eval.replay --config partner.json --retell-days 30 --save-calls calls.json   # pull from Retell, keep a copy

What it does. For every call it extracts the commitments (book, reschedule, cancel, promised text, promised callback),
reads the partner's calendar or CRM once, now, and reports what matched, what didn't and why. It is the same Monitor
code the product runs, pointed at a throwaway database, so nothing is written anywhere the partner can see:
  - the database is temporary (only a completed replay with --keep-db leaves it available for the dashboard);
  - every record-system adapter is read-only by construction (GET requests only);
  - no alerts are sent.

Why. Thirty days of real calls find the bugs a pilot would otherwise find in week one: an expired or under-scoped
token, a timezone that shifts every booking by whole hours, contact ids that don't match, a calendar the agent writes
to that isn't the one you read. The report sorts its findings into those buckets.

Config (JSON). Tokens are read from environment variables, never from the file:
    {
      "name": "Bright Smile Dental",
      "timezone": "America/Chicago",
      "agent_ids": ["agent_0123abcd"],
      "records": {"system": "highlevel", "location_id": "loc_…", "calendars": ["cal_…"], "token_env": "HL_TOKEN"},
      "policy": {"deliverable_promises": ["sms_confirmation", "callback"], "callback_sla_hours": 2}
    }
  records.system is one of highlevel, google_calendar, calcom, calendly, hubspot, salesforce, open_dental, nexhealth.
  HighLevel needs a location and at least one calendar. For Google Calendar set calendar_id to the permanent ID.
  Both check the selected calendar IDs and IANA timezone. Other adapters perform a connectivity check only.

Limits.
  - The read happens now, not 2/15/60 minutes after each call. v2: a record whose update time is after the call is
    reported as "changed after the call", and a record system that gives no update time makes a mismatch
    "historical outcome unavailable" - never an accusation built from today's state alone.
  - Retell's list endpoint returns calls without transcripts, so --retell-days fetches each call (one request per
    call). Use --save-calls and replay the saved file while you iterate.
  - Vapi input must be end-of-call-report webhook messages; Vapi's own call-list API objects are not read.
  - Built against the documented APIs and the local HighLevel stand-in; run it on one real account first.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import sys
import tempfile
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

RECORD_TYPES = ('booking', 'message_promised', 'callback_promised', 'contact_update')
RETELL_BASE = 'https://api.retellai.com'


# --------------------------------------------------------------------------- reading calls
def load_calls(path: Path, skipped: Counter | None = None) -> list[dict]:
    """Every call in a file, a JSONL file or a directory of them, as Lignd ingest payloads."""
    files = sorted(p for p in path.rglob('*') if p.suffix in ('.json', '.jsonl')) if path.is_dir() else [path]
    out = []
    for f in files:
        text = f.read_text()
        try:
            docs = [json.loads(text)]
        except ValueError:
            docs = [json.loads(line) for line in text.splitlines() if line.strip()]
        for d in docs:
            out.extend(_payloads(d, skipped))
    return out


def _payloads(d, skipped: Counter | None = None) -> list[dict]:
    from app.integrations import vapi
    if isinstance(d, list):
        return [p for x in d for p in _payloads(x, skipped)]
    if not isinstance(d, dict):
        if skipped is not None:
            skipped['unsupported input'] += 1
        return []
    for key in ('items', 'calls', 'data'):                   # list wrappers from exports and list endpoints
        if isinstance(d.get(key), list):
            return _payloads(d[key], skipped)
    msg = d.get('message') if isinstance(d.get('message'), dict) else None
    if (msg or d).get('type') == 'end-of-call-report':     # Vapi webhook message
        p = vapi.to_ingest_payload(d)
        if p and p.get('call'):
            return [dict(p, source='vapi')]
    elif isinstance(d.get('call'), dict):                     # Retell webhook payload
        return [{'event': 'call_ended', 'call': d['call'], 'source': 'retell'}]
    elif d.get('call_id'):                                    # Retell call object
        return [{'event': 'call_ended', 'call': d, 'source': 'retell'}]
    if skipped is not None:
        skipped['unsupported input'] += 1
    return []


def fetch_retell(agent_ids: list[str], days: int, key: str, pace: float, skipped: Counter) -> list[dict]:
    """Calls from the last `days` days: list them (POST /v3/list-calls), then read each one (GET /v2/get-call),
    because the list omits transcripts."""
    from app.http import get, post
    hdr = {'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'}
    hi = int(time.time() * 1000)
    lo = hi - days * 86_400_000
    body = {'filter_criteria': {'agent': [{'agent_id': a} for a in agent_ids],
                                'start_timestamp': {'type': 'range', 'op': 'bt', 'value': [lo, hi]}},
            'limit': 1000, 'sort_order': 'ascending'}
    ids = []
    while True:
        r = post(f'{RETELL_BASE}/v3/list-calls', json=body, headers=hdr, timeout=30)
        if r.status_code != 200:
            raise SystemExit(f'Retell list-calls answered HTTP {r.status_code}: {r.text[:300]}')
        j = r.json()
        for item in j.get('items') or []:
            cid = item.get('call_id') if isinstance(item, dict) else None
            if not isinstance(cid, str) or not cid.strip():
                skipped['Retell call missing ID'] += 1
                continue
            ids.append(cid)
        if not j.get('has_more') or not j.get('pagination_key'):
            break
        body['pagination_key'] = j['pagination_key']
    print(f'Fetching {len(ids)} Retell calls with IDs from the last {days} days.', file=sys.stderr)
    calls = []
    for i, cid in enumerate(ids, 1):
        r = get(f'{RETELL_BASE}/v2/get-call/{cid}', headers=hdr, timeout=30)
        if r.status_code == 200:
            calls.append(r.json())
        else:
            skipped['Retell call unavailable'] += 1
            print(f'  get-call {cid}: HTTP {r.status_code}', file=sys.stderr)
        if i % 50 == 0:
            print(f'  {i}/{len(ids)}', file=sys.stderr)
        time.sleep(pace)
    return calls


# --------------------------------------------------------------------------- the throwaway account
def setup(db, cfg: dict, first_start: datetime | None, password: str) -> tuple[int, list[int]]:
    from app import accounts, crypto, manifest
    from app.db import freeze
    aid = accounts.create_agency(db, f"Replay: {cfg['name']}", 'replay@lignd.local', 'Replay', password)
    rec = dict(cfg.get('records') or {})
    system = rec.pop('system', 'highlevel')
    env_name = rec.pop('token_env', None)
    token = os.environ.get(env_name) if env_name else None
    if env_name and not token:
        raise SystemExit(f'{env_name} is not set; export the {system} token first.')
    default = [rec['calendar_id']] if system == 'google_calendar' and rec.get('calendar_id') else []
    selected = rec.pop('calendars', default)
    if not isinstance(selected, list):
        raise accounts.AccountError('Specify calendars as a list of calendar IDs.')
    cals = [{'id': c} if isinstance(c, str) else c for c in selected]
    if any(not isinstance(c, dict) or not isinstance(c.get('id'), str) or not c['id'].strip() for c in cals):
        raise accounts.AccountError('Every selected calendar needs an ID.')
    client_ids = []
    for agent in cfg['agent_ids']:
        kw = dict(name=cfg['name'] if len(cfg['agent_ids']) == 1 else f"{cfg['name']} · {agent}", retell_agent_id=agent,
                  timezone=cfg['timezone'], calendars=cals)
        if system == 'highlevel':
            kw.update(hl_location_id=rec.get('location_id', ''), hl_token=token)
        cid = accounts.create_client(db, aid, **kw)
        if system != 'highlevel':
            db.update('clients', {'id': cid}, record_config=json.dumps({**rec, 'system': system,
                                                                        'token_enc': crypto.encrypt(token) if token else None}))
        # Monitor judges a call by the manifest in force when it started. The product refuses to back-date an approval
        # for a real client, so in this throwaway database the clock is set back for the approval alone, then restored.
        policy = {**manifest.DEFAULT_POLICY, 'allowed_actions': ['book', 'reschedule', 'cancel'], **(cfg.get('policy') or {})}
        effective = (first_start or datetime.now(timezone.utc)) - timedelta(days=1)
        freeze(effective)
        try:
            manifest.approve(db, manifest.create_draft(db, cid, manifest.validate_policy(policy), by='replay'),
                             approver='Replay (not a real approval)', role='agency', method='replay')
        finally:
            freeze(None)
        client_ids.append(cid)
    return aid, client_ids


def preflight(db, client_id: int) -> tuple[bool, str]:
    from app import onboarding
    from app.integrations.highlevel import CRMError, crm_for
    from app.integrations.records import source_key
    client = db.one('SELECT * FROM clients WHERE id=?', client_id)
    if source_key(client) in ('highlevel', 'google_calendar'):
        checks = onboarding.record_checks(db, client)
        if checks['location']['status'] != 'ok':
            return False, checks['location']['detail']
        errors = [checks[k]['detail'] for k in ('calendars', 'timezone') if checks[k]['status'] != 'ok']
        if errors:
            return False, ' '.join(errors)
        return True, 'Selected calendars and timezone confirmed.'
    try:
        crm_for(db, client).ping()
        return True, 'Connectivity only. Calendar IDs and timezone were not checked.'
    except CRMError as e:
        return False, f'{e.kind}: {e}'
    except Exception as e:
        return False, f'error: {type(e).__name__}: {e}'


# --------------------------------------------------------------------------- diagnosis
def diagnose(f: dict, obs: dict | None, tz: str) -> dict:
    """v2 wrapper: a plain mismatch that rests only on today's record (no update time) is 'historical outcome
    unavailable'. A recognisable shape (timezone shift, near miss) keeps its bucket, flagged historical."""
    if f.get('state') == 'needs_review':
        return {'bucket': 'needs_review', 'hint': 'Review the reading before accepting any calendar or CRM verdict.'}
    out = _diagnose(f, obs, tz)
    reason = (obs or {}).get('reason') or f['reason'] or ''
    if 'historical read' in reason:
        out['historical'] = True
        if out['bucket'] == 'mismatch':
            out['bucket'] = 'historical_unavailable'
            out['hint'] = 'the record system gives no update time, so a later edit by the business cannot be ruled out'
        else:
            out['hint'] = (out.get('hint') or '') + ' (historical read: the state is unknown, not an accusation)'
    return out


def _diagnose(f: dict, obs: dict | None, tz: str) -> dict:
    """Why a commitment didn't verify, in the buckets a pilot needs: credentials, identity, the system not able to
    answer, a whole-hour shift (a timezone bug somewhere), a near miss, or a plain mismatch."""
    from zoneinfo import ZoneInfo
    from app.db import parse_iso
    p = json.loads(f['promised'] or '{}')
    reason = (obs or {}).get('reason') or f['reason'] or ''
    out = {'bucket': 'mismatch', 'hint': None}
    verdict = (obs or {}).get('verdict')
    if verdict == 'error':
        low = reason.lower()
        out['bucket'] = ('auth' if any(w in low for w in ('401', '403', 'auth', 'token', 'credential', 'scope', 'expired'))
                         else 'cannot_answer' if 'insufficient' in low or 'cannot' in low
                         else 'rate_limited' if '429' in low or 'rate' in low else 'read_error')
        return out
    if verdict == 'identity':
        out['bucket'] = 'identity'
        return out
    if f['type'] == 'message_promised':
        out['bucket'] = 'text_not_sent'
        return out
    if f['type'] == 'callback_promised':
        out['bucket'] = 'callback_not_done'
        return out
    if p.get('action') == 'reschedule' and 'still active' in reason:
        out['bucket'] = 'old_not_cancelled'
        return out
    if 'changed after the call' in reason or 'changed this appointment after the call' in reason:
        # not a broken promise: the business edited it since, so it does not belong in a leak total
        out['bucket'] = 'changed_after_call'
        out['hint'] = 'the business edited this appointment after the call ended; check before counting it'
        return out
    if f['type'] != 'booking' or not p.get('start_at'):
        return out
    want = parse_iso(p['start_at'])
    records = json.loads((obs or {}).get('fields') or '{}').get('records') or []
    mine = [r for r in records if r.get('start_at') and (not p.get('contact_id') or r.get('contact_id') == p.get('contact_id'))]
    best = None
    for r in mine:
        d = (parse_iso(r['start_at']) - want).total_seconds() / 60
        if best is None or abs(d) < abs(best[0]):
            best = (d, r)
    if best is None:
        return out
    d, r = best
    local = parse_iso(r['start_at']).astimezone(ZoneInfo(tz)).strftime('%a %b %-d %-I:%M %p')
    if d and d % 60 == 0 and 1 <= abs(d) / 60 <= 14:
        out['bucket'] = 'timezone'
        out['hint'] = (f"closest record ({local}) is exactly {abs(int(d / 60))} h {'later' if d > 0 else 'earlier'} than agreed: "
                       'looks like a timezone mismatch in the agent, the calendar or the client timezone setting')
    elif abs(d) <= 36 * 60 and d:
        out['bucket'] = 'near_miss'
        out['hint'] = f'closest record ({local}) is {int(abs(d))} min {"later" if d > 0 else "earlier"} than agreed'
    return out


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--config', required=True, help='partner config JSON (see the module docstring)')
    ap.add_argument('--calls', help='exported calls: a .json / .jsonl file or a directory of them')
    ap.add_argument('--retell-days', type=int, help='pull the last N days from Retell instead (needs RETELL_API_KEY)')
    ap.add_argument('--save-calls', help='with --retell-days: write the fetched calls here, to replay offline later')
    ap.add_argument('--since-days', type=int, default=30, help='ignore calls older than this (default 30)')
    ap.add_argument('--limit', type=int, help='replay at most this many calls')
    ap.add_argument('--pace', type=float, default=0.2, help='seconds between calls, to stay under API rate limits')
    ap.add_argument('--check-only', action='store_true', help='only test the record-system connection')
    ap.add_argument('--out', default='replay_report.json')
    ap.add_argument('--exceptions-csv', type=Path, help='write a separate redacted booking action list (UTC)')
    ap.add_argument('--keep-db', action='store_true', help='keep the throwaway database to open the dashboard on it')
    a = ap.parse_args()
    if not (a.calls or a.retell_days or a.check_only):
        ap.error('Give --calls FILE, --retell-days N or --check-only.')
    if a.limit is not None and a.limit < 0:
        ap.error('--limit must be non-negative')
    if a.exceptions_csv and a.exceptions_csv.resolve() in {Path(p).resolve() for p in (a.out, a.save_calls, a.calls, a.config) if p}:
        ap.error('Use a separate file for --exceptions-csv.')

    cfg = json.loads(Path(a.config).read_text())
    for k in ('name', 'timezone', 'agent_ids'):
        if not cfg.get(k):
            raise SystemExit(f'config is missing "{k}"')

    key_given = bool(os.environ.get('LIGND_SECRET_KEY'))
    os.environ.setdefault('LIGND_SECRET_KEY', secrets.token_urlsafe(32))
    work = Path(tempfile.mkdtemp(prefix='lignd_replay_'))
    keep = False
    try:
        # Ingest normally emails a new agency on the first call. Keep replay isolated even with a production .env.
        os.environ.update({'DATABASE_URL': f'sqlite:///{work}/replay.db', 'LIGND_DEMO_MODE': 'false',
                           'LIGND_INLINE_WORKER': 'false', 'LIGND_SMTP_URL': ''})
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.db import Database

        db = Database(os.environ['DATABASE_URL'])
        with closing(db.conn):
            db.init()
            status = _replay(db, a, cfg, work, key_given)
        keep = a.keep_db and not a.check_only and status == 0
        return status
    finally:
        if not keep:
            shutil.rmtree(work)


def _replay(db, a, cfg, work, key_given):
    from app import accounts, pipeline, reports, verify
    from app.db import iso

    # 1. The simulated policy must predate the whole eligible call window. All agents share one record scope.
    cutoff = datetime.now(timezone.utc) - timedelta(days=a.since_days)
    password = secrets.token_urlsafe(12)
    try:
        aid, client_ids = setup(db, cfg, cutoff, password)
        ok, detail = preflight(db, client_ids[0])
    except accounts.AccountError as exc:
        ok, detail = False, str(exc)
    system = (cfg.get('records') or {}).get('system', 'highlevel')
    print(f"Record system: {system} · connection: {'OK' if ok else 'FAILED'} ({detail})")
    if not ok:
        print('Check the token, scopes, location, calendar IDs and timezone in the config.')
        return 2
    if a.check_only:
        return 0

    # 2. Only read or save call data after the record connection passed.
    skipped = Counter()
    if a.retell_days:
        key = os.environ.get('RETELL_API_KEY')
        if not key:
            raise SystemExit('Set RETELL_API_KEY to pull calls from Retell.')
        raw = fetch_retell(cfg['agent_ids'], a.retell_days, key, a.pace, skipped)
        if a.save_calls:
            Path(a.save_calls).write_text(json.dumps(raw))
            print(f'Saved {len(raw)} calls to {a.save_calls}; replay them with --calls {a.save_calls}', file=sys.stderr)
        payloads = _payloads(raw, skipped)
    else:
        payloads = load_calls(Path(a.calls), skipped)
    # Each export entry or listed Retell call contributes exactly once, even if its detail was unavailable.
    calls_read = len(payloads) + sum(skipped.values())

    def started(p):
        ts = p['call'].get('start_timestamp')
        try:
            return datetime.fromtimestamp(int(ts) / 1000, timezone.utc) if ts is not None else None
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    kept = []
    for p in payloads:
        s = started(p)
        if s and s < cutoff:
            skipped['older than --since-days'] += 1
            continue
        kept.append(p)
    kept.sort(key=lambda p: started(p) or datetime.max.replace(tzinfo=timezone.utc))
    if a.limit is not None and len(kept) > a.limit:
        skipped['over --limit'] += len(kept) - a.limit
        kept = kept[:a.limit]

    # 3. replay
    calls_out = []
    for i, p in enumerate(kept, 1):
        r = pipeline.ingest(db, aid, {'event': p['event'], 'call': p['call']}, source=p.get('source', 'retell'))
        if r.get('status') != 'ingested':
            skipped[r.get('reason') or r.get('status')] += 1
            continue
        res = pipeline.process_call(db, r['call_id'])
        call = db.one('SELECT * FROM calls WHERE id=?', r['call_id'])
        client = db.one('SELECT * FROM clients WHERE id=?', call['client_id'])
        entry = {'call_id': call['retell_call_id'], 'agent_id': call['agent_id'], 'started_at': call['started_at'],
                 'process': res.get('status'), 'commitments': [], 'other_findings': []}
        for f in db.all('SELECT * FROM findings WHERE call_id=? ORDER BY id', r['call_id']):
            if f['type'] not in RECORD_TYPES:
                if f['type'] not in ('agent_drift',):            # drift against a made-up approval is noise here
                    entry['other_findings'].append({'type': f['type'], 'severity': f['severity'], 'reason': f['reason']})
                continue
            try:
                f = verify.check(db, f['id'], 'final', actor='replay')
            except Exception as e:                                 # one bad record must not stop the replay
                entry['commitments'].append({'type': f['type'], 'finding_ref': f"F-{f['id']}",
                                             'state': 'error', 'reason': f'{type(e).__name__}: {e}',
                                             'bucket': 'read_error'})
                continue
            obs = db.one('SELECT * FROM observations WHERE finding_id=? ORDER BY id DESC', f['id'])
            pr = json.loads(f['promised'] or '{}')
            # A held observation is only a proposed verdict. Count the actual review state.
            state = f['state']
            item = {'type': f['type'], 'finding_ref': f"F-{f['id']}", 'action': pr.get('action'), 'promised_start': pr.get('start_at'),
                    'contact_id': pr.get('contact_id'), 'state': state, 'reason': f['reason'] or (obs or {}).get('reason')}
            if state != 'verified':
                item.update(diagnose(f, obs, client['timezone']))
            entry['commitments'].append(item)
        calls_out.append(entry)
        if i % 25 == 0:
            print(f'  {i}/{len(kept)} calls', file=sys.stderr)
        time.sleep(a.pace)

    # 4. report
    items = [c for e in calls_out for c in e['commitments']]
    states = Counter(c['state'] for c in items)
    buckets = Counter(c.get('bucket') for c in items if c['state'] != 'verified')
    kinds = Counter(f"{c['type']}:{c.get('action') or ''}".rstrip(':') for c in items)
    print(f"\nCalls: {calls_read} read · {len(calls_out)} replayed · {sum(skipped.values())} skipped"
          + (f" ({', '.join(f'{k}: {v}' for k, v in skipped.items())})" if skipped else ''))
    print(f"Commitments checked: {len(items)}  ({', '.join(f'{k} {v}' for k, v in kinds.most_common())})")
    print('Outcomes: ' + ', '.join(f'{k} {v}' for k, v in states.most_common()))
    labels = {'needs_review': 'awaiting human review',
              'mismatch': 'record disagrees with the call', 'timezone': 'off by whole hours (timezone?)',
              'old_not_cancelled': 'rescheduled, old appointment still active', 'text_not_sent': 'promised text not found',
              'changed_after_call': 'the business changed it after the call (not a broken promise)',
              'historical_unavailable': 'historical outcome unavailable (only today\'s record could be read)',
              'callback_not_done': 'promised callback not found',
              'near_miss': 'close but not the agreed time', 'identity': 'contact could not be matched',
              'cannot_answer': 'record system cannot answer this', 'auth': 'credentials or scopes',
              'rate_limited': 'rate limited', 'read_error': 'read failed'}
    if buckets:
        print('\nNot verified, by likely cause:')
        for k, v in buckets.most_common():
            print(f'  {v:>4}  {labels.get(k, k)}')
        print('\nExamples:')
        shown = Counter()
        for e in calls_out:
            for c in e['commitments']:
                b = c.get('bucket')
                if c['state'] == 'verified' or shown[b] >= 3:
                    continue
                shown[b] += 1
                print(f"  [{labels.get(b, b)}] call {e['call_id']} · {c['type']} {c.get('action') or ''}: {c['reason']}"
                      + (f"\n      {c['hint']}" if c.get('hint') else ''))
    other = Counter(o['type'] for e in calls_out for o in e['other_findings'])
    if other:
        print('\nTranscript findings (no record read needed): ' + ', '.join(f'{k} {v}' for k, v in other.most_common()))
    report = {'generated_at': datetime.now(timezone.utc).isoformat(), 'partner': cfg['name'], 'record_system': system,
              'read_once_now': True, 'calls_read': calls_read, 'calls_replayed': len(calls_out),
              'calls_skipped': sum(skipped.values()), 'skipped': dict(skipped),
              'outcomes': dict(states), 'not_verified_by_cause': dict(buckets), 'calls': calls_out}
    Path(a.out).write_text(json.dumps(report, indent=1, default=str))
    print(f'\nFull report (private): {a.out}')
    if a.exceptions_csv:
        clients = db.all('SELECT * FROM clients WHERE agency_id=? ORDER BY id', aid)
        data = reports.exception_csv(db, clients, iso(cutoff))
        a.exceptions_csv.write_text(data, encoding='utf-8', newline='')
        print(f'Redacted booking exceptions: {a.exceptions_csv}')
    if a.keep_db:
        print(f'Throwaway database kept: {work}/replay.db\n'
              f'  Browse it: DATABASE_URL=sqlite:///{work}/replay.db LIGND_INLINE_WORKER=false uvicorn app.web:app\n'
              f'  Log in as replay@lignd.local / {password} (a local throwaway account).')
        if not key_given:
            print('  Set LIGND_SECRET_KEY before the run next time: this run generated its own key, so the dashboard '
                  'cannot decrypt the stored token. Findings and reports still open.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
