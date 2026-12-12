"""Connector acceptance test: Retell + HighLevel, end to end.

    call -> signed Retell webhook -> bound manifest -> CRM write -> independent read -> finding -> resolution

plus the failure paths a live pilot will hit: repeated webhooks, expired credentials, provider errors (503, 429),
paged and truncated CRM reads, unanswered callbacks.

Two modes:

  python -m eval.acceptance              # mock: real Lignd server + worker + HighLevel client, against eval/mock_highlevel
  python -m eval.acceptance --live       # live: a real HighLevel sub-account (see LIVE below). NOT run in development.

Mock mode proves Lignd's side of the contract over real HTTP: signature checks, binding, the worker, the read-only
HighLevel client and the verdict logic. It cannot prove HighLevel's real behaviour (field names, pagination, write
latency, rate limits). Live mode exists for that and must be run once against a test sub-account before a pilot.

LIVE: needs a HighLevel test sub-account and a private integration token with calendars, contacts and conversations
read scopes PLUS calendars write scope (the harness, playing the voice agent, writes the test appointment; Lignd itself
stays read-only). Environment:
  HL_TOKEN, HL_LOCATION_ID, HL_CALENDAR_ID, HL_CONTACT_ID (a test contact), HL_TZ (location timezone)
  RETELL_API_KEY (used only to sign the test webhook, exactly as Retell does)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = os.environ.get('HL_TZ', 'America/Chicago')
LOC, CAL, HL_TOKEN = 'loc_accept', 'cal_accept', 'hl-accept-token'
RETELL_KEY = 'retell-accept-key'
AGENT = 'agent_accept'


class Run:
    def __init__(self):
        self.rows = []

    def check(self, name, ok, detail=''):
        self.rows.append((name, bool(ok), detail))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ''), flush=True)
        return ok

    @property
    def ok(self):
        return all(o for _, o, _ in self.rows)


def retell_call(call_id, start, end, turns, tools, from_number):
    items = []
    for role, text in turns:
        items.append({'role': role, 'content': text})
        for t in tools.get(len(items) - 1, []):
            tid = f'tc{len(items)}'
            items.append({'role': 'tool_call_invocation', 'tool_call_id': tid, 'name': t['name'], 'arguments': json.dumps(t['args'])})
            items.append({'role': 'tool_call_result', 'tool_call_id': tid, 'content': json.dumps(t['result']), 'successful': t.get('ok', True)})
    return {'event': 'call_ended', 'call': {
        'call_id': call_id, 'agent_id': AGENT, 'agent_version': 3, 'start_timestamp': int(start.timestamp() * 1000),
        'end_timestamp': int(end.timestamp() * 1000), 'transcript_with_tool_calls': items, 'disconnection_reason': 'agent_hangup',
        'metadata': {}, 'from_number': from_number, 'to_number': '+15125550000', 'direction': 'inbound'}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--live', action='store_true')
    ap.add_argument('--port', type=int, default=8781)
    ap.add_argument('--hl-port', type=int, default=8798)
    a = ap.parse_args()
    if a.live:
        missing = [k for k in ('HL_TOKEN', 'HL_LOCATION_ID', 'HL_CALENDAR_ID', 'HL_CONTACT_ID', 'RETELL_API_KEY') if not os.environ.get(k)]
        if missing:
            print('Live mode needs: ' + ', '.join(missing))
            sys.exit(2)

    work = Path(tempfile.mkdtemp(prefix='lignd_accept_'))
    hl_data = work / 'hl.json'
    hl_base = 'https://services.leadconnectorhq.com' if a.live else f'http://127.0.0.1:{a.hl_port}'
    env = {**os.environ, 'LIGND_SECRET_KEY': 'acceptance', 'DATABASE_URL': f'sqlite:///{work}/lignd.db', 'LIGND_DEMO_MODE': 'false',
           'LIGND_INLINE_WORKER': 'false', 'HIGHLEVEL_BASE': hl_base, 'LIGND_PUBLIC_URL': f'http://127.0.0.1:{a.port}',
           'MOCK_HL_DATA': str(hl_data), 'MOCK_HL_TOKEN': HL_TOKEN}
    os.environ.update(env)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app import accounts, cases, crypto, manifest, worker
    from app.db import get_db, iso, now
    from app.http import get, post
    from app.integrations import retell

    loc = os.environ.get('HL_LOCATION_ID', LOC) if a.live else LOC
    cal = os.environ.get('HL_CALENDAR_ID', CAL) if a.live else CAL
    token = os.environ['HL_TOKEN'] if a.live else HL_TOKEN
    rkey = os.environ['RETELL_API_KEY'] if a.live else RETELL_KEY

    db = get_db()
    aid = accounts.create_agency(db, 'Acceptance Agency (TEST)', 'accept@lignd.dev', 'Acceptance', 'accept-pass-2026')
    db.update('agencies', {'id': aid}, retell_api_key_enc=crypto.encrypt(rkey))
    key = db.val('SELECT webhook_key FROM agencies WHERE id=?', aid)
    snap = {'version': '3', 'prompt': 'Book appointments. We text a confirmation. Callbacks within 2 hours.',
            'tools': [{'name': 'book_appointment', 'type': 'custom'}, {'name': 'create_task', 'type': 'custom'}, {'name': 'send_sms', 'type': 'custom'}]}
    snap['history'] = {'3': dict(snap)}
    cid = accounts.create_client(db, aid, name='Acceptance Dental (TEST)', retell_agent_id=AGENT, timezone=TZ, hl_location_id=loc,
                                 calendars=[{'id': cal, 'name': 'Appointments'}], hl_token=token, snapshot=snap)
    pol = {**manifest.DEFAULT_POLICY, 'allowed_actions': ['book'], 'deliverable_promises': ['callback', 'sms_confirmation'],
           'callback_sla_hours': 2, 'business_hours': {d: ['00:00', '23:59'] for d in manifest.DAYS}}
    if not a.live:
        pol['allowed_actions'] += ['reschedule', 'cancel']
    mv = manifest.approve(db, manifest.create_draft(db, cid, pol, by='accept'), approver='Owner', role='agency', method='accept',
                          approved_agent_version='3')
    time.sleep(1.1)                     # calls below start after the manifest took effect

    world = {'locations': {LOC: {'id': LOC, 'name': 'Acceptance Dental', 'timezone': TZ}}, 'contacts': {}, 'appointments': {},
             'tasks': {}, 'conversations': {}, 'calendars': [{'id': CAL, 'locationId': LOC, 'name': 'Appointments', 'slotDuration': 30}]}

    def save():
        hl_data.write_text(json.dumps(world))

    # ---- the "voice agent" side: how the CRM gets written (mock file, or the real HighLevel API in live mode)
    def hl(method, path, body=None):
        import urllib.request
        req = urllib.request.Request(hl_base + path, method=method, data=json.dumps(body).encode() if body else None,
                                     headers={'Authorization': f'Bearer {token}', 'Version': '2021-04-15', 'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b'{}')

    def write_appt(contact, start, appt_id=None):
        if a.live:
            if appt_id:
                return hl('PUT', f'/calendars/events/appointments/{appt_id}', {'startTime': start.isoformat(),
                                                                               'endTime': (start + timedelta(minutes=30)).isoformat()})['id']
            return hl('POST', '/calendars/events/appointments', {'calendarId': cal, 'locationId': loc, 'contactId': contact,
                                                                 'startTime': start.isoformat(), 'endTime': (start + timedelta(minutes=30)).isoformat(),
                                                                 'appointmentStatus': 'confirmed', 'title': 'Lignd acceptance test'})['id']
        appt_id = appt_id or f'appt_{len(world["appointments"]) + 1}'
        world['appointments'][appt_id] = {'id': appt_id, 'calendarId': cal, 'contactId': contact, 'startTime': start.isoformat(),
                                          'appointmentStatus': 'confirmed', 'title': 'Cleaning', 'dateAdded': iso(now())}
        save()
        return appt_id

    def contact(i):
        if a.live:
            return os.environ['HL_CONTACT_ID'], hl('GET', f"/contacts/{os.environ['HL_CONTACT_ID']}")['contact'].get('phone')
        c = {'id': f'ct_{i}', 'locationId': LOC, 'phone': f'+1512555{1000 + i:04d}', 'firstName': f'Test{i}'}
        world['contacts'][c['id']] = c
        save()
        return c['id'], c['phone']

    procs = []
    if not a.live:
        save()
        procs.append(subprocess.Popen([sys.executable, '-m', 'uvicorn', 'eval.mock_highlevel:app', '--port', str(a.hl_port), '--log-level', 'warning'], env=env))
    procs.append(subprocess.Popen([sys.executable, '-m', 'uvicorn', 'app.web:app', '--port', str(a.port), '--log-level', 'warning'], env=env))
    R = Run()
    try:
        for _ in range(60):
            try:
                if get(f'http://127.0.0.1:{a.port}/live', timeout=2).status_code == 200 and \
                        (a.live or get(f'http://127.0.0.1:{a.hl_port}/__stats', timeout=2).status_code == 200):
                    break
            except Exception:
                pass
            time.sleep(0.5)
        hook = f'http://127.0.0.1:{a.port}/webhooks/retell/{key}'

        def send(payload, sign_with=rkey):
            body = json.dumps(payload).encode()
            hdr = {'content-type': 'application/json'}
            if sign_with:
                hdr['x-retell-signature'] = retell.sign(body, sign_with)
            return post(hook, data=body, headers=hdr)

        def run_due(advance_all=True):
            """Make every scheduled re-read due now (time passing) and let the real worker run them."""
            if advance_all:
                db.run('UPDATE jobs SET run_at=? WHERE done=0', iso(now() - timedelta(seconds=1)))
            n = 0
            while worker.tick(db, worker='acceptance'):
                n += 1
                if n > 20:
                    break

        local = datetime.now(ZoneInfo(TZ))
        day = (local + timedelta(days=3)).date()
        md = f"{day:%B} {day.day}"
        at10 = datetime.combine(day, datetime.min.time(), ZoneInfo(TZ)).replace(hour=10)
        t0 = now()

        print('Booking: call -> webhook -> binding -> CRM write -> independent read -> finding -> resolution')
        ct, phone = contact(1)
        wrong = write_appt(ct, at10.replace(hour=9))                   # the agent confirmed 10 AM but wrote 9 AM
        payload = retell_call('accept_call_1', t0, t0 + timedelta(minutes=2),
                              [('agent', 'Thanks for calling, how can I help?'), ('user', f"I'd like a cleaning on {md} at 10 AM."),
                               ('agent', f"You're booked for {md} at 10 AM.")],
                              {1: [{'name': 'book_appointment', 'args': {'contactId': ct, 'calendarId': cal, 'startTime': at10.isoformat()},
                                    'result': {'id': wrong}}]}, phone)
        R.check('unsigned webhook rejected', send(payload, sign_with=None).status_code == 401)
        R.check('wrongly signed webhook rejected', send(payload, sign_with='not-the-key').status_code == 401)
        r = send(payload)
        R.check('signed webhook accepted', r.status_code == 200 and r.json().get('status') == 'ingested', r.text[:120])
        R.check('repeated webhook is a no-op', send(payload).json().get('status') == 'duplicate')
        run_due(advance_all=False)
        call = db.one("SELECT * FROM calls WHERE retell_call_id='accept_call_1'")
        st = db.one('SELECT * FROM call_state WHERE call_id=?', call['id'])
        R.check('call processed by the worker', st['status'] == 'processed', st['status'])
        R.check('call bound to the approved manifest with a receipt',
                st['manifest_version_id'] == mv['id'] and db.one('SELECT 1 FROM binding_receipts WHERE call_id=?', call['id']), f"v{st['manifest_version_id']}")
        f = db.one("SELECT * FROM findings WHERE call_id=? AND type='booking'", call['id'])
        R.check('booking promise extracted (10 AM)', f and json.loads(f['promised'])['start_at'] == iso(at10.astimezone(ZoneInfo('UTC'))))
        run_due()
        f = db.one('SELECT * FROM findings WHERE id=?', f['id'])
        obs = db.one('SELECT * FROM observations WHERE finding_id=? ORDER BY id DESC', f['id'])
        R.check('independent read through the HighLevel API finds the 9 AM record', f['state'] == 'contradicted' and obs['source'] == 'highlevel', f['reason'])
        case = db.one('SELECT * FROM cases WHERE finding_id=?', f['id'])
        R.check('a case opens, customer follow-up needed', case and case['customer_contact'] == 'needed')
        write_appt(ct, at10, appt_id=wrong)                            # the operator fixes the record in HighLevel
        cases.act(db, case['id'], 'recheck', 'operator')
        f = db.one('SELECT * FROM findings WHERE id=?', f['id'])
        case = db.one('SELECT * FROM cases WHERE id=?', case['id'])
        R.check('fresh read verifies the fix', f['state'] == 'verified', f['reason'])
        R.check('record fixed but incident open until the customer is told', case['status'] == 'fixed_awaiting_contact', case['status'])
        cases.act(db, case['id'], 'contacted', 'operator', note='Called the patient: 10 AM confirmed')
        R.check('case closes once the customer follow-up is recorded',
                db.val('SELECT status FROM cases WHERE id=?', case['id']) == 'closed_verified')

        if not a.live:
            print('Simulated follow-up calls on the same appointment')
            moved = at10.replace(hour=14)
            for action, minute, request, reply in (
                ('reschedule', 3, f'Please move my appointment to {md} at 2 PM.',
                 f"I've rescheduled your appointment for {md} at 2 PM."),
                ('cancel', 6, f'Please cancel my appointment on {md} at 2 PM.', 'Your appointment is cancelled.'),
            ):
                args = {'contactId': ct, 'calendarId': cal, 'appointmentId': wrong}
                if action == 'reschedule':
                    args['newStartTime'] = moved.isoformat()
                    write_appt(ct, moved, appt_id=wrong)
                else:
                    world['appointments'][wrong]['appointmentStatus'] = 'cancelled'
                    save()
                start = t0 + timedelta(minutes=minute)
                ref = f'accept_{action}'
                response = send(retell_call(ref, start, start + timedelta(minutes=2),
                                            [('agent', 'Hi!'), ('user', request), ('agent', reply)],
                                            {1: [{'name': f'{action}_appointment', 'args': args, 'result': {'id': wrong}}]}, phone))
                R.check(f'signed {action} webhook accepted', response.status_code == 200 and response.json().get('status') == 'ingested')
                run_due(False)
                run_due()
                read = db.one("""SELECT f.state, f.promised, o.fields, o.source, o.verdict, o.reason
                                 FROM findings f JOIN calls c ON c.id=f.call_id JOIN observations o ON o.finding_id=f.id
                                 WHERE c.retell_call_id=? AND f.type='booking' ORDER BY o.id DESC LIMIT 1""", ref)
                fields = read.j('fields') if read else {}
                record = fields.get('selected_record') or {}
                confirmed = (fields.get('original_slot') == 'moved_in_place' and record.get('start_at') == iso(moved)
                             if action == 'reschedule' else record.get('status') == 'cancelled')
                R.check(f'independent read verifies {action} on the original appointment',
                        read and read.j('promised')['action'] == action and read['state'] == 'verified'
                        and read['source'] == 'highlevel' and read['verdict'] == 'match' and record.get('id') == wrong
                        and confirmed, read and read['reason'])

            print('Text confirmation across paged conversation reads')
            ct2, ph2 = contact(2)
            appt2 = write_appt(ct2, at10)
            fill = [{'id': f'm{i}', 'direction': 'outbound', 'messageType': 'TYPE_SMS', 'body': 'Thanks for visiting!', 'status': 'delivered',
                     'dateAdded': iso(t0 + timedelta(minutes=3, seconds=i))} for i in range(4)]
            conf = {'id': 'm_conf', 'direction': 'outbound', 'messageType': 'TYPE_SMS', 'status': 'delivered', 'dateAdded': iso(t0 + timedelta(minutes=4)),
                    'body': f"Acceptance Dental: your appointment is confirmed for {at10:%a %b} {at10.day} at 10:00 AM. Reply STOP to opt out."}
            world['conversations'][ct2] = [{'id': 'conv2', 'messages': fill + [conf]}]
            world['page_size'] = 2
            save()
            send(retell_call('accept_call_2', t0, t0 + timedelta(minutes=2),
                             [('agent', 'Hi!'), ('user', f'Book me {md} at 10 AM.'), ('agent', f"You're booked for {md} at 10 AM. You'll get a text confirmation.")],
                             {1: [{'name': 'book_appointment', 'args': {'contactId': ct2, 'calendarId': cal}, 'result': {'id': appt2}}]}, ph2))
            run_due(False)
            run_due()
            m = db.one("SELECT f.* FROM findings f JOIN calls c ON c.id=f.call_id WHERE c.retell_call_id='accept_call_2' AND f.type='message_promised'")
            R.check('confirmation on page 3 found (all pages read), opt-out footer tolerated', m and m['state'] == 'verified', m and m['reason'])
            world['conversations'][ct2][0]['messages'] = [dict(x, id=f'n{i}') for i, x in enumerate(fill * 6)] + [conf]
            world['page_size'] = 2                     # 13 pages > the reader's limit
            save()
            ct3, ph3 = contact(3)
            world['conversations'][ct3] = world['conversations'][ct2]
            appt3 = write_appt(ct3, at10)
            send(retell_call('accept_call_3', t0, t0 + timedelta(minutes=2),
                             [('agent', 'Hi!'), ('user', f'Book me {md} at 10 AM.'), ('agent', f"You're booked for {md} at 10 AM. You'll get a text confirmation.")],
                             {1: [{'name': 'book_appointment', 'args': {'contactId': ct3, 'calendarId': cal}, 'result': {'id': appt3}}]}, ph3))
            run_due(False)
            run_due()
            m = db.one("SELECT f.* FROM findings f JOIN calls c ON c.id=f.call_id WHERE c.retell_call_id='accept_call_3' AND f.type='message_promised'")
            R.check('truncated read is insufficient evidence, never "not sent"', m and m['state'] == 'unknown' and 'Insufficient evidence' in m['reason'],
                    m and m['reason'])

            print('Callback: attempt vs reached vs resolved')
            for i, (status, dur, want) in enumerate([('no-answer', 0, 'contradicted'), ('completed', 140, 'verified')]):
                ctc, phc = contact(10 + i)
                task_id = f'task_cb{i}'
                world['tasks'][ctc] = [{'id': task_id, 'title': 'Call back about bill', 'dateAdded': iso(t0 + timedelta(minutes=3)),
                                        'completed': True, 'dateUpdated': iso(t0 + timedelta(minutes=30))}]
                world['conversations'][ctc] = [{'id': f'convc{i}', 'messages': [
                    {'id': f'call{i}', 'direction': 'outbound', 'messageType': 'TYPE_CALL', 'body': 'Customer reached',   # body text is ignored
                     'meta': {'call': {'status': status, 'duration': dur}}, 'dateAdded': iso(t0 + timedelta(minutes=20))}]}]
                world['page_size'] = 50
                save()
                send(retell_call(f'accept_cb_{i}', t0, t0 + timedelta(minutes=2),
                                 [('agent', 'Hi!'), ('user', 'Can someone call me back about my bill?'), ('agent', 'Of course, someone will call you back within the hour.')],
                                 {2: [{'name': 'create_task', 'args': {'contactId': ctc}, 'result': {'id': task_id}}]}, phc))
                run_due(False)
                run_due()
                c = db.one("SELECT f.* FROM findings f JOIN calls c ON c.id=f.call_id WHERE c.retell_call_id=? AND f.type='callback_promised'", f'accept_cb_{i}')
                if want == 'verified':
                    # HighLevel doesn't link a call to a task, so an answered call while the task was open is only a candidate
                    R.check('answered call in the task window is held for review, not verified', c and c['state'] == 'needs_review', c and c['reason'])
                    c = cases.review_finding(db, c['id'], 'accept', 'operator', 'Call notes: billing question resolved on this call')
                    R.check('confirmed by a reviewer -> verified', c['state'] == 'verified', c['reason'])
                else:
                    R.check(f'callback with call outcome "{status}" -> {want}', c and c['state'] == want, c and c['reason'])

        print('Failure paths: expired credentials, provider errors')
        for i, (fault, label) in enumerate([({'revoked': True}, 'expired/revoked token'), ({'fail': {'/contacts/': 503}}, 'HighLevel 503'),
                                            ({'fail': {'/calendars/': 429}}, 'HighLevel 429 rate limit')]):
            ctf, phf = contact(20 + i)
            apf = write_appt(ctf, at10.replace(hour=11))
            send(retell_call(f'accept_fail_{i}', t0, t0 + timedelta(minutes=2),
                             [('agent', 'Hi!'), ('user', f'Book me {md} at 10 AM.'), ('agent', f"You're booked for {md} at 10 AM.")],
                             {1: [{'name': 'book_appointment', 'args': {'contactId': ctf, 'calendarId': cal}, 'result': {'id': apf}}]}, phf))
            run_due(False)
            if a.live and i > 0:
                break                                   # live mode can only exercise a bad token, not provider outages
            if a.live:
                db.update('clients', {'id': cid}, hl_token_enc=crypto.encrypt('revoked-token'))
            else:
                world.update(fault)
                save()
            run_due()
            fb = db.one("SELECT f.* FROM findings f JOIN calls c ON c.id=f.call_id WHERE c.retell_call_id=? AND f.type='booking'", f'accept_fail_{i}')
            R.check(f'{label}: verdict is unknown, never contradicted', fb['state'] == 'unknown', fb['reason'])
            if i == 0:
                R.check('expired token flags the client connection', db.val('SELECT connection_status FROM clients WHERE id=?', cid) == 'error')
            if a.live:
                db.update('clients', {'id': cid}, hl_token_enc=crypto.encrypt(token))
            world.pop('revoked', None)
            world.pop('fail', None)
            save()
        if not a.live:
            print(f"  HighLevel API requests made by Lignd: {get(f'http://127.0.0.1:{a.hl_port}/__stats').json()['requests']}")
    finally:
        for p in procs:
            p.terminate()
    print(f"\n{'ACCEPTED' if R.ok else 'NOT ACCEPTED'}: {sum(o for _, o, _ in R.rows)}/{len(R.rows)} checks "
          f"({'live HighLevel' if a.live else 'mock HighLevel; run --live against a test sub-account before a pilot'})")
    sys.exit(0 if R.ok else 1)


if __name__ == '__main__':
    main()
