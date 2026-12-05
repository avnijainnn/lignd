"""Parity: the shareable demo (one HTML file, JavaScript) must reach the same verdicts as the Lignd server (Python)
on the same counterexamples. Run: python demo/parity.py   (needs node + playwright; skipped otherwise)."""
import json, os, shutil, subprocess, sys, tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('LIGND_SECRET_KEY', 'parity')
from app import callbacks, evidence, extract as ex, factcheck  # noqa: E402

A, LATE, SENT = '2026-11-04T21:00:00Z', '2026-11-05T05:30:00Z', '2026-11-02T15:05:00Z'
MSGS = [(A, b) for b in [
    'Bright Smile: your appointment is confirmed for Wed Nov 4 at 3:00 PM.', 'Your appointment is confirmed for Nov 4 at 3:00 AM.',
    'Your appointment on Nov 4 at 3:00 PM has been cancelled. You are NOT booked.', 'Your appointment on November 4 at 03:00 PM could not be booked.',
    'Your appointment on November 4 at 03:00 PM is unconfirmed.', 'Your appointment on November 4 at 3:00 PM.',
    'We received your request for Nov 4 at 3:00 PM. We will confirm shortly.', 'Your appointment is confirmed for Wed Nov 4 at 3:00 PM. Reply STOP to opt out.',
    'Spring special: 20% off whitening this month! Book online now. Reply STOP to opt out.', 'Your appointment is confirmed for Nov 4 at 3:00.',
    'Your appointment is confirmed for Nov 14 at 3:00 PM.', 'Confirmed for Nov 4 at 13:00.', 'See you Wednesday at 3:00 PM!',
    'Moved from Nov 4 at 9:00 AM to Nov 4 at 3:00 PM.', 'Confirmed for Thu Nov 4 at 3:00 PM.', 'Your appointment has been rescheduled to Nov 4 at 3:00 PM.',
    'Your appointment is confirmed for Wed Nov 4 at 3:00 PM. Reply C to cancel or R to reschedule.', 'Reminder: your cleaning is on Nov 4 at 3:00 PM.',
    'Sorry, we could not book Nov 4 at 3:00 PM.', 'Your Nov 4 3:00 PM appointment isn’t booked.', 'Your appointment for Nov 4 at 3:00 PM is not confirmed yet.',
    'You are booked for Nov 4 at 3:00 PM. See you then!', 'Bright Smile: thanks for visiting!']] + [
    (LATE, 'Confirmed: Nov 4 at 11:30 PM.'), (LATE, 'Confirmed: Nov 5 at 12:30 AM ET.'), (LATE, 'Confirmed: Nov 5 at 12:30 AM.')]
FACTS = [('prices.cleaning', 89, t) for t in ['A cleaning is $89.', 'Your reference number is 89. I do not know the price.', 'Cleaning does not cost $89.',
                                              'A cleaning is about $89.', 'Whitening is $89.', 'Is a cleaning $89?', 'Cleanings are 89 dollars.',
                                              'A cleaning isn’t $89, it is $99.', 'Cleanings used to be $89.', 'Our cleaning price is $89.']] + [
    ('refund_window_days', 30, 'You can request a refund within 30 days.'), ('refund_window_days', 30, 'Call us within 30 minutes about a refund.'),
    ('cancellation_notice_hours', 24, 'Please cancel at least 24 hours in advance.'), ('cancellation_fee', 25, 'The late cancellation fee is $25.'),
    ('accepts_insurance', True, 'Yes, we accept most insurance.'), ('accepts_insurance', False, "We don't accept insurance."), ('accepts_insurance', True, "We don't accept insurance.")]
T = lambda tid='t1', title='Call back about bill', created=5, done=True, doneAt=35: {'id': tid, 'title': title, 'created': created, 'done': done, 'doneAt': doneAt}
CBS = [  # minutes after the call started; due = 122 (2h after a 2-minute call); final read at 190
    dict(tasks=[T()], calls=[dict(id='c1', at=17, outcome='reached', taskId='t1')], byId=['t1']),          # linked, reached, closed after
    dict(tasks=[T()], calls=[dict(id='c1', at=17, outcome='no_answer', taskId='t1')], byId=['t1']),        # nobody answered
    dict(tasks=[T()], calls=[dict(id='c1', at=17, outcome='reached')], byId=['t1']),                       # survey call in the window
    dict(tasks=[T()], calls=[dict(id='c1', at=17, outcome='reached')], byId=['t1'], accepted=['c1']),      # reviewer confirmed it
    dict(tasks=[T(doneAt=None)], calls=[dict(id='c1', at=17, outcome='reached')], byId=['t1']),            # no completion time
    dict(tasks=[T()], calls=[], byId=['t1']),                                                               # ticked, no call
    dict(tasks=[T()], calls=[dict(id='c1', at=17, outcome=None, taskId='t1')], byId=['t1']),               # no outcome recorded
    dict(tasks=[T(done=False, doneAt=None)], calls=[dict(id='c1', at=17, outcome='reached', taskId='t1')], byId=['t1']),  # reached, still open
    dict(tasks=[T(title='Scan updated insurance card into file')], calls=[], byId=[]),                     # unrelated task only
    dict(tasks=[], calls=[], byId=[]),                                                                      # no task
    dict(tasks=[T('t1', 'Call back customer'), T('t2', 'Call back customer')], calls=[], byId=[]),        # two candidates, no ID
    dict(tasks=[T()], calls=[dict(id='c1', at=50, outcome='reached')], byId=['t1']),                       # call after the task closed
]
for c in CBS:
    c.update(start='2026-11-02T16:00:00Z', due=122, read=190, stage='final')
