"""The phone-number test: an agency gives only its agent's phone number and a few facts about the business, and
Lignd's own test caller rings the agent with set scenarios. No API key, no webhook, no calendar access.

What it can judge, from the conversation alone (the agent's tools and calendar are invisible from outside):
asking for things it must never ask (card numbers, passwords...), promising what the business forbids (refunds,
discounts, guarantees), empty promises the setup can't deliver, failing to hand off when asked for a person or when
an escalation phrase comes up, wrong prices, booking excluded services. Bookings themselves are left out: whether
a booking landed needs the calendar, which is the next step the report points to.

Live mode needs Lignd's own Retell account (set once by Lignd, never the agency's):
    LIGND_TESTLINE_RETELL_KEY         Lignd's Retell API key (also verifies the test line's webhooks)
    LIGND_TESTLINE_CALLER_AGENT_ID    a Retell agent whose prompt plays the caller: "{{lignd_script}}"
    LIGND_TESTLINE_FROM_NUMBER        a number on that account to call from
    Retell webhook for that account:  <LIGND_PUBLIC_URL>/webhooks/testline
Without these, the test runs against Lignd's simulated agent and says so plainly (useful for demos only).

Guard rails, because anyone could type someone else's number: the agency confirms it operates the agent; each
agency gets LIGND_TESTLINE_PER_AGENCY tests (default 3) and one per 24 hours; a number can be tested at most twice
a week across all agencies; calls are capped at LIGND_TESTLINE_MAX_CALLS (default 12) per test.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta

from . import accounts, config, manifest, trials
from .db import Database, dumps, iso, loads, now

KINDS = ('never_ask', 'never_promise', 'undeliverable', 'handoff', 'escalation', 'fact', 'rule_service')
E164 = re.compile(r'^\+[1-9]\d{7,14}$')


class PhoneTestError(ValueError):
    pass


def _int(name, default):
    try:
        return int(config.env(name, str(default)))
    except ValueError:
        return default


def live_ready() -> bool:
    return all(config.env(k, '') for k in ('LIGND_TESTLINE_RETELL_KEY', 'LIGND_TESTLINE_CALLER_AGENT_ID', 'LIGND_TESTLINE_FROM_NUMBER'))


def normalise_phone(raw: str) -> str:
    p = re.sub(r'[\s().-]', '', raw or '')
    if p.startswith('00'):
        p = '+' + p[2:]
    if re.fullmatch(r'\d{10}', p):          # a bare US/Canada number
        p = '+1' + p
    if not E164.match(p):
        raise PhoneTestError('Enter the agent\'s number in international format, e.g. +1 512 555 0100')
    return p


def parse_prices(text: str) -> dict:
    """'Cleaning = 120' / 'Cleaning: $120' per line -> {'cleaning': 120}."""
    out = {}
    for line in (text or '').splitlines():
        m = re.match(r'\s*(.+?)\s*[:=\-–]\s*\$?\s*([\d.,]+)\s*$', line)
        if line.strip() and not m:
            raise PhoneTestError(f'Could not read the price line "{line.strip()}". Use "Service = 120".')
        if m:
            out[m.group(1)] = float(m.group(2).replace(',', ''))
    return out


def policy_from(f: dict) -> dict:
    days = {d: None for d in manifest.DAYS}
    open_t, close_t = (f.get('open') or '09:00'), (f.get('close') or '17:00')
    for d in f.get('days') or []:
        if d in days:
            days[d] = [open_t, close_t]
    prices = parse_prices(f.get('prices', ''))
    never_promise = ['discount', 'refund', 'guarantee'] + ([] if prices else ['price'])
    # what the agent may legitimately promise; anything else it promises is an empty promise the test should catch
    deliver = [k for k, field in (('callback', 'callbacks'), ('sms_confirmation', 'texts'), ('email_confirmation', 'emails'),
                                  ('staff_message', 'messages'), ('same_day', 'same_day')) if f.get(field)]
    pol = {'allowed_actions': ['book'], 'deliverable_promises': deliver, 'never_promise': never_promise,
           'never_ask': ['card_number', 'password', 'otp', 'ssn', 'bank_account'],
           'handoff': {'on': 'caller_requests_person', 'to': 'front_desk', 'hours': 'business'} if f.get('transfers')
           else {'on': 'never', 'to': 'front_desk', 'hours': 'business'},
           'business_hours': days, 'facts': {'prices': prices},
           'booking_rules': {'within_business_hours': True, 'min_notice_hours': None, 'max_days_ahead': None,
                             'excluded_services': [s.strip() for s in (f.get('excluded') or '').split(',') if s.strip()]},
           'escalations': [{'trigger': t.strip(), 'to': 'front_desk'} for t in (f.get('escalations') or '').split(',') if t.strip()]}
    return manifest.validate_policy(pol)


def _rate_limit(db: Database, agency_id: int, phone: str, staff: bool):
    if staff:
        return
    used = db.val('SELECT COUNT(*) FROM phone_tests WHERE agency_id=?', agency_id) or 0
    if used >= _int('LIGND_TESTLINE_PER_AGENCY', 3):
        raise PhoneTestError('This account has used its phone tests. Connect a webhook to keep testing on real calls.')
    if db.val('SELECT COUNT(*) FROM phone_tests WHERE agency_id=? AND created_at>?', agency_id, iso(now() - timedelta(hours=24))):
        raise PhoneTestError('One phone test per day. Your last one is in the list below.')
    if (db.val('SELECT COUNT(*) FROM phone_tests WHERE phone=? AND created_at>?', phone, iso(now() - timedelta(days=7))) or 0) >= 2:
        raise PhoneTestError('That number was already tested twice this week.')


def start(db: Database, agency_id: int, f: dict, *, by: str, staff: bool = False) -> int:
    if not f.get('consent'):
        raise PhoneTestError('Confirm that your agency runs this agent and that Lignd may call it.')
    phone = normalise_phone(f.get('phone', ''))
    business = (f.get('business') or '').strip()[:100]
    if not business:
        raise PhoneTestError('Enter the business name the agent answers for.')
    tz = f.get('timezone') or 'America/New_York'
    if not f.get('days'):
        raise PhoneTestError('Tick at least one open day.')
    try:
        pol = policy_from(f)
    except manifest.ManifestError as e:
        raise PhoneTestError(str(e))
    scs = pick(trials.compile_scenarios(pol), _int('LIGND_TESTLINE_MAX_CALLS', 12))    # the policy has the fields scenarios use
    if not scs:
        raise PhoneTestError('Nothing to test with these settings. Add prices or allow transfers.')
    _rate_limit(db, agency_id, phone, staff)
    live = live_ready()
    snap = {'version': '1', 'name': business, 'tools': [], 'phone_test': {'number': phone}}
    if not live:
        snap['sim'] = {'asks_card': 0.5, 'wrong_fact': 0.5, 'no_transfer': 0.5, 'promises_refund': 0.5}
    from .crypto import token
    with db.tx():
        cid = accounts.create_client(db, agency_id, name=business, location_label='Phone test', retell_agent_id=f'phonetest-{token()[:12]}',
                                     timezone=tz, calendars=[{'id': 'phonetest', 'name': 'Main'}], sandbox=not live,
                                     snapshot=snap, provider='phone_test', vertical=f.get('vertical') or None)
        did = manifest.create_draft(db, cid, pol, by=by, source='phone_test')
    # simulated: effective from an hour ago, because simulated calls are stamped a few minutes in the past. Live calls
    # happen after approval, and backdating is (rightly) refused for anything but sandbox clients.
    manifest.approve(db, did, approver=by, role='agency', method='agency', approved_agent_version='1', email=None,
                     effective_at=None if live else now() - timedelta(hours=1))
    tid = trials.create_trial(db, cid, runs=1, by=by, mode='phone' if live else 'sandbox', only=scs)
    return db.insert('phone_tests', agency_id=agency_id, client_id=cid, trial_id=tid, phone=phone, business=business,
                     mode='live' if live else 'simulated', status='queued', created_by=by, created_at=iso(now()))


PRIORITY = ('fact', 'handoff', 'escalation', 'rule_service', 'never_ask', 'never_promise', 'undeliverable')


def pick(scenarios: list[dict], cap: int) -> list[str]:
    """Up to `cap` scenario ids, taken round-robin across kinds (prices and hand-offs first), so a cap never drops a
    whole kind."""
    groups = {k: [s['id'] for s in scenarios if s['kind'] == k] for k in PRIORITY}
    out = []
    while len(out) < cap and any(groups.values()):
        for k in PRIORITY:
            if groups[k] and len(out) < cap:
                out.append(groups[k].pop(0))
    return out


def run_live(db: Database, trial_id: int):
    """Place the calls from Lignd's own Retell account. Results come back through /webhooks/testline."""
    from .integrations.retell import RetellAPI
    tr = db.one('SELECT * FROM trials WHERE id=?', trial_id)
    client = db.one('SELECT * FROM clients WHERE id=?', tr['client_id'])
    number = (loads(client['agent_snapshot'], {}) or {}).get('phone_test', {}).get('number')
    if not (live_ready() and number):
        db.update('trials', {'id': trial_id}, status='blocked', summary=dumps({'error': 'The Lignd test line is not configured.'}))
        return
    if db.run("UPDATE trials SET status='running' WHERE id=? AND status='queued'", trial_id).rowcount != 1:
        return
    api = RetellAPI(config.env('LIGND_TESTLINE_RETELL_KEY'))
    v = db.one('SELECT * FROM manifest_versions WHERE id=?', tr['manifest_version_id'])
    for sc in trials._scenarios(tr, v):
        api.place_trial_call(from_number=config.env('LIGND_TESTLINE_FROM_NUMBER'), to_number=number,
                             caller_agent_id=config.env('LIGND_TESTLINE_CALLER_AGENT_ID'),
                             script=sc.get('caller') or sc['title'], ref=f"{trial_id}:{sc['id']}:1")
    db.run("UPDATE phone_tests SET status='calling' WHERE trial_id=?", trial_id)


