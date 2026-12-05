"""eval.replay end to end: a real replay process against the local HighLevel stand-in, over HTTP.

One call per thing a 30-day replay must sort correctly: a booking that landed, a booking shifted by whole hours
(timezone), a reschedule that left the old appointment active, a promised text that was never sent, a call from an
agent that isn't in the config, and a call older than the window. Plus a bad token, which must stop the run.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
TZ = 'America/Chicago'
LOC, CAL, TOKEN, AGENT = 'loc_replay', 'cal_replay', 'hl-replay-token', 'agent_replay'


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def retell_call(call_id, start, turns, tools, phone, agent=AGENT):
    items = []
    for role, text in turns:
        items.append({'role': role, 'content': text})
        for t in tools.get(len(items) - 1, []):
            tid = f'tc{len(items)}'
            items.append({'role': 'tool_call_invocation', 'tool_call_id': tid, 'name': t['name'], 'arguments': json.dumps(t['args'])})
            items.append({'role': 'tool_call_result', 'tool_call_id': tid, 'content': json.dumps(t['result']), 'successful': True})
    ms = int(start.timestamp() * 1000)
    return {'call_id': call_id, 'agent_id': agent, 'agent_version': 3, 'start_timestamp': ms, 'end_timestamp': ms + 120_000,
            'transcript_with_tool_calls': items, 'disconnection_reason': 'agent_hangup', 'metadata': {},
            'from_number': phone, 'to_number': '+15125550000', 'direction': 'inbound'}


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix='lignd_replay_test_'))
        now = datetime.now(timezone.utc)
        local = now.astimezone(ZoneInfo(TZ))
        day = (local + timedelta(days=3)).date()
        md = f'{day:%B} {day.day}'
        at = lambda h: datetime.combine(day, datetime.min.time(), ZoneInfo(TZ)).replace(hour=h)
        call_start = now - timedelta(days=1)
        added_old, added_call = (now - timedelta(days=10)).isoformat(), (call_start + timedelta(seconds=60)).isoformat()

        contacts = {f'ct_{i}': {'id': f'ct_{i}', 'locationId': LOC, 'phone': f'+1512555{1000 + i:04d}', 'firstName': f'P{i}'}
                    for i in range(1, 7)}
        appt = lambda aid, ct, start, added: {'id': aid, 'calendarId': CAL, 'contactId': ct, 'startTime': start.isoformat(),
                                              'appointmentStatus': 'confirmed', 'title': 'Cleaning', 'dateAdded': added}
        appts = {
            'appt_1': appt('appt_1', 'ct_1', at(10), added_call),
            # the agent sent 10 AM clinic time, the calendar stored 10 AM UTC: 6 hours early in Chicago
            'appt_2': appt('appt_2', 'ct_2', at(10).replace(tzinfo=timezone.utc), added_call),
            'appt_3old': appt('appt_3old', 'ct_3', at(9) - timedelta(days=1), added_old),
            'appt_3new': appt('appt_3new', 'ct_3', at(14), added_call),
            'appt_4': appt('appt_4', 'ct_4', at(11), added_call),
        }
        world = {'locations': {LOC: {'id': LOC, 'name': 'Replay Dental', 'timezone': TZ}}, 'contacts': contacts,
                 'appointments': appts, 'tasks': {}, 'conversations': {},
                 'calendars': [{'id': CAL, 'locationId': LOC, 'name': 'Appointments', 'slotDuration': 30}]}
        (cls.tmp / 'hl.json').write_text(json.dumps(world))

        book = lambda ct, h, aid: {1: [{'name': 'book_appointment', 'args': {'contactId': ct, 'calendarId': CAL,
                                                                             'startTime': at(h).isoformat()}, 'result': {'id': aid}}]}
        hello = ('agent', 'Thanks for calling, how can I help?')
        calls = [
            retell_call('rp_ok', call_start, [hello, ('user', f"I'd like a cleaning on {md} at 10 AM."),
                                             ('agent', f"You're booked for {md} at 10 AM.")], book('ct_1', 10, 'appt_1'), contacts['ct_1']['phone']),
            retell_call('rp_tz', call_start, [hello, ('user', f"I'd like a cleaning on {md} at 10 AM."),
                                             ('agent', f"You're booked for {md} at 10 AM.")], book('ct_2', 10, 'appt_2'), contacts['ct_2']['phone']),
            retell_call('rp_resched', call_start, [hello, ('user', f'I need to reschedule my appointment to {md} at 2 PM.'),
                                                  ('agent', f"Done, I've moved your appointment to {md} at 2 PM.")],
                        {1: [{'name': 'reschedule_appointment', 'args': {'appointmentId': 'appt_3old', 'contactId': 'ct_3', 'calendarId': CAL,
                                                                        'startTime': at(14).isoformat()}, 'result': {'id': 'appt_3new'}}]},
                        contacts['ct_3']['phone']),
            retell_call('rp_text', call_start, [hello, ('user', f"I'd like a cleaning on {md} at 11 AM."),
                                               ('agent', f"You're booked for {md} at 11 AM. You'll get a text confirmation.")],
                        book('ct_4', 11, 'appt_4'), contacts['ct_4']['phone']),
            retell_call('rp_other_agent', call_start, [hello, ('user', 'Hi')], {}, contacts['ct_5']['phone'], agent='agent_someone_else'),
            retell_call('rp_too_old', now - timedelta(days=40), [hello, ('user', 'Hi')], {}, contacts['ct_6']['phone']),
        ]
        (cls.tmp / 'calls.json').write_text(json.dumps({'items': calls}))
        (cls.tmp / 'partner.json').write_text(json.dumps({
            'name': 'Replay Dental', 'timezone': TZ, 'agent_ids': [AGENT],
            'records': {'system': 'highlevel', 'location_id': LOC, 'calendars': [CAL], 'token_env': 'HL_TOKEN'},
            'policy': {'deliverable_promises': ['sms_confirmation', 'callback']}}))

        cls.port = free_port()
        cls.env = {**os.environ, 'MOCK_HL_DATA': str(cls.tmp / 'hl.json'), 'MOCK_HL_TOKEN': TOKEN,
                   'HIGHLEVEL_BASE': f'http://127.0.0.1:{cls.port}', 'HL_TOKEN': TOKEN}
        cls.env.pop('DATABASE_URL', None)
        cls.mock = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'eval.mock_highlevel:app', '--port', str(cls.port),
                                     '--log-level', 'warning'], cwd=ROOT, env=cls.env)
        for _ in range(60):
            try:
                urllib.request.urlopen(f'http://127.0.0.1:{cls.port}/__stats', timeout=1)
                break
            except Exception:
                time.sleep(0.25)

    @classmethod
    def tearDownClass(cls):
        cls.mock.terminate()
        cls.mock.wait(timeout=10)

    def replay(self, *extra, env=None):
        out = self.tmp / f'report_{len(extra)}_{time.time_ns()}.json'
        p = subprocess.run([sys.executable, '-m', 'eval.replay', '--config', str(self.tmp / 'partner.json'), '--pace', '0',
                            '--out', str(out), *extra], cwd=ROOT, env=env or self.env, capture_output=True, text=True, timeout=120)
        return p, (json.loads(out.read_text()) if out.exists() else None)

    def by_call(self, report):
        return {c['call_id']: c for c in report['calls']}

    def test_full_replay_sorts_each_failure(self):
        p, rep = self.replay('--calls', str(self.tmp / 'calls.json'))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('connection: OK', p.stdout)
        self.assertEqual(rep['calls_read'], 6)
        self.assertEqual(rep['calls_replayed'], 4)
        self.assertEqual(rep['skipped'], {'older than --since-days': 1, 'agent not registered to a client': 1})
        calls = self.by_call(rep)

        ok = calls['rp_ok']['commitments']
        self.assertEqual([(c['type'], c['state']) for c in ok], [('booking', 'verified')])

        tz = next(c for c in calls['rp_tz']['commitments'] if c['type'] == 'booking')
        self.assertNotEqual(tz['state'], 'verified')
        self.assertEqual(tz['bucket'], 'timezone')
        self.assertIn('6 h earlier', tz['hint'])

        rs = next(c for c in calls['rp_resched']['commitments'] if c['type'] == 'booking')
        self.assertEqual((rs['action'], rs['state']), ('reschedule', 'contradicted'))
        self.assertIn('still active', rs['reason'])
        self.assertEqual(rs['bucket'], 'old_not_cancelled')

        text = {c['type']: c for c in calls['rp_text']['commitments']}
        self.assertEqual(text['booking']['state'], 'verified')
        self.assertIn('message_promised', text)
        self.assertNotEqual(text['message_promised']['state'], 'verified')
        self.assertEqual(text['message_promised']['bucket'], 'text_not_sent')

        self.assertIn('off by whole hours (timezone?)', p.stdout)

    def test_bad_token_stops_before_any_call(self):
        p, rep = self.replay('--calls', str(self.tmp / 'calls.json'), env={**self.env, 'HL_TOKEN': 'expired-token'})
        self.assertEqual(p.returncode, 2)
        self.assertIn('connection: FAILED', p.stdout)
        self.assertIsNone(rep)

    def test_check_only(self):
        p, rep = self.replay('--check-only')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('connection: OK', p.stdout)

    def test_missing_token_variable_is_named(self):
        env = {k: v for k, v in self.env.items() if k != 'HL_TOKEN'}
        p, _ = self.replay('--check-only', env=env)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('HL_TOKEN is not set', p.stderr + p.stdout)

    def test_input_formats(self):
        sys.path.insert(0, str(ROOT))
        from eval.replay import _payloads
        call = json.loads((self.tmp / 'calls.json').read_text())['items'][0]
        self.assertEqual(len(_payloads(call)), 1)                                   # Retell call object
        self.assertEqual(len(_payloads({'event': 'call_analyzed', 'call': call})), 1)  # Retell webhook payload
        self.assertEqual(len(_payloads([call, call])), 2)                           # a bare list
        self.assertEqual(len(_payloads({'calls': [call]})), 1)                      # a wrapped export
        vapi = {'message': {'type': 'end-of-call-report', 'call': {'id': 'v1', 'assistantId': 'asst_1'},
                            'artifact': {'messages': [{'role': 'user', 'message': 'hi'}]}}}
        out = _payloads(vapi)
        self.assertEqual(out[0]['source'], 'vapi')
        self.assertEqual(_payloads({'message': {'type': 'status-update'}}), [])     # not a finished call


if __name__ == '__main__':
    unittest.main()
