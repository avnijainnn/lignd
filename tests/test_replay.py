"""eval.replay end to end: a real replay process against the local HighLevel stand-in, over HTTP.

One call per thing a 30-day replay must sort correctly: a booking that landed, a booking shifted by whole hours
(timezone), a reschedule that left the old appointment active, a promised text that was never sent, a call from an
agent that isn't in the config, and a call older than the window. Plus a bad token, which must stop the run.
"""
from __future__ import annotations

import csv
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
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
        tmp = tempfile.TemporaryDirectory(prefix='lignd_replay_test_')
        cls.addClassCleanup(tmp.cleanup)
        cls.tmp = Path(tmp.name)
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

    def replay(self, *extra, env=None, config=None, script=None):
        out = self.tmp / f'report_{len(extra)}_{time.time_ns()}.json'
        partner = self.tmp / 'partner.json'
        if config is not None:
            partner = self.tmp / 'custom.json'
            partner.write_text(json.dumps(config))
        work = Path(tempfile.mkdtemp(dir=self.tmp))
        args = ['-c', script] if script else ['-m', 'eval.replay']
        p = subprocess.run([sys.executable, *args, '--config', str(partner), '--pace', '0', '--out', str(out), *extra],
                           cwd=ROOT, env={**(env or self.env), 'TMPDIR': str(work)}, capture_output=True, text=True, timeout=120)
        if '--keep-db' in extra and p.returncode == 0 and '--check-only' not in extra:
            self.assertEqual(len(list(work.glob('lignd_replay_*/replay.db'))), 1)
        else:
            self.assertEqual(list(work.glob('lignd_replay_*')), [], p.stderr)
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
        offset = datetime.fromisoformat(tz['promised_start']).astimezone(ZoneInfo(TZ)).utcoffset()
        self.assertIn(f'{int(-offset.total_seconds() / 3600)} h earlier', tz['hint'])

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
        # If the export is opened before preflight, this would fail with FileNotFoundError.
        p, rep = self.replay('--calls', str(self.tmp / 'missing.json'), env={**self.env, 'HL_TOKEN': 'expired-token'})
        self.assertEqual(p.returncode, 2)
        self.assertIn('connection: FAILED', p.stdout)
        self.assertIsNone(rep)

    def test_check_only(self):
        p, rep = self.replay('--check-only')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('connection: OK', p.stdout)

    def test_bad_calendar_and_timezone_fail_before_replay(self):
        for calendars, tz, errors in (
            ([CAL, 'wrong'], 'UTC', ['wrong', TZ, 'UTC']),
            ([], TZ, ['at least one calendar']),
            ([CAL, {}], TZ, ['needs an ID']),
            ([CAL], 'Not/AZone', ['IANA timezone']),
        ):
            with self.subTest(calendars=calendars, tz=tz):
                cfg = json.loads((self.tmp / 'partner.json').read_text())
                cfg['records']['calendars'] = calendars
                cfg['timezone'] = tz
                p, rep = self.replay('--calls', str(self.tmp / 'calls.json'), config=cfg)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn('connection: FAILED', p.stdout)
                for error in errors:
                    self.assertIn(error, p.stdout)
                self.assertIsNone(rep)

    def test_google_requires_matching_permanent_id_and_timezone(self):
        cfg = json.loads((self.tmp / 'partner.json').read_text())
        cfg['records'] = {'system': 'google_calendar', 'calendar_id': 'test@example.test', 'token_env': 'HL_TOKEN'}
        script = """
from eval import replay
from app.integrations.records import GoogleCalendar
GoogleCalendar._get = lambda self, path: {'id': 'test@example.test', 'timeZone': 'America/Chicago'}
raise SystemExit(replay.main())
"""
        p, _ = self.replay('--check-only', config=cfg, script=script)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        for calendar, tz in [('primary', TZ), ('other@example.test', TZ), ('test@example.test', 'UTC')]:
            cfg['records']['calendar_id'], cfg['timezone'] = calendar, tz
            p, _ = self.replay('--check-only', config=cfg, script=script)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)

    def test_non_calendar_adapter_retains_ping_only(self):
        from app.db import Row
        from eval.replay import preflight
        db = mock.Mock()
        db.one.return_value = Row(record_config='{"system":"calcom"}')
        with mock.patch('app.integrations.highlevel.crm_for') as factory:
            ok, detail = preflight(db, 1)
            self.assertTrue(ok)
            self.assertIn('Connectivity only', detail)
            factory.return_value.ping.assert_called_once()

    def test_review_gate_does_not_promote_a_held_verdict(self):
        # A second reader did not see the confirmation. Use the real vote, verification and report paths.
        script = """
from eval import replay
from app import config, extract
config.EXTRACTOR, config.EXTRACT_MODE = 'openai', 'vote'
extract.llm_extract = lambda *args: extract.Commitment(status='none')
raise SystemExit(replay.main())
"""
        p, rep = self.replay('--calls', str(self.tmp / 'calls.json'), script=script)
        self.assertEqual(p.returncode, 0, p.stderr)
        for key in ('rp_ok', 'rp_resched'):
            item = self.by_call(rep)[key]['commitments'][0]
            self.assertEqual((item['state'], item['bucket']), ('needs_review', 'needs_review'))
            self.assertIn('Held for review', item['reason'])
        self.assertNotIn('verified', rep['outcomes'])
        # The separate missing text is still a genuine contradiction.
        self.assertEqual(rep['outcomes'].get('contradicted'), 1)
        self.assertEqual(rep['not_verified_by_cause']['text_not_sent'], 1)
        self.assertEqual(rep['not_verified_by_cause']['needs_review'], rep['outcomes']['needs_review'])
        self.assertIn('awaiting human review', p.stdout)

    def test_limit_and_rejected_inputs_reconcile(self):
        path = self.tmp / 'mixed.json'
        items = json.loads((self.tmp / 'calls.json').read_text())['items']
        path.write_text(json.dumps([items[0], items[0], {}, *items[1:]]))
        for limit in (0, 3):
            p, rep = self.replay('--calls', str(path), '--limit', str(limit))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(rep['calls_read'], 8)
            self.assertEqual(rep['calls_replayed'], max(0, limit - 1))
            self.assertEqual(rep['skipped']['over --limit'], 6 - limit)
            self.assertEqual(rep['skipped']['unsupported input'], 1)
            self.assertEqual(rep['calls_skipped'], sum(rep['skipped'].values()))
            self.assertEqual(rep['calls_read'], rep['calls_replayed'] + rep['calls_skipped'])
            self.assertIn(f"{rep['calls_skipped']} skipped", p.stdout)

    def test_missing_retell_ids_and_failed_detail_are_counted(self):
        from eval.replay import fetch_retell
        skipped = Counter()
        with mock.patch('app.http.post') as post, mock.patch('app.http.get') as get:
            post.return_value.status_code = 200
            post.return_value.json.side_effect = [
                {'items': [None, {}, {'call_id': ' '}], 'has_more': True, 'pagination_key': 'page2'},
                {'items': [{'call_id': 'unavailable'}, {'call_id': 'available'}]},
            ]
            ok = mock.Mock(status_code=200)
            ok.json.return_value = {'call_id': 'available'}
            get.side_effect = [mock.Mock(status_code=404), ok]
            calls = fetch_retell([AGENT], 1, 'fixture', 0, skipped)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(calls, [{'call_id': 'available'}])
        self.assertEqual(skipped, {'Retell call missing ID': 3, 'Retell call unavailable': 1})
        self.assertEqual(len(calls) + sum(skipped.values()), 5)

    def test_keep_db_requires_a_successful_replay(self):
        p, _ = self.replay('--check-only', '--keep-db')
        self.assertEqual(p.returncode, 0)
        p, _ = self.replay('--calls', str(self.tmp / 'missing.json'), '--keep-db')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('FileNotFoundError', p.stderr)
        p, _ = self.replay('--calls', str(self.tmp / 'calls.json'), '--limit', '1', '--keep-db')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('Throwaway database kept', p.stdout)

    def test_redacted_csv_links_to_private_report_and_preserves_both_slots(self):
        path = self.tmp / 'booking-exceptions.csv'
        p, rep = self.replay('--calls', str(self.tmp / 'calls.json'), '--exceptions-csv', str(path))
        self.assertEqual(p.returncode, 0, p.stderr)
        with path.open(newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 2)
        refs = {c['call_id']: c['commitments'][0]['finding_ref'] for c in rep['calls']}
        move = next(row for row in rows if row['finding_ref'] == refs['rp_resched'])
        self.assertEqual((move['reason'], move['original_slot']), ('Both slots active', 'still_active'))
        self.assertTrue(move['original_start_utc'] and move['observed_start_utc'] and move['next_step'])
        self.assertNotEqual(move['original_start_utc'], move['observed_start_utc'])
        historical = next(row for row in rows if row['finding_ref'] == refs['rp_tz'])
        self.assertEqual((historical['status'], historical['reason']), ('unknown', 'Original outcome unavailable'))
        for value in ('ct_3', 'appt_3', 'rp_resched', 'Replay Dental', '1512555', 'agent_replay', 'cleaning'):
            self.assertNotIn(value, path.read_text())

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