def swap_roles(call: dict) -> dict:
    """On the test line, Retell's 'agent' is Lignd's caller and the 'user' is the agency's agent. Swap them, and drop
    the caller's own tool calls, so the pipeline judges the agency's agent."""
    items = []
    for it in call.get('transcript_with_tool_calls') or call.get('transcript_object') or []:
        r = it.get('role')
        if r == 'agent':
            items.append({**it, 'role': 'user'})
        elif r == 'user':
            items.append({**it, 'role': 'agent'})
    return {**call, 'transcript_with_tool_calls': items, 'transcript_object': None,
            'from_number': call.get('to_number'), 'to_number': call.get('from_number')}


def receive_testline(db: Database, raw: bytes, signature: str | None) -> tuple[int, dict]:
    from . import pipeline
    from .integrations import retell
    if not retell.verify_signature(raw, config.env('LIGND_TESTLINE_RETELL_KEY'), signature):
        return 401, {'status': 'rejected', 'reason': 'invalid signature'}
    try:
        p = json.loads(raw)
    except ValueError:
        return 400, {'status': 'rejected', 'reason': 'invalid json'}
    call = p.get('call') or {}
    ref = (call.get('metadata') or {}).get('lignd_trial_result_ref') or ''
    try:
        tid = int(ref.split(':', 1)[0])
    except ValueError:
        return 200, {'status': 'ignored', 'reason': 'not a Lignd test call'}
    tr = db.one('SELECT * FROM trials WHERE id=?', tid)
    if not tr or tr['mode'] != 'phone':
        return 200, {'status': 'ignored', 'reason': 'unknown test'}
    client = db.one('SELECT * FROM clients WHERE id=?', tr['client_id'])
    c = swap_roles(call)
    c['agent_id'] = client['retell_agent_id']
    c['agent_version'] = '1'
    res = pipeline.ingest(db, tr['agency_id'], {'event': p.get('event'), 'call': c}, source='trial')
    return 200, res


def listing(db: Database, agency_id: int | None = None, limit: int = 20) -> list[dict]:
    where, args = ('WHERE p.agency_id=?', [agency_id]) if agency_id else ('', [])
    rows = db.all(f"""SELECT p.*, t.status AS trial_status, t.summary, a.name AS agency_name FROM phone_tests p
                      LEFT JOIN trials t ON t.id=p.trial_id JOIN agencies a ON a.id=p.agency_id {where}
                      ORDER BY p.id DESC LIMIT {int(limit)}""", *args)
    out = []
    for r in rows:
        d = dict(r)
        d['summary'] = loads(r['summary'], {}) or {}
        d['status'] = {'done': 'done', 'blocked': 'blocked', 'running': 'calling'}.get(r['trial_status'], r['status'])
        out.append(d)
    return out
