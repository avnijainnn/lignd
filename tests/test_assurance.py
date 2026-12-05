"""Release regressions for appointment evidence, client setup and the private skill API."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import mock

from app import accounts, assurance, manifest, onboarding, pipeline, verify, worker
from app.db import advance, dumps, iso, now
from app.integrations.highlevel import CRMError, HighLevelCRM
from test_lignd import Base, TZ
from test_selfserve import ScreenBase
from test_v2 import THU_10, items, payload


def booking(record='apt_a'):
    return items(('C', 'Can I book a cleaning on Thursday at 10am?'),
                 ('T', 'book_appointment', {'startTime': THU_10, 'contactId': 'c1', 'calendarId': 'cal'}, {'id': record}),
                 ('A', "You're booked for Thursday at 10am."))


def live_row(db, client, appt='apt_a', *, start=THU_10, status='confirmed', visible=None, calendar='cal', contact='c1'):
    from app.db import parse_iso
    if not db.one('SELECT id FROM sandbox_contacts WHERE client_id=? AND contact_id=?', client['id'], contact):
        db.insert('sandbox_contacts', agency_id=client['agency_id'], client_id=client['id'], contact_id=contact,
                  location_id=client['hl_location_id'] or f"sandbox-{client['id']}")
    db.insert('sandbox_appointments', agency_id=client['agency_id'], client_id=client['id'], appointment_id=appt,
              calendar_id=calendar, contact_id=contact, start_at=iso(parse_iso(start)), status=status,
              written_at=iso(visible or now()), created_at=iso(now()), updated_at=iso(now()))


class AppointmentEvidenceTests(Base):
    def setUp(self):
        super().setUp()
        policy = dict(manifest.DEFAULT_POLICY, allowed_actions=['book', 'cancel', 'reschedule'])
        self.approve(policy, at=now() - timedelta(days=1))
        self.c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)

    def ingest(self, name, transcript, event='call_analyzed', started=None):
        return pipeline.ingest(self.db, self.aid, payload(event, name, transcript, started=started))['call_id']

    def finding(self, call_id):
        return self.db.one("SELECT * FROM findings WHERE call_id=? AND type='booking' AND state<>'superseded'", call_id)

    def cancellation(self, name, args=None):
        transcript = items(('C', 'Please cancel my appointment for Thursday at 10 AM.'),
                           ('T', 'cancel_appointment', {'appointmentId': 'apt_old', 'contactId': 'c1'} if args is None else args,
                            {'status': 'cancelled'}),
                           ('A', 'Your appointment is cancelled.'))
        cid = self.ingest(name, transcript)
        pipeline.process_call(self.db, cid)
        f = self.finding(cid)
        self.assertEqual(f.j('promised')['action'], 'cancel')
        return f['id']

    def test_delayed_write_uses_schedule_and_never_opens_a_false_alarm(self):
        live_row(self.db, self.c, visible=now() + timedelta(minutes=12))
        cid = self.ingest('delayed', booking(), started=now() - timedelta(minutes=4))
        worker.tick(self.db)
        fid = self.finding(cid)['id']
        self.assertEqual(self.finding(cid)['state'], 'pending')
        self.assertEqual(assurance.recheck(self.db, self.c, fid, 'operator')['status'], 'pending')
        advance(minutes=3)
        worker.tick(self.db)
        self.assertEqual(self.finding(cid)['state'], 'pending')
        self.assertIsNone(self.db.val('SELECT id FROM cases WHERE finding_id=?', fid))
        advance(minutes=13)
        worker.tick(self.db)
        self.assertEqual(self.finding(cid)['state'], 'verified')
        self.assertIsNone(self.db.val('SELECT id FROM cases WHERE finding_id=?', fid))
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM jobs WHERE ref_id=? AND kind=? AND done=0', fid, 'recheck'), 0)

    def test_partial_search_ends_unknown_even_if_a_matching_record_already_arrived(self):
        live_row(self.db, self.c)
        cid = self.ingest('partial', booking(), started=now() - timedelta(minutes=4))
        pipeline.process_call(self.db, cid)
        fid = self.finding(cid)['id']
        with mock.patch('app.integrations.highlevel.SandboxCRM.contact_appointments', side_effect=CRMError('partial results', 'incomplete')):
            self.assertEqual(verify.check(self.db, fid, '2m')['state'], 'pending')
            out = verify.check(self.db, fid, 'final')
        self.assertEqual(out['state'], 'unknown')
        read = assurance.evidence(self.db, self.c, out)
        self.assertEqual(read['evidence_grade'], 'insufficient')
        self.assertIsNone(read['record'])
        self.assertEqual(read['case']['customer_contact'], 'unknown')

    def test_cancel_waits_then_confirms_only_the_named_records_status(self):
        live_row(self.db, self.c, 'apt_old')
        live_row(self.db, self.c, 'apt_other', status='cancelled')
        fid = self.cancellation('cancel-delay')
        self.assertEqual(verify.check(self.db, fid, '2m')['state'], 'pending')
        self.assertEqual(verify.check(self.db, fid, 'final')['state'], 'contradicted')
        self.db.update('sandbox_appointments', {'appointment_id': 'apt_old'}, status='cancelled')
        corrected = assurance.recheck(self.db, self.c, fid, 'operator')
        self.assertEqual(corrected['status'], 'verified')
        self.assertEqual(corrected['record']['id'], 'apt_old')
        self.assertEqual(corrected['case']['status'], 'fixed_awaiting_contact')
        self.assertEqual(corrected['case']['customer_contact'], 'needed')

    def test_cancel_missing_target_wrong_contact_and_noshow_are_unknown(self):
        live_row(self.db, self.c, 'apt_other', status='cancelled')
        for label, args in (
            ('no-id', {'contactId': 'c1'}),
            ('wrong-id', {'appointmentId': 'missing', 'contactId': 'c1'}),
            ('wrong-contact', {'appointmentId': 'apt_other', 'contactId': 'someone-else'}),
        ):
            with self.subTest(label=label):
                self.assertEqual(verify.check(self.db, self.cancellation(label, args), 'final')['state'], 'unknown')
        self.db.update('sandbox_appointments', {'appointment_id': 'apt_other'}, status='noshow')
        fid = self.cancellation('no-show', {'appointmentId': 'apt_other', 'contactId': 'c1'})
        self.assertEqual(verify.check(self.db, fid, 'final')['state'], 'unknown')

    def test_reschedule_reports_a_verified_new_slot_and_an_unreadable_original(self):
        live_row(self.db, self.c, 'apt_new')
        transcript = items(('C', 'Can I reschedule my appointment to Thursday at 10am?'),
                           ('T', 'reschedule_appointment', {'oldAppointmentId': 'apt_old', 'contactId': 'c1', 'newStartTime': THU_10},
                            {'id': 'apt_new'}),
                           ('A', "You're rescheduled for Thursday at 10am."))
        cid = self.ingest('move-missing', transcript)
        pipeline.process_call(self.db, cid)
        fid = self.finding(cid)['id']
        out = verify.check(self.db, fid, 'final')
        read = assurance.evidence(self.db, self.c, out)
        self.assertEqual((read['status'], read['record']['id'], read['original_slot']), ('unknown', 'apt_new', 'unknown'))
        live_row(self.db, self.c, 'apt_old', start='2026-10-30T15:00:00Z')
        self.assertEqual(assurance.recheck(self.db, self.c, fid, 'operator')['original_slot'], 'still_active')
        self.db.update('sandbox_appointments', {'appointment_id': 'apt_old'}, status='cancelled')
        read = assurance.recheck(self.db, self.c, fid, 'operator')
        self.assertEqual((read['status'], read['original_slot']), ('verified', 'cancelled'))
        self.assertEqual(read['original_record']['id'], 'apt_old')

    def test_tool_only_revision_replaces_current_verdict_and_retains_history(self):
        live_row(self.db, self.c, 'before', start='2026-10-29T16:00:00Z')
        live_row(self.db, self.c, 'after')
        cid = self.ingest('new-evidence', booking('before'))
        pipeline.process_call(self.db, cid)
        old = verify.check(self.db, self.finding(cid)['id'], 'final')
        self.assertEqual(old['state'], 'contradicted')
        old_read = self.db.val('SELECT id FROM observations WHERE finding_id=?', old['id'])
        self.assertEqual(self.ingest('new-evidence', booking('after')), cid)
        self.assertEqual(assurance.evidence(self.db, self.c, old)['status'], 'pending')
        self.assertEqual(assurance.outcome_counts(self.db, self.aid, client_id=self.cid)['contradicted'], 0)
        worker.tick(self.db)
        replacement = self.finding(cid)
        self.assertEqual(replacement.j('promised')['appointment_id'], 'after')
        self.db.update('sandbox_appointments', {'appointment_id': 'before'}, status='cancelled')
        self.assertEqual(verify.check(self.db, replacement['id'], 'final')['state'], 'verified')
        old = self.db.one('SELECT * FROM findings WHERE id=?', old['id'])
        self.assertEqual((old['state'], old['prior_state'], old['superseded_by']), ('superseded', 'contradicted', replacement['id']))
        self.assertEqual(self.db.val('SELECT id FROM observations WHERE finding_id=?', old['id']), old_read)
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM commitment_revisions WHERE call_id=?', cid), 1)
        self.assertEqual(assurance.outcome_counts(self.db, self.aid, client_id=self.cid),
                         {'verified': 1, 'pending': 0, 'unknown': 0, 'contradicted': 0})

    def test_obsolete_prepared_work_cannot_commit_after_newer_ingest(self):
        cid = self.ingest('racing', booking('before'), event='call_ended')
        old_work = pipeline.prepare_call(self.db, cid)
        self.ingest('racing', booking('after'))
        self.assertEqual(pipeline.process_call(self.db, cid, prepared=old_work)['status'], 'skipped')
        self.assertIsNone(self.finding(cid))
        worker.tick(self.db)
        self.assertEqual(self.finding(cid).j('promised')['appointment_id'], 'after')

    def test_concurrent_webhook_retries_schedule_one_assessment(self):
        p = payload('call_analyzed', 'same-delivery')
        with ThreadPoolExecutor(max_workers=6) as pool:
            result = list(pool.map(lambda _: pipeline.ingest(self.db, self.aid, p)['status'], range(12)))
        self.assertEqual(result.count('ingested'), 1)
        self.assertEqual(result.count('duplicate'), 11)
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM jobs WHERE kind='process'"), 1)

    def test_legacy_stale_rows_receive_one_migration_job(self):
        cid = self.ingest('legacy-stale', booking('before'), event='call_ended')
        pipeline.process_call(self.db, cid)
        self.ingest('legacy-stale', booking('after'))
        self.db.run("DELETE FROM jobs WHERE kind='process' AND stage='revision-2'")
        self.db.update('call_state', {'call_id': cid}, coverage='newer_snapshot_after_processing')
        self.db.init()
        self.db.init()
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM jobs WHERE ref_id=? AND kind='process' AND stage='revision-2'", cid), 1)
        worker.tick(self.db)
        self.assertEqual(self.finding(cid).j('promised')['appointment_id'], 'after')

    def test_analysis_only_delivery_preserves_transcript_and_booking_evidence(self):
        cid = self.ingest('sparse-after', booking(), event='call_ended')
        pipeline.process_call(self.db, cid)
        self.ingest('sparse-after', [], event='call_analyzed')
        worker.tick(self.db)
        self.assertEqual(self.finding(cid).j('promised')['appointment_id'], 'apt_a')
        self.assertEqual(pipeline.latest_snapshot(self.db, cid)['revision'], 2)
        cid = self.ingest('sparse-before', [], event='call_analyzed')
        self.ingest('sparse-before', booking(), event='call_ended')
        worker.tick(self.db)
        self.assertEqual(self.finding(cid).j('promised')['appointment_id'], 'apt_a')


class SetupAndSkillTests(ScreenBase):
    def setUp(self):
        super().setUp()
        self.approve(at=now() - timedelta(days=1))
        self.c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        self.other = self.add_client()
        self.owner = self.db.one('SELECT * FROM users WHERE agency_id=?', self.aid)
        self.client.post('/login', data={'csrf': self.csrf('/login'), 'email': self.owner['email'],
                                        'password': 'password-123'}, follow_redirects=False)
        self.setup_url = f'/setup/waiting?client_id={self.cid}'
        self.access_url = f'/clients/{self.cid}/assurance'
        self.root = '/api/v1/assurance/clients'
        self.api = f'{self.root}/{self.cid}'

    def checked_call(self, name='first', *, check=False):
        started = now()
        advance(minutes=5)
        r = pipeline.ingest(self.db, self.aid, payload('call_analyzed', name, booking(), started=started))
        cid = r['call_id']
        worker.tick(self.db)
        fid = self.db.val("SELECT id FROM findings WHERE call_id=? AND type='booking'", cid)
        if check:
            verify.check(self.db, fid, 'final')
        return cid, fid

    def issue(self):
        import re
        r = self.client.post(self.access_url, data={'csrf': self.csrf(self.access_url), 'action': 'issue'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers['cache-control'], 'no-store')
        return {'Authorization': 'Bearer ' + re.search(r'<code class="mono wrap">(lga_[\w-]+)</code>', r.text).group(1)}

    def test_setup_milestones_are_distinct_and_scoped_to_the_selected_client(self):
        self.client.post(self.setup_url, data={'csrf': self.csrf(self.setup_url), 'action': 'probe'})
        self.assertIn('Connection check for Bright Smile', self.client.get(self.setup_url).text)
        _, headers_expiry = assurance.issue_token(self.db, self.c, self.owner)
        self.assertGreater(headers_expiry, iso(now()))
        other = accounts.create_client(self.db, self.aid, name='Other location', retell_agent_id='agent_2',
                                       timezone=TZ, sandbox=True, calendars=[{'id': 'cal'}])
        p = payload('call_ended', 'other-call')
        p['call']['agent_id'] = 'agent_2'
        pipeline.ingest(self.db, self.aid, p)
        status_url = f'/setup/status.json?client_id={self.cid}'
        self.assertIsNone(self.client.get(status_url).json()['first_received_call'])
        self.assertEqual(self.client.get(f'/setup/status.json?client_id={other}').json()['name'], 'Other location')
        self.assertEqual(self.client.get(f'/setup/waiting?client_id={self.other}').status_code, 404)
        live_row(self.db, self.c)
        cid, fid = self.checked_call()
        d = self.client.get(status_url).json()
        self.assertEqual(d['first_received_call']['id'], cid)
        self.assertIsNone(d['first_verified_outcome'])
        verify.check(self.db, fid, 'final')
        d = self.client.get(status_url).json()
        self.assertTrue(d['complete'], d)
        self.assertEqual(d['first_verified_outcome']['finding_id'], fid)

    def test_live_location_probe_reports_missing_location_calendar_and_timezone(self):
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.other)
        agent = mock.Mock()
        agent.agent_snapshot.return_value = {'agent_id': c['retell_agent_id'], 'version': '1'}
        with mock.patch('app.pipeline.agent_api', return_value=(agent, 'Retell')):
            d = onboarding.client_diagnostic(self.db, c, probe=True)
            self.assertIn('location ID', d['checks']['location']['detail'])
            self.db.update('clients', {'id': c['id']}, hl_location_id='loc-x', calendars=dumps([{'id': 'wanted'}]), timezone='UTC')
            c = self.db.one('SELECT * FROM clients WHERE id=?', c['id'])
            with mock.patch('app.integrations.highlevel.crm_for', return_value=HighLevelCRM('fake', 'loc-x', 'UTC')):
                with mock.patch.object(HighLevelCRM, '_get', return_value=None):
                    d = onboarding.client_diagnostic(self.db, c, probe=True)
                    self.assertIn('loc-x could not be read', d['checks']['location']['detail'])
                with mock.patch.object(HighLevelCRM, '_get', side_effect=[{'location': {'id': 'loc-x', 'timezone': TZ}},
                                                                         {'calendars': [{'id': 'other'}]}]):
                    d = onboarding.client_diagnostic(self.db, c, probe=True)
                    self.assertEqual(d['checks']['location']['status'], 'ok')
                    self.assertIn('wanted', d['checks']['calendars']['detail'])
                    self.assertIn(TZ, d['checks']['timezone']['detail'])

    def test_api_and_operator_page_share_verdict_then_skill_recheck_verifies_correction(self):
        live_row(self.db, self.c, start='2026-10-29T16:00:00Z')
        _, fid = self.checked_call(check=True)
        headers = self.issue()
        url, web = f'{self.api}/findings/{fid}', f'/findings/{fid}'
        d = self.client.get(url, headers=headers).json()
        self.assertEqual(d['status'], 'contradicted')
        self.assertTrue(d['caller_request'])
        self.assertTrue(d['agent_promise'])
        for part in ('data-outcome="contradicted"', 'Caller request', 'Agent promise', 'Record observed', 'Recheck'):
            self.assertIn(part, self.client.get(web).text)
        self.assertEqual(self.client.get(f'{self.api}/appointments', headers=headers).json()['counts']['contradicted'], 1)
        self.db.update('sandbox_appointments', {'appointment_id': 'apt_a'}, start_at='2026-10-29T15:00:00.000000Z')
        advance(minutes=60)
        d = self.client.post(url, headers=headers).json()
        self.assertEqual(d['status'], 'verified')
        self.assertEqual(d['case']['status'], 'fixed_awaiting_contact')
        self.assertIn('data-outcome="verified"', self.client.get(web).text)
        self.assertIn('Calendar correction verified', self.client.get(web).text)
        self.assertEqual(self.client.get(f'{self.api}/appointments', headers=headers).json()['counts']['verified'], 1)
        self.assertEqual(self.client.post(web + '/recheck').status_code, 403)
        self.assertEqual(self.client.post(web + '/recheck', data={'csrf': self.csrf(web)}, follow_redirects=False).status_code, 303)

    def test_private_token_limits_findings_client_expiry_rotation_and_reset(self):
        other = accounts.create_client(self.db, self.aid, name='Secret clinic', retell_agent_id='secret-agent', timezone=TZ, sandbox=True)
        p = payload('call_ended', 'secret')
        p['call']['agent_id'] = 'secret-agent'
        cid = pipeline.ingest(self.db, self.aid, p)['call_id']
        fid = self.db.insert('findings', agency_id=self.aid, client_id=other, call_id=cid, type='booking', severity='high',
                             state='unknown', reason='Private', created_at=iso(now()), updated_at=iso(now()))
        headers = self.issue()
        self.assertEqual(self.client.get(self.root, headers=headers).json()['clients'][0]['id'], self.cid)
        self.assertEqual(self.client.get(f'{self.api}/findings/{fid}', headers=headers).status_code, 404)
        self.assertEqual(self.client.post(f'{self.api}/findings/{fid}', headers=headers).status_code, 404)
        self.assertEqual(self.client.get(f'{self.root}/{other}/appointments', headers=headers).status_code, 404)
        self.assertEqual(self.client.get(f'{self.root}/{self.other}/setup', headers=headers).status_code, 404)
        self.assertEqual(self.client.get(self.root).status_code, 401)
        rotated = self.issue()
        self.assertEqual(self.client.get(self.root, headers=headers).status_code, 401)
        self.client.post(self.access_url, data={'csrf': self.csrf(self.access_url), 'action': 'revoke'})
        self.assertEqual(self.client.get(self.root, headers=rotated).status_code, 401)
        expiring = self.issue()
        advance(days=7)
        self.assertEqual(self.client.get(self.root, headers=expiring).status_code, 401)
        reset_token = self.issue()
        reset = accounts.request_reset(self.db, self.owner['email'])
        accounts.reset_password(self.db, reset, 'changed-password')
        self.assertEqual(self.client.get(self.root, headers=reset_token).status_code, 401)
        self.assertEqual(self.client.get(self.access_url, follow_redirects=False).status_code, 303)


class HighLevelCompletenessTests(Base):
    def test_missing_or_partial_lists_stay_unknown(self):
        crm = HighLevelCRM('fake', 'selected', TZ)
        for response in (None, {}, {'events': [], 'meta': {'total': 4}}, {'events': [], 'pagination': {'hasMore': True}}):
            with self.subTest(response=response), mock.patch.object(crm, '_get', return_value=response):
                with self.assertRaises(CRMError) as error:
                    crm.contact_appointments('c1')
                self.assertEqual(error.exception.kind, 'incomplete')

    def test_missing_location_never_reports_connected(self):
        crm = HighLevelCRM('fake', 'selected', TZ)
        for response in (None, {}, {'location': {'id': 'different'}}):
            with self.subTest(response=response), mock.patch.object(crm, '_get', return_value=response):
                with self.assertRaises(CRMError):
                    crm.ping()
