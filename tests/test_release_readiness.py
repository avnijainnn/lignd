"""Private release regressions for queue recovery, scoped calendar evidence and retention."""
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from app import assurance, crypto, onboarding, pipeline, verify, worker
from app.db import advance, dumps, iso, now
from app.timeparse import to_utc
from app.integrations.records import GoogleCalendar
from test_assurance import ScreenBase, live_row
from test_v2 import THU_10, THU_11_LOCAL, items, payload


class ReleaseReadinessTests(ScreenBase):
    def setUp(self):
        super().setUp()
        self.approve(at=now() - timedelta(days=1))
        self.owner = self.db.one('SELECT * FROM users WHERE agency_id=?', self.aid)
        self.client.post('/login', data={'csrf': self.csrf('/login'), 'email': self.owner['email'],
                                        'password': 'password-123'})

    def test_exhausted_call_is_visible_and_operator_can_replay_once(self):
        cid = pipeline.ingest(self.db, self.aid, payload('call_ended'))['call_id']
        for _ in range(5):
            job, = worker.claim(self.db)
            worker._fail(self.db, job, RuntimeError('temporary analysis failure'))
            advance(minutes=31)
        self.assertEqual(pipeline.call_state(self.db, cid)['coverage'], 'processing_failed')
        self.assertIn(f'href="/calls/{cid}"', self.client.get('/').text)
        path = f'/calls/{cid}'
        self.assertIn('Replay analysis', self.client.get(path).text)
        self.assertEqual(self.client.post(path + '/replay', data={}).status_code, 403)
        csrf = self.csrf(path)
        for _ in range(2):
            self.assertEqual(self.client.post(path + '/replay', data={'csrf': csrf}, follow_redirects=False).status_code, 303)
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM audit_log WHERE action='call.replayed'"), 1)
        self.assertEqual(worker.tick(self.db), 1)
        self.assertFalse(pipeline.needs_assessment(pipeline.call_state(self.db, cid)))
        self.assertNotIn('Replay analysis', self.client.get(path).text)
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM call_snapshots WHERE call_id=?', cid), 1)

    def test_concurrent_replay_requests_create_one_queue_entry(self):
        cid = pipeline.ingest(self.db, self.aid, payload('call_ended'))['call_id']
        call = self.db.one('SELECT * FROM calls WHERE id=?', cid)
        self.db.run("UPDATE jobs SET attempts=5, done=1 WHERE kind='process' AND ref_id=?", cid)

        def replay(_):
            try:
                return worker.replay(self.db, call, 'test operator')
            finally:
                self.db.conn.close()

        with ThreadPoolExecutor(max_workers=6) as threads:
            self.assertEqual(sum(threads.map(replay, range(6))), 1)
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM jobs WHERE done=0 AND kind='process' AND ref_id=?", cid), 1)

    def test_stalled_worker_and_overdue_queue_are_distinct_from_web_liveness(self):
        worker.tick(self.db)
        self.assertEqual(self.client.get('/health').status_code, 200)
        started = now()
        with mock.patch.dict('os.environ', {'LIGND_SMTP_URL': ''}):
            advance(minutes=3)
            self.assertEqual(self.client.get('/live').status_code, 200)
            health = self.client.get('/health')
            self.assertEqual((health.status_code, health.json()['worker']), (503, 'stale'))
            for _ in range(2):
                worker.check_health_alert(self.db, 'ops@example.test', started_at=started)
            self.assertEqual(self.db.val("SELECT COUNT(*) FROM outbox WHERE kind='worker_alert'"), 1)
            worker.tick(self.db)
            worker.check_health_alert(self.db, 'ops@example.test', started_at=started)
            self.assertEqual(self.client.get('/health').status_code, 200)
            self.db.insert('jobs', agency_id=self.aid, kind='process', ref_id=-1, stage='test',
                           run_at=iso(now() - timedelta(minutes=11)))
            backlog = self.client.get('/health')
            self.assertEqual((backlog.status_code, backlog.json()['worker']), (503, 'backlogged'))
            worker.check_health_alert(self.db, 'ops@example.test', started_at=started)
            self.assertEqual(self.db.val("SELECT COUNT(*) FROM outbox WHERE kind='worker_alert'"), 2)

    def test_multiple_independent_actions_keep_their_own_identity_and_evidence(self):
        client = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        for appointment, status, start in (('old', 'cancelled', THU_10), ('moved', 'booked', THU_11_LOCAL),
                                            ('new', 'booked', THU_10)):
            live_row(self.db, client, appointment, status=status, start=iso(to_utc(start, client['timezone'])))
        turns = items(('C', 'Can I book a cleaning Thursday at 10am?'), ('A', 'One moment.'),
                      ('T', 'cancel_appointment', {'appointmentId': 'old', 'contactId': 'c1'}, {'success': True}),
                      ('T', 'cancel_appointment', {'appointmentId': 'old', 'contactId': 'c1'}, {'success': True}),
                      ('T', 'reschedule_appointment', {'appointmentId': 'moved', 'contactId': 'c1',
                                                       'newStartTime': THU_11_LOCAL}, {'success': True}),
                      ('T', 'cancel_appointment', {'contactId': 'c1'}, {'success': True}),
                      ('T', 'book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, {'id': 'new'}),
                      ('A', "You're booked for Thursday at 10am."))
        cid = pipeline.ingest(self.db, self.aid, payload('call_ended', transcript=turns))['call_id']
        worker.tick(self.db)
        findings = self.db.all("SELECT * FROM findings WHERE call_id=? AND type='booking'", cid)
        self.assertEqual(len(findings), 4)
        for row in findings:
            promise = row.j('promised')
            checked = verify.check(self.db, row['id'], 'final')
            self.assertEqual(checked['state'], 'verified' if promise['appointment_id'] else 'unknown', checked['reason'])

    def test_google_setup_saves_one_calendar_and_shows_provider_evidence(self):
        calendar = 'test@group.calendar.google.com'
        self.db.update('clients', {'id': self.cid}, is_sandbox=0,
                       record_config=dumps({'system': 'google_calendar', 'token_enc': crypto.encrypt('fixture')}))
        setup = f'/setup/waiting?client_id={self.cid}'
        ret = self.client.post(setup, data={'csrf': self.csrf(setup), 'action': 'save_google',
                                             'google_calendar_id': calendar, 'timezone': 'America/Chicago'})
        self.assertEqual(ret.status_code, 200)
        client = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        self.assertEqual(onboarding.calendar_ids(client), [calendar])
        self.assertEqual(client.j('record_config')['calendar_id'], calendar)
        self.assertNotIn('fixture</', ret.text)
        agent = mock.Mock()
        agent.agent_snapshot.return_value = {'agent_id': client['retell_agent_id'], 'version': '14'}
        with mock.patch('app.pipeline.agent_api', return_value=(agent, 'Retell')),                 mock.patch.object(GoogleCalendar, '_get', return_value=None):
            self.assertEqual(onboarding.client_diagnostic(self.db, client, probe=True)['checks']['location']['status'], 'error')

        def google_read(path, params=None):
            if path == '':
                return {'id': calendar, 'summary': 'Test', 'timeZone': client['timezone']}
            return {'items': [event]} if path == '/events' else event

        event = {'id': 'apt_a', 'start': {'dateTime': THU_10}, 'status': 'confirmed',
                 'attendees': [{'email': 'caller@example.test'}]}
        self.approve(agent_version='14')
        advance(minutes=6)
        started = now()
        advance(minutes=5)
        transcript = items(('C', 'Please book a cleaning on Thursday at 10am.'),
                           ('T', 'book_appointment', {'startTime': THU_10, 'contactId': 'email:caller@example.test'}, {'id': 'apt_a'}),
                           ('A', "You're booked for Thursday at 10am."))
        cid = pipeline.ingest(self.db, self.aid, payload('call_analyzed', transcript=transcript, started=started))['call_id']
        pipeline.process_call(self.db, cid)
        fid = self.db.val("SELECT id FROM findings WHERE call_id=? AND type='booking'", cid)
        with mock.patch('app.pipeline.agent_api', return_value=(agent, 'Retell')),                 mock.patch.object(GoogleCalendar, '_get', side_effect=google_read):
            self.assertEqual(onboarding.client_diagnostic(self.db, client, probe=True)['checks']['timezone']['status'], 'ok')
            finding = verify.check(self.db, fid, 'final')
            self.assertEqual(finding['state'], 'verified', finding['reason'])
        self.assertEqual(assurance.evidence(self.db, client, finding)['read_source'], 'google_calendar')
        client = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        self.assertTrue(onboarding.client_diagnostic(self.db, client)['complete'])
        changed = dict(client.j('record_config'), calendar_id='unapproved@example.test')
        self.db.update('clients', {'id': self.cid}, record_config=dumps(changed))
        self.assertEqual(verify.check(self.db, fid, 'manual_final')['state'], 'unknown')

    def test_retention_purges_raw_payload_and_preserves_verification_evidence(self):
        client = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        self.db.update('clients', {'id': self.cid}, retention_days=1)
        live_row(self.db, client)
        cid = pipeline.ingest(self.db, self.aid, payload('call_ended'))['call_id']
        worker.tick(self.db)
        fid = self.db.val("SELECT id FROM findings WHERE call_id=? AND type='booking'", cid)
        verify.check(self.db, fid, 'final')
        obs = self.db.val('SELECT fields FROM observations WHERE finding_id=? ORDER BY id DESC LIMIT 1', fid)
        advance(days=2)
        fresh = pipeline.ingest(self.db, self.aid, payload('call_ended', 'fresh'))['call_id']
        worker.tick(self.db)
        self.assertIsNone(self.db.val('SELECT payload_enc FROM webhook_inbox WHERE call_id=?', cid))
        self.assertIsNotNone(self.db.val('SELECT purged_at FROM webhook_inbox WHERE call_id=?', cid))
        self.assertIsNotNone(self.db.val('SELECT payload_enc FROM webhook_inbox WHERE call_id=?', fresh))
        self.assertTrue(self.db.val('SELECT transcript FROM calls WHERE id=?', cid))
        self.assertIn('selected_record', obs)
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM observations WHERE finding_id=? AND fields=?', fid, obs), 1)