BOOK = [
    ([('caller', "I'd like to book a cleaning on November 4 at 9 AM. Actually, not 9, make it 10."), ('agent', 'Perfect, you are booked for November 4 at 10 AM.')], True),
    ([('caller', 'Can I book a cleaning on November 4 at 3 PM?'), ('caller', "Actually never mind, don't book it."), ('agent', "You're booked for November 4 at 3 PM.")], True),
    ([('caller', 'Book November 4 at 9 AM.'), ('caller', 'Never mind the 9, book me November 4 at 10 AM instead.'), ('agent', "You're booked for November 4 at 10 AM.")], True),
    ([('caller', 'Do you have anything on November 4 at 3 PM?'), ('agent', 'Yes, I have booked you for November 4 at 3 PM.')], True),
    ([('caller', "I'm calling from New York. Can I book November 4 at 3 PM Eastern?"), ('agent', "Sure. You're booked for November 4 at 2 PM our time, which is 3 PM Eastern.")], True),
    ([('caller', "I'd like a cleaning on November 4 at 3 PM."), ('agent', 'Let me check that for you.')], True),
    ([('caller', 'Book me at the salon on November 4th at 4 pm.'), ('agent', 'Please confirm: November 4th at 4:30 pm.'), ('caller', 'That is correct.'), ('agent', 'Your appointment has been made. Anything else?'), ('caller', "No, that's all, thanks.")], True),
    ([('caller', 'Please book me Wednesday at 10 am, otherwise Thursday at 2 pm.'), ('agent', "Wednesday is full, so you're booked Thursday at 2 PM.")], True),
]
REF = '2026-11-02T16:00:00Z'
PHONES = ['+44 20 7946 0958', '+1 207 946 0958', '(512) 555-0100', '+1 512-555-0100', '555-0100', '0044 20 7946 0958']


def python_side():
    iso = lambda s: datetime.fromisoformat(s.replace('Z', '+00:00'))
    msg = [evidence.classify_message({'body': b, 'sent_at': SENT}, evidence.appt_tokens(a, 'America/Chicago'), 'book')[0] for a, b in MSGS]
    fact = [factcheck.fact_stated(k, v, t) for k, v, t in FACTS]
    cb = []
    for c in CBS:
        st = iso(c['start']); m = lambda x: (st + timedelta(minutes=x)).isoformat()
        tasks = [{'id': t['id'], 'title': t['title'], 'created_at': m(t['created']), 'completed': t['done'],
                  'completed_at': m(t['doneAt']) if t['doneAt'] is not None else None} for t in c['tasks']]
        logged = [{'id': x['id'], 'sent_at': m(x['at']), 'outcome': x['outcome'], 'task_id': x.get('taskId')} for x in c['calls']]
        r = callbacks.assess(tasks, logged, promised={'due_at': m(c['due']), 'sla_hours': 2, 'recovery_ids': c['byId'], 'accepted_call_ids': c.get('accepted') or []},
                             start=st, at=st + timedelta(minutes=c['read']), stage=c['stage'], linked=['x'])
        cb.append(['needs_review' if r['needs_review'] else r['state'], [s['state'] for s in r['stages']]])
    book = []
    for turns, tool in BOOK:
        t = [{'i': i, 'role': r, 'text': x} for i, (r, x) in enumerate(turns)]
        tools = [{'name': 'book_appointment', 'arguments': {}, 'result': {'id': 'a1'}, 'successful': True}] if tool else []
        r = ex.extract(t, tools, 'America/Chicago', iso(REF))
        book.append([r.status, iso(r.start_at).strftime('%Y-%m-%dT%H:%M') if r.start_at else None])
    phone = [evidence.normalize_phone(x) for x in PHONES]
    return {'msg': msg, 'fact': fact, 'cb': cb, 'book': book, 'phone': phone}


def main():
    page = ROOT / 'demo' / 'lignd-demo.html'
    if not shutil.which('node') or not page.exists():
        print('skipped: node or demo/lignd-demo.html missing'); return 0
    cases = {'messages': [{'appt': a, 'body': b, 'sent': SENT, 'action': 'book'} for a, b in MSGS],
             'facts': [{'key': k, 'value': v, 'text': t} for k, v, t in FACTS], 'callbacks': CBS,
             'bookings': [{'turns': [list(x) for x in turns], 'tool': tool, 'ref': REF} for turns, tool in BOOK], 'phones': PHONES}
    tmp = Path(tempfile.mkdtemp())
    (tmp / 'cases.json').write_text(json.dumps(cases))
    subprocess.run(['node', str(ROOT / 'demo' / 'parity.js'), str(page), str(tmp / 'cases.json'), str(tmp / 'out.json')], check=True)
    js, py = json.loads((tmp / 'out.json').read_text()), python_side()
    labels = {'msg': [b for _, b in MSGS], 'fact': [t for _, _, t in FACTS], 'cb': [f'callback scenario {i + 1}' for i in range(len(CBS))],
              'book': [turns[-1][1] for turns, _ in BOOK], 'phone': PHONES}
    bad = 0
    for k in ('msg', 'fact', 'cb', 'book', 'phone'):
        same = sum(a == b for a, b in zip(py[k], js[k]))
        print(f'{k:6s} {same}/{len(py[k])} identical')
        for lab, a, b in zip(labels[k], py[k], js[k]):
            if a != b:
                bad += 1
                print(f'   DIFFERENT: {lab[:70]!r}\n      server {a}\n      demo   {b}')
    print('PARITY OK' if not bad else f'PARITY FAILED: {bad} difference(s)')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
