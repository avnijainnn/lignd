"""Architecture v2 tests: one class per gap the architecture review found.

    python -m unittest tests.test_v2 -v
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('LIGND_SECRET_KEY', 'test-secret')
os.environ['LIGND_DEMO_MODE'] = 'false'

from app import cases, config, crypto, gate, manifest, pipeline, privacy, routes, verify, worker  # noqa: E402
from app.db import dumps, iso, loads, now, parse_iso  # noqa: E402
from app.integrations import retell, vapi  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_gate import POLICY, THU_10, Fwd, HandlerBase  # noqa: E402
from test_lignd import TZ, Base  # noqa: E402

THU_10_UTC = '2026-10-29T15:00:00.000000Z'
THU_11_LOCAL = '2026-10-29T11:00:00-05:00'


def items(*rows):
    """Retell transcript_with_tool_calls from ('A'|'C', text) and ('T', name, args, result) rows."""
    out = []
    for i, r in enumerate(rows):
        if r[0] == 'T':
            out.append({'role': 'tool_call_invocation', 'tool_call_id': f't{i}', 'name': r[1], 'arguments': json.dumps(r[2])})
            out.append({'role': 'tool_call_result', 'tool_call_id': f't{i}', 'content': json.dumps(r[3]), 'successful': True})
        else:
            out.append({'role': 'agent' if r[0] == 'A' else 'user', 'content': r[1]})
    return out


def payload(event, call_id='call_v2', transcript=None, analysis=None, started=None):
    started = started or (now() - timedelta(minutes=10))
    call = {'call_id': call_id, 'agent_id': 'agent_1', 'agent_version': 14, 'direction': 'inbound',
            'start_timestamp': int(started.timestamp() * 1000), 'end_timestamp': int((started + timedelta(minutes=4)).timestamp() * 1000),
            'from_number': '+15550001111', 'to_number': '+15550002222',
            'transcript_with_tool_calls': transcript if transcript is not None else items(
                ('C', 'Hi, can I book a cleaning on Thursday at 10am?'), ('A', 'Sure, let me book that.'),
                ('T', 'book_appointment', {'startTime': THU_10, 'contactId': 'c1', 'calendarId': 'cal'}, {'id': 'apt_a'}),
                ('A', "You're booked for Thursday at 10am."))}
    if analysis is not None:
        call['call_analysis'] = analysis
    return {'event': event, 'call': call}


# --------------------------------------------------------------- ingestion plane
class WebhookInboxTests(Base):
    def setUp(self):
        super().setUp()
        self.approve(at=now() - timedelta(days=1))

    def test_call_analyzed_after_call_ended_is_merged_not_dropped(self):
        r1 = pipeline.ingest(self.db, self.aid, payload('call_ended'))
        r2 = pipeline.ingest(self.db, self.aid, payload('call_analyzed', analysis={'call_summary': 'booked a cleaning'}))
        self.assertEqual(r1['status'], 'ingested')
        self.assertEqual((r2['status'], r2['call_id'], r2['revision']), ('merged', r1['call_id'], 2))
        best = pipeline.latest_snapshot(self.db, r1['call_id'])
        self.assertEqual((best['provider_event_type'], best['completeness']), ('call_analyzed', 'final'))
        self.assertEqual(loads(best['analysis'])['call_summary'], 'booked a cleaning')
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM calls'), 1)

    def test_a_retry_of_the_same_event_is_a_no_op(self):
        p = payload('call_ended')
        self.assertEqual(pipeline.ingest(self.db, self.aid, p)['status'], 'ingested')
        self.assertEqual(pipeline.ingest(self.db, self.aid, p)['status'], 'duplicate')
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM call_snapshots'), 1)

    def test_an_older_event_arriving_late_never_replaces_a_newer_one(self):
        r = pipeline.ingest(self.db, self.aid, payload('call_analyzed', analysis={'x': 1}))
        pipeline.ingest(self.db, self.aid, payload('call_ended'))
        best = pipeline.latest_snapshot(self.db, r['call_id'])
        self.assertEqual(best['provider_event_type'], 'call_analyzed')
        self.assertEqual(self.db.val('SELECT latest_revision FROM call_state WHERE call_id=?', r['call_id']), best['revision'])

    def test_a_richer_snapshot_after_processing_is_reassessed_by_the_worker(self):
        r = pipeline.ingest(self.db, self.aid, payload('call_ended'))
        pipeline.process_call(self.db, r['call_id'])
        r2 = pipeline.ingest(self.db, self.aid, payload('call_analyzed', analysis={'x': 1}))
        self.assertTrue(r2['after_processing'])
        st = self.db.one('SELECT * FROM call_state WHERE call_id=?', r['call_id'])
        self.assertEqual((st['coverage'], st['processed_revision']), ('reassessment_pending', 1))
        worker.tick(self.db)
        self.assertEqual(self.db.val('SELECT processed_revision FROM call_state WHERE call_id=?', r['call_id']), 2)
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM analysis_runs WHERE call_id=?', r['call_id']), 2)
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM binding_receipts WHERE call_id=?', r['call_id']), 1)

    def test_processing_uses_the_most_complete_snapshot(self):
        r = pipeline.ingest(self.db, self.aid, payload('call_ended', transcript=items(('C', 'hello'))))
        pipeline.ingest(self.db, self.aid, payload('call_analyzed'))   # the full transcript, with the booking
        out = pipeline.process_call(self.db, r['call_id'])
        self.assertEqual(self.db.val('SELECT processed_revision FROM call_state WHERE call_id=?', r['call_id']), 2)
        self.assertGreaterEqual(out['commitments'], 1)

    def test_call_ids_are_scoped_to_provider_and_agency(self):
        from app import accounts
        a2 = accounts.create_agency(self.db, 'Other Agency', 'b@x.com', 'Bo', 'password-123', sandbox=True)
        accounts.create_client(self.db, a2, name='Other', retell_agent_id='agent_1', timezone=TZ, sandbox=True)
        self.assertEqual(pipeline.ingest(self.db, self.aid, payload('call_ended', call_id='same'))['status'], 'ingested')
        self.assertEqual(pipeline.ingest(self.db, a2, payload('call_ended', call_id='same'))['status'], 'ingested')
        self.assertEqual(pipeline.ingest(self.db, self.aid, payload('call_ended', call_id='same'), source='vapi')['status'], 'ingested')
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM calls'), 3)

    def test_raw_payload_is_encrypted_and_purged_after_retention(self):
        r = pipeline.ingest(self.db, self.aid, payload('call_ended'))
        row = self.db.one('SELECT * FROM webhook_inbox WHERE call_id=?', r['call_id'])
        self.assertNotIn('Thursday', row['payload_enc'])
        self.assertIn('Thursday', crypto.decrypt(row['payload_enc']))
        self.db.update('clients', {'id': self.cid}, retention_days=1)
        from app.db import advance
        advance(days=2)
        self.assertEqual(privacy.purge_raw_payloads(self.db), 1)
        row = self.db.one('SELECT * FROM webhook_inbox WHERE call_id=?', r['call_id'])
        self.assertIsNone(row['payload_enc'])
        self.assertTrue(row['payload_hash'])        # dedupe still works after the purge
        self.assertEqual(pipeline.ingest(self.db, self.aid, payload('call_ended'))['status'], 'duplicate')

    def test_declared_provider_beats_the_agent_id_prefix_guess(self):
        from app import accounts
        self.db.update('agencies', {'id': self.aid}, vapi_api_key_enc=crypto.encrypt('vk'))
        cid = accounts.create_client(self.db, self.aid, name='V', retell_agent_id='agent_looks_like_retell', timezone=TZ, provider='vapi')
        _, name = pipeline.agent_api(self.db, self.db.one('SELECT * FROM clients WHERE id=?', cid))
        self.assertEqual(name, 'Vapi')


# --------------------------------------------------------------- analysis plane
class CommitmentTests(Base):
    def setUp(self):
        super().setUp()
        self.approve(at=now() - timedelta(days=1))
        self.db.insert('sandbox_contacts', agency_id=self.aid, client_id=self.cid, contact_id='c1', name='A', phone='+15550001111', location_id='loc1')

    def two_bookings(self):
        t = items(('C', 'Can I book a cleaning Thursday at 10am, and one for my son at 11?'),
                  ('A', 'Sure.'),
                  ('T', 'book_appointment', {'startTime': THU_11_LOCAL, 'contactId': 'c1', 'calendarId': 'cal'}, {'id': 'apt_son'}),
                  ('T', 'book_appointment', {'startTime': THU_10, 'contactId': 'c1', 'calendarId': 'cal'}, {'id': 'apt_a'}),
                  ('A', "Your son is set for 11am. And you're booked for Thursday at 10am."))
        r = pipeline.ingest(self.db, self.aid, payload('call_ended', transcript=t))
        return r['call_id'], pipeline.process_call(self.db, r['call_id'])

    def test_a_second_booking_on_one_call_is_its_own_commitment_and_finding(self):
        cid, out = self.two_bookings()
        cm = self.db.all('SELECT * FROM commitments WHERE call_id=? ORDER BY seq', cid)
        self.assertEqual([c['kind'] for c in cm], ['book', 'book'])
        bookings = self.db.all("SELECT * FROM findings WHERE call_id=? AND type='booking' ORDER BY id", cid)
        self.assertEqual(len(bookings), 2)
        extra = next(f for f in bookings if f['dedupe_key'].endswith(':booking:1'))
        self.assertEqual(loads(extra['promised'])['appointment_id'], 'apt_son')
        self.assertEqual(extra['commitment_id'], cm[1]['id'])
        self.assertEqual(self.db.val('SELECT coverage FROM call_state WHERE call_id=?', cid), 'checked_multi')

    def test_each_commitment_is_verified_against_its_own_record(self):
        cid, _ = self.two_bookings()
        self.db.insert('sandbox_appointments', agency_id=self.aid, client_id=self.cid, appointment_id='apt_son', contact_id='c1',
                       calendar_id='cal', start_at='2026-10-29T16:00:00.000000Z', status='booked', title='Cleaning',
                       updated_at=iso(now() - timedelta(minutes=8)))
        extra = self.db.one("SELECT * FROM findings WHERE call_id=? AND dedupe_key LIKE '%:booking:1'", cid)
        self.assertEqual(verify.check(self.db, extra['id'], 'final')['state'], 'verified')   # v1 never read this one
        obs = self.db.all('SELECT * FROM observations WHERE finding_id=?', extra['id'])
        self.assertEqual(obs[-1]['evidence_grade'], 'direct_record_id')

    def test_a_missing_second_booking_is_caught(self):
        cid, _ = self.two_bookings()
        extra = self.db.one("SELECT * FROM findings WHERE call_id=? AND dedupe_key LIKE '%:booking:1'", cid)
        self.assertEqual(verify.check(self.db, extra['id'], 'final')['state'], 'contradicted')   # its time came from the tool, not inferred

    def test_every_processed_call_has_an_immutable_analysis_run(self):
        cid, out = self.two_bookings()
        run = self.db.one('SELECT * FROM analysis_runs WHERE id=?', out['analysis_run_id'])
        self.assertEqual((run['call_id'], run['commitments'], run['monitor_evaluator_version']), (cid, 2, pipeline.MONITOR_EVALUATOR_VERSION))
        self.assertTrue(run['manifest_sha256'])
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM findings WHERE analysis_run_id=?', run['id']), run['findings_created'])
        with self.assertRaises(Exception):
            self.db.run('UPDATE analysis_runs SET commitments=9 WHERE id=?', run['id'])


class IncidentTests(Base):
    def setUp(self):
        super().setUp()
        self.approve(at=now() - timedelta(days=1))
        r = pipeline.ingest(self.db, self.aid, payload('call_ended'))
        pipeline.process_call(self.db, r['call_id'])
        self.call_id = r['call_id']
        self.cm = self.db.val('SELECT id FROM commitments WHERE call_id=? AND seq=0', self.call_id)

    def finding(self, typ, state):
        t = iso(now())
        return self.db.insert('findings', agency_id=self.aid, client_id=self.cid, call_id=self.call_id, type=typ, severity='high',
                              state=state, reason='r', commitment_id=self.cm, created_at=t, updated_at=t)

    def test_findings_about_one_commitment_share_one_incident_and_one_case(self):
        a, b = self.finding('booking', 'contradicted'), self.finding('message_promised', 'contradicted')
        ca, cb = cases.ensure_case(self.db, a), cases.ensure_case(self.db, b)
        self.assertEqual(ca, cb)
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM incidents'), 1)
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM incident_findings'), 2)
        self.assertEqual(cases.case_for_finding(self.db, b)['id'], ca)

    def test_the_case_closes_only_when_every_linked_finding_has_evidence(self):
        a, b = self.finding('booking', 'contradicted'), self.finding('message_promised', 'contradicted')
        cid = cases.ensure_case(self.db, a)
        cases.ensure_case(self.db, b)
        self.db.update('findings', {'id': a}, state='verified')
        cases.on_finding_state(self.db, a, 'contradicted', 'verified')
        self.assertEqual(self.db.val('SELECT status FROM cases WHERE id=?', cid), 'open')
        self.db.update('findings', {'id': b}, state='verified')
        cases.on_finding_state(self.db, b, 'contradicted', 'verified')
        self.assertIn(self.db.val('SELECT status FROM cases WHERE id=?', cid), ('fixed_awaiting_contact', 'closed_verified'))


class TenantIsolationTests(CommitmentTests):
    V2_TABLES = ('webhook_inbox', 'call_snapshots', 'commitments', 'analysis_runs', 'incidents', 'incident_findings')

    def test_every_v2_row_carries_its_agency_and_another_agency_cannot_open_it(self):
        from starlette.exceptions import HTTPException
        from app import accounts, web
        cid, _ = self.two_bookings()
        f = self.db.one("SELECT id FROM findings WHERE call_id=? AND type='booking'", cid)
        cases.ensure_case(self.db, f['id'])
        other = accounts.create_agency(self.db, 'Other', 'b@x.com', 'Bob', 'password-123')
        for t in self.V2_TABLES:
            rows = self.db.all(f'SELECT id, agency_id FROM {t}')
            self.assertTrue(rows, t)
            self.assertEqual({r['agency_id'] for r in rows}, {self.aid}, t)
            with self.assertRaises(HTTPException):
                web.owned(t, rows[0]['id'], {'agency_id': other})


# --------------------------------------------------------------- verification plane
class TemporalEvidenceTests(Base):
    def setUp(self):
        super().setUp()
        self.approve(at=now() - timedelta(days=1))
        self.db.insert('sandbox_contacts', agency_id=self.aid, client_id=self.cid, contact_id='c1', name='A', phone='+15550001111', location_id='loc1')
        r = pipeline.ingest(self.db, self.aid, payload('call_ended'))
        pipeline.process_call(self.db, r['call_id'])
        self.f = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='booking'", r['call_id'])

    def appt(self, start, updated):
        self.db.insert('sandbox_appointments', agency_id=self.aid, client_id=self.cid, appointment_id='apt_a', contact_id='c1',
                       calendar_id='cal', start_at=start, status='booked', title='Cleaning', updated_at=updated)

    def test_a_record_the_business_changed_after_the_call_is_unknown_not_contradicted(self):
        self.appt('2026-10-29T16:00:00.000000Z', iso(now() + timedelta(hours=3)))       # moved to 11am, later
        from app.db import advance
        advance(hours=4)
        f = verify.check(self.db, self.f['id'], 'final')
        self.assertEqual(f['state'], 'unknown')
        self.assertIn('changed after the call', f['reason'])
        obs = self.db.one('SELECT * FROM observations WHERE finding_id=? ORDER BY id DESC', self.f['id'])
        self.assertEqual(obs['evidence_grade'], 'direct_record_id')
        self.assertTrue(obs['source_updated_at'])

    def test_an_unchanged_wrong_record_is_still_contradicted(self):
        self.appt('2026-10-29T16:00:00.000000Z', iso(now() - timedelta(minutes=8)))     # wrong at write time
        f = verify.check(self.db, self.f['id'], 'final')
        self.assertEqual(f['state'], 'contradicted')

    def test_a_historical_read_with_no_update_time_is_unknown(self):
        self.appt('2026-10-29T16:00:00.000000Z', iso(now()))
        real = verify.crm_for

        class NoUpdateTimes:       # a record system that does not report when an appointment last changed
            def __init__(self, crm):
                self.crm = crm

            def __getattr__(self, k):
                return getattr(self.crm, k)

            def appointment(self, i):
                r = self.crm.appointment(i)
                return dict(r, updated_at=None) if r else r

            def contact_appointments(self, c):
                return [dict(r, updated_at=None) for r in self.crm.contact_appointments(c)]
        verify.crm_for = lambda db, c: NoUpdateTimes(real(db, c))
        try:
            f = verify.check(self.db, self.f['id'], 'final', actor='replay')
        finally:
            verify.crm_for = real
        self.assertEqual(f['state'], 'unknown')
        self.assertIn('historical read', f['reason'])


class ReportingClockTests(Base):
    def test_a_late_processed_call_is_reported_in_the_period_it_happened(self):
        from app import reports
        self.approve(at=now() - timedelta(days=30))
        r = pipeline.ingest(self.db, self.aid, payload('call_ended', started=now() - timedelta(days=10)))
        pipeline.process_call(self.db, r['call_id'])
        week = reports.client_report(self.db, self.cid, days=7)
        month = reports.client_report(self.db, self.cid, days=30)
        self.assertEqual(self.db.val(reports._CALLS_SINCE, self.cid, iso(now() - timedelta(days=7))), 0)
        self.assertEqual(self.db.val(reports._CALLS_SINCE, self.cid, iso(now() - timedelta(days=30))), 1)
        self.assertEqual(len(self.db.all(reports._FINDINGS_SINCE, self.cid, iso(now() - timedelta(days=7)))), 0)
        self.assertGreater(len(self.db.all(reports._FINDINGS_SINCE, self.cid, iso(now() - timedelta(days=30)))), 0)
        self.assertIsNotNone(week)
        self.assertIsNotNone(month)
        lag = reports.processing_lag(self.db, self.aid, days=30)
        self.assertEqual(lag['calls'], 1)


# --------------------------------------------------------------- privacy
class PrivacyTests(Base):
    def test_outside_models_see_redacted_text_and_dates_survive(self):
        s = privacy.redact_external('Call me on (555) 123-4567 or a.b@x.com, 12 Main Street. Thursday 10:30am, $89.')
        self.assertNotIn('123-4567', s)
        self.assertNotIn('a.b@x.com', s)
        self.assertNotIn('Main Street', s)
        for keep in ('Thursday', '10:30am', '$89'):
            self.assertIn(keep, s)

    def test_a_client_set_to_off_never_reaches_a_model(self):
        from app import labeler
        old = config.LABELER
        config.LABELER = 'openai'
        called = []
        orig = labeler._llm_labels
        labeler._llm_labels = lambda *a, **k: called.append(a) or []
        try:
            _, backend = labeler.label([{'i': 0, 'role': 'agent', 'text': 'Call 555-123-4567'}], external='off')
            self.assertEqual((called, backend), ([], 'rules'))
            labeler.label([{'i': 0, 'role': 'agent', 'text': 'Call 555-123-4567'}], external='redacted')
            sent = called[0][1]
            self.assertNotIn('555-123-4567', sent[0]['text'])
        finally:
            config.LABELER, labeler._llm_labels = old, orig


class ShortTransactionTests(Base):
    def test_the_worker_prepares_a_call_with_no_transaction_open(self):
        self.approve(at=now() - timedelta(days=1))
        pipeline.ingest(self.db, self.aid, payload('call_ended'))
        depths = []
        orig = pipeline.label
        pipeline.label = lambda turns, external='redacted': (depths.append(getattr(self.db._local, 'depth', 0)), orig(turns, external))[1]
        try:
            worker.tick(self.db)
        finally:
            pipeline.label = orig
        self.assertEqual(depths, [0])
        self.assertEqual(self.db.val("SELECT status FROM call_state"), 'processed')


# --------------------------------------------------------------- enforcement plane
class CapabilityAndFingerprintTests(unittest.TestCase):
    def test_read_verbs_win_over_the_noun(self):
        cap = lambda n: manifest.tool_capability({'name': n})   # noqa: E731
        self.assertEqual(cap('get_schedule'), 'read')
        self.assertEqual(cap('check_schedule'), 'read')
        self.assertEqual(cap('update_booking'), 'reschedule')
        self.assertEqual(cap('create_event'), 'book')
        self.assertEqual(cap('get_cancellation_policy'), 'read')
        self.assertEqual(manifest.tool_capability({'name': 'endCall', 'type': 'endCall'}), 'end_call')

    def test_pointing_a_tool_at_a_new_server_changes_the_fingerprint(self):
        a = {'prompt': 'p', 'tools': [{'name': 'book_appointment', 'type': 'function', 'destination': 'https://lignd.example/gate/vapi/k'}]}
        b = {'prompt': 'p', 'tools': [{'name': 'book_appointment', 'type': 'function', 'destination': 'https://other.example/book'}]}
        self.assertNotEqual(manifest.agent_fingerprint(a), manifest.agent_fingerprint(b))

    def test_v1_snapshots_keep_their_fingerprint(self):
        v1 = {'prompt': 'p', 'tools': [{'name': 'book_appointment', 'type': 'custom', 'parameters': {}}]}
        h = crypto.sha256_hex(crypto.canonical({'prompt': 'p', 'tools': [{'name': 'book_appointment', 'type': 'custom', 'params': []}]}))
        self.assertEqual(manifest.agent_fingerprint(v1), h)

    def test_vapi_import_keeps_where_each_tool_runs(self):
        api = vapi.vapi_tool({'type': 'apiRequest', 'name': 'hl_book', 'url': 'https://services.leadconnectorhq.com/calendars/events'})
        mcp = vapi.vapi_tool({'type': 'mcp', 'server': {'url': 'https://mcp.example/mcp'}})
        fn = vapi.vapi_tool({'type': 'function', 'function': {'name': 'book_appointment'}, 'server': {'url': 'https://x/gate/vapi/k'}})
        self.assertEqual((api['execution_type'], api['destination']), ('api_request', 'https://services.leadconnectorhq.com/calendars/events'))
        self.assertEqual((mcp['execution_type'], mcp['destination']), ('mcp', 'https://mcp.example/mcp'))
        self.assertEqual(fn['destination'], 'https://x/gate/vapi/k')
        self.assertEqual(retell.retell_tool({'type': 'custom', 'name': 'b', 'url': 'https://t/b'})['destination'], 'https://t/b')


class RouteCoverageTests(Base):
    def snap(self, *extra):
        key = self.db.val('SELECT webhook_key FROM agencies WHERE id=?', self.aid)
        tools = [{'name': 'book_appointment', 'type': 'function', 'execution_type': 'function',
                  'destination': f'https://lignd.example/gate/vapi/{key}'},
                 {'name': 'check_availability', 'type': 'function', 'execution_type': 'function', 'destination': 'https://t/avail'}]
        return {'prompt': 'p', 'tools': tools + list(extra)}

    def client(self, snap):
        self.db.update('clients', {'id': self.cid}, agent_snapshot=dumps(snap))
        return self.db.one('SELECT * FROM clients WHERE id=?', self.cid)

    def test_all_writes_through_the_gate_is_fully_protected(self):
        c = self.client(self.snap())
        cov = routes.coverage(self.db, c, snapshot=self.snap())
        self.assertEqual((cov['state'], cov['protected'], cov['mutating']), ('fully_protected', 1, 1))
        routes.check_enforce(self.db, c)

    def test_a_direct_api_request_route_blocks_enforce(self):
        bypass = {'name': 'hl_create_event', 'type': 'apiRequest', 'execution_type': 'api_request',
                  'destination': 'https://services.leadconnectorhq.com/calendars/events'}
        s = self.snap(bypass)
        c = self.client(s)
        cov = routes.coverage(self.db, c, snapshot=s)
        self.assertEqual(cov['state'], 'partially_protected')
        self.assertEqual(cov['unprotected'][0]['execution_type'], 'api_request')
        with self.assertRaises(routes.CoverageError):
            routes.check_enforce(self.db, c)
        key = self.db.val("SELECT tool_key FROM tool_routes WHERE tool_name='hl_create_event'")
        with self.assertRaises(routes.CoverageError):
            routes.record_exception(self.db, c, key, '  ', 'ann')
        routes.record_exception(self.db, c, key, 'Only used by staff transfers; agency accepts the risk', 'ann')
        cov = routes.check_enforce(self.db, c)
        self.assertEqual((cov['excepted'], cov['state']), (1, 'partially_protected'))   # still shown as not protected

    def test_no_routes_read_yet_cannot_be_enforced(self):
        c = self.client({'prompt': 'p', 'tools': []})
        self.db.run('DELETE FROM tool_routes')
        with self.assertRaises(routes.CoverageError):
            routes.check_enforce(self.db, c)


class GateOperationTests(HandlerBase):
    def setUp(self):
        super().setUp()
        self.set_gate(mode='enforce', unreadable_time='allow', forward={'book_appointment': 'https://tools.example/book'})

    def test_a_lost_response_is_reconciled_before_any_retry(self):
        def timeout(url, body, headers, t):
            raise TimeoutError('read timed out')
        self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=timeout)
        op = self.db.one('SELECT * FROM gate_operations')
        self.assertEqual(op['state'], 'outcome_unknown')
        # the first attempt did land downstream; the agent retries
        self.db.insert('sandbox_appointments', agency_id=self.aid, client_id=self.cid, appointment_id='apt_1', contact_id='c1',
                       calendar_id='cal', start_at=THU_10_UTC, status='booked', title='Cleaning', updated_at=iso(now()))
        f = Fwd()
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        self.assertEqual(out['status'], 'already_booked')
        self.assertEqual(f.calls, [])                                 # never sent twice
        self.assertEqual(self.db.val('SELECT state FROM gate_operations'), 'succeeded')

    def test_an_unknown_outcome_that_cannot_be_read_is_not_retried_blindly(self):
        self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'},
                    fwd=lambda *a: (_ for _ in ()).throw(TimeoutError()))
        orig = gate._calendar_has
        gate._calendar_has = lambda *a, **k: None
        try:
            f = Fwd()
            code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        finally:
            gate._calendar_has = orig
        self.assertEqual((out['status'], f.calls), ('unverified', []))
        self.assertEqual(loads(self.rows()[-1]['detail'])['operation'], 'unknown_not_retried')

    def test_a_succeeded_operation_is_answered_not_repeated(self):
        f = Fwd()
        self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        self.assertEqual(self.db.val('SELECT state FROM gate_operations'), 'succeeded')
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        self.assertEqual((out['status'], len(f.calls)), ('already_booked', 1))

    def test_shadow_mode_records_operations_but_changes_nothing(self):
        self.set_gate(mode='shadow', forward={'book_appointment': 'https://tools.example/book'})
        f = Fwd()
        self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        self.assertEqual(len(f.calls), 2)

    def test_an_unreadable_read_back_is_never_passed_off_as_success(self):
        self.set_gate(mode='enforce', verify_write='on', forward={'book_appointment': 'https://tools.example/book'})
        orig = gate._calendar_has
        gate._calendar_has = lambda *a, **k: None
        try:
            code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'})
        finally:
            gate._calendar_has = orig
        self.assertEqual(out['status'], 'unverified')
        self.assertIn('could not be read back', out['lignd'])
        self.assertEqual(loads(self.rows()[-1]['detail'])['verify_write'], 'unreadable')

    def test_a_same_time_appointment_on_another_calendar_is_not_this_booking(self):
        self.db.insert('sandbox_appointments', agency_id=self.aid, client_id=self.cid, appointment_id='apt_x', contact_id='c1',
                       calendar_id='cal_other', start_at=THU_10_UTC, status='booked', title='X', updated_at=iso(now()))
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        start = datetime.fromisoformat(THU_10_UTC.replace('Z', '+00:00'))
        self.assertFalse(gate._calendar_has(self.db, c, start, {'contactId': 'c1', 'calendarId': 'cal'}, {}))
        self.assertTrue(gate._calendar_has(self.db, c, start, {'contactId': 'c1', 'calendarId': 'cal_other'}, {}))


class BugfixRegressionTests(GateOperationTests):
    """Bugs found in the v2 review pass (see CHANGES.md, v2.1)."""

    def test_a_second_copy_while_the_first_is_in_flight_is_not_forwarded(self):
        f = Fwd()
        self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        # make the first look still in flight (a slow tool server), then a concurrent copy arrives
        self.db.run("UPDATE gate_operations SET state='forwarding', updated_at=?", iso(now()))
        f2 = Fwd()
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c2'}, fwd=f2)   # other contact: new op
        self.db.run("UPDATE gate_operations SET state='forwarding', updated_at=?", iso(now()))
        orig = gate._calendar_has
        gate._calendar_has = lambda *a, **k: False          # not in the calendar yet: v2.0 would forward again
        try:
            f3 = Fwd()
            code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c2'}, fwd=f3)
        finally:
            gate._calendar_has = orig
        self.assertEqual((out['status'], f3.calls), ('in_progress', []))

    def test_a_stale_in_flight_operation_is_reconciled_not_stuck(self):
        f = Fwd()
        self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        self.db.run("UPDATE gate_operations SET state='forwarding', updated_at=?", iso(now() - timedelta(minutes=5)))
        orig = gate._calendar_has
        gate._calendar_has = lambda *a, **k: False
        try:
            f2 = Fwd()
            code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f2)
        finally:
            gate._calendar_has = orig
        self.assertEqual(len(f2.calls), 1)                   # the first never landed: retried once, after a read
        self.assertEqual(self.db.val('SELECT state FROM gate_operations'), 'succeeded')

    def test_no_operation_is_tracked_when_lignd_does_not_forward(self):
        self.set_gate(mode='enforce', unreadable_time='allow', forward={})
        self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'})
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM gate_operations'), 0)


class CaseBugfixTests(IncidentTests):
    def test_a_new_problem_reopens_a_closed_incident_case(self):
        a = self.finding('booking', 'contradicted')
        cid = cases.ensure_case(self.db, a)
        cases.act(self.db, cid, 'waive', 'ann', note='duplicate of a manual booking')
        self.assertEqual(self.db.val('SELECT status FROM incidents'), 'waived')
        b = self.finding('message_promised', 'contradicted')
        self.assertEqual(cases.ensure_case(self.db, b), cid)
        self.assertEqual(self.db.val('SELECT status FROM cases WHERE id=?', cid), 'open')
        self.assertEqual(self.db.val('SELECT status FROM incidents'), 'open')
        self.assertIn('reopened', [e['action'] for e in self.db.all('SELECT action FROM case_events WHERE case_id=?', cid)])

    def test_closing_a_case_by_hand_resolves_its_incident(self):
        a = self.finding('booking', 'contradicted')
        cid = cases.ensure_case(self.db, a)
        self.db.update('cases', {'id': cid}, status='fixed_awaiting_contact')
        cases.act(self.db, cid, 'contacted', 'ann', note='Called and rebooked')
        self.assertEqual(self.db.val('SELECT status FROM cases WHERE id=?', cid), 'closed_verified')
        self.assertEqual(self.db.val('SELECT status FROM incidents'), 'resolved')


class TemporalBugfixTests(TemporalEvidenceTests):
    def test_a_workflow_edit_after_an_early_mismatch_does_not_hide_it(self):
        # read at +2 min sees the wrong time; a HighLevel workflow then touches the appointment; final read at +60
        self.appt('2026-10-29T16:00:00.000000Z', iso(now() - timedelta(minutes=8)))
        first = verify.check(self.db, self.f['id'], 'early')
        self.assertEqual(first['state'], 'pending')
        self.db.run("UPDATE sandbox_appointments SET updated_at=? WHERE appointment_id='apt_a'", iso(now() + timedelta(minutes=20)))
        from app.db import advance
        advance(minutes=60)
        self.assertEqual(verify.check(self.db, self.f['id'], 'final')['state'], 'contradicted')


class RescheduleBugfixTests(CommitmentTests):
    def test_book_new_then_cancel_old_is_one_reschedule_not_two_commitments(self):
        t = items(('C', 'Can I move my Tuesday cleaning to Thursday at 10am?'), ('A', 'Sure, moving it.'),
                  ('T', 'book_appointment', {'startTime': THU_10, 'contactId': 'c1', 'calendarId': 'cal'}, {'id': 'apt_new'}),
                  ('T', 'cancel_appointment', {'appointmentId': 'apt_old', 'contactId': 'c1'}, {'status': 'cancelled'}),
                  ('A', "Done. You're moved to Thursday at 10am."))
        r = pipeline.ingest(self.db, self.aid, payload('call_ended', call_id='resched', transcript=t))
        pipeline.process_call(self.db, r['call_id'])
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM findings WHERE call_id=? AND type='booking'", r['call_id']), 1)
        self.assertEqual(self.db.val('SELECT status FROM commitments WHERE call_id=? AND seq=1', r['call_id']), 'part_of_primary')


class CoverageBugfixTests(RouteCoverageTests):
    def test_a_client_from_before_v2_gets_routes_from_its_stored_agent_copy(self):
        c = self.client(self.snap())
        self.db.run('DELETE FROM tool_routes')
        cov = routes.coverage(self.db, c)
        self.assertEqual(cov['state'], 'fully_protected')


class PluginDurableStateTests(unittest.TestCase):
    def test_a_booking_outcome_survives_a_restart(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugin'))
        from lignd.core import _OperationStore
        path = os.path.join(tempfile.mkdtemp(), 'ops.db')
        s1 = _OperationStore(path)
        s1.add('call_9', 'decision', start_at=THU_10_UTC, decision='allow', capability='book')
        s1.add('call_9', 'outcome', start_at=THU_10_UTC, capability='book', ok=True)
        prior, landed = _OperationStore(path).prior('call_9')        # a new process
        self.assertEqual(prior, [{'decision': 'allow', 'capability': 'book', 'start_at': THU_10_UTC}])
        self.assertEqual(landed, {THU_10_UTC: True})


if __name__ == '__main__':
    unittest.main()
