"""Lignd test suite (stdlib unittest; also runs under pytest).

    python -m unittest discover -s tests -v
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('LIGND_SECRET_KEY', 'test-secret')
os.environ['LIGND_DEMO_MODE'] = 'false'

from app import accounts, binding, cases, checks, crypto, manifest, pipeline, trials, verify, worker  # noqa: E402
from app.db import advance, dumps, freeze, iso, now, set_db  # noqa: E402
from app.extract import extract  # noqa: E402
from app.integrations import retell  # noqa: E402
from app.integrations.highlevel import CRMError  # noqa: E402
from app.labeler import rules_labels  # noqa: E402
from app.sim import SimAgent  # noqa: E402
from app.timeparse import AmbiguousTime, unique_local_wall  # noqa: E402

TZ = 'America/Chicago'


def turns(*lines):
    out = []
    for i, l in enumerate(lines):
        r, t = l.split(':', 1)
        out.append({'i': i, 'role': 'agent' if r.strip() == 'A' else 'caller', 'text': t.strip()})
    return out


# Every DB-backed test runs on a frozen clock: a Wednesday, 12:00 in Chicago. Results must not depend on the day
# or hour the suite runs (a Sunday run once pushed a "recent business-hours call" 48h back, outside a 24h window).
FROZEN = datetime(2026, 10, 28, 17, 0, tzinfo=timezone.utc)

TOOL = [{'name': 'book_appointment', 'arguments': {'contactId': 'c1', 'calendarId': 'cal'}, 'result': {'id': 'a1'}}]
REF = datetime(2026, 10, 26, 15, 0, tzinfo=timezone.utc)  # a Monday


def _db_errors():
    errs = [sqlite3.DatabaseError]
    try:
        import psycopg  # type: ignore
        errs.append(psycopg.Error)
    except ImportError:
        from app import pgshim
        errs.append(pgshim.Error)
    return tuple(errs)


DB_ERRORS = _db_errors()


def _reset_pg(url):
    from app.db import Database
    d = Database(url)
    d.run('DROP SCHEMA IF EXISTS public CASCADE')
    d.run('CREATE SCHEMA public')
    d.conn.close()


class Base(unittest.TestCase):
    def setUp(self):
        freeze(FROZEN)
        self.addCleanup(freeze, None)
        self.tmp = tempfile.mkdtemp()
        pg = os.environ.get('LIGND_TEST_PG')     # run the whole suite on PostgreSQL: LIGND_TEST_PG=postgresql://…
        if pg:
            _reset_pg(pg)
            self.db = set_db(pg)
        else:
            self.db = set_db(f'sqlite:///{self.tmp}/t.db')
        self.aid = accounts.create_agency(self.db, 'Test Agency', 'a@x.com', 'Ann', 'password-123', sandbox=True)
        self.db.update('agencies', {'id': self.aid}, retell_api_key_enc=crypto.encrypt('key_test'))
        snap = {'version': '14', 'prompt': 'We text a confirmation. Hours 8am to 5pm.', 'sim': {},
                'tools': [{'name': 'book_appointment', 'type': 'custom'}, {'name': 'transfer_call', 'type': 'transfer_call'}]}
        snap['history'] = {'14': dict(snap)}
        self.cid = accounts.create_client(self.db, self.aid, name='Bright Smile', retell_agent_id='agent_1', timezone=TZ,
                                          hl_location_id='loc1', calendars=[{'id': 'cal'}], sandbox=True, snapshot=snap)

    def approve(self, policy=None, at=None, role='agency', agent_version='14'):
        did = manifest.create_draft(self.db, self.cid, policy or manifest.DEFAULT_POLICY, by='t')
        return manifest.approve(self.db, did, approver='Ann', role=role, method='agency', effective_at=at, approved_agent_version=agent_version)

    def call(self, scenario, started, version=None, seed='s'):
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        payload = SimAgent(self.db, c, seed, version).run(scenario, started)
        r = pipeline.ingest(self.db, self.aid, payload)
        if 'call_id' not in r:      # say which call was dropped and why, instead of KeyError: 'call_id'
            raise AssertionError(f"the simulated call was not ingested: {r} "
                                 f"(call_id {payload['call']['call_id']}, scenario {scenario})")
        pipeline.process_call(self.db, r['call_id'])
        return r['call_id']

    def set_sim(self, **kw):
        c = self.db.one('SELECT agent_snapshot FROM clients WHERE id=?', self.cid)
        s = json.loads(c['agent_snapshot'])
        s['sim'] = {**s.get('sim', {}), **kw}
        self.db.update('clients', {'id': self.cid}, agent_snapshot=dumps(s))


class CryptoTests(unittest.TestCase):
    def test_canonical_hash_is_order_independent(self):
        self.assertEqual(crypto.hash_policy({'b': 1, 'a': [1, 2]}), crypto.hash_policy({'a': [1, 2], 'b': 1}))

    def test_signature_roundtrip_and_tamper(self):
        pub, priv = crypto.new_keypair()
        h = crypto.sha256_hex('x')
        sig = crypto.sign_hash(priv, h)
        self.assertTrue(crypto.verify_hash(pub, h, sig))
        self.assertFalse(crypto.verify_hash(pub, crypto.sha256_hex('y'), sig))

    def test_password(self):
        h = crypto.hash_password('correct horse')
        self.assertTrue(crypto.check_password('correct horse', h))
        self.assertFalse(crypto.check_password('wrong', h))

    def test_retell_signature(self):
        body = b'{"event":"call_ended"}'
        sig = retell.sign(body, 'k1')
        self.assertTrue(retell.verify_signature(body, 'k1', sig))
        self.assertFalse(retell.verify_signature(body, 'k2', sig))
        self.assertFalse(retell.verify_signature(body + b' ', 'k1', sig))
        self.assertFalse(retell.verify_signature(body, 'k1', None))
        old = retell.sign(body, 'k1', ts_ms=1000)
        self.assertFalse(retell.verify_signature(body, 'k1', old))


class ManifestTests(Base):
    def test_versions_chain_sign_and_approve(self):
        v1 = self.approve(at=now() - timedelta(days=2))
        v2 = self.approve({**manifest.DEFAULT_POLICY, 'allowed_actions': ['book', 'cancel']}, role='client')
        self.assertEqual(v2['prev_hash'], v1['sha256'])
        self.assertEqual(json.loads(v2['body'])['version'], 2)
        r = binding.verify_integrity(self.db, self.cid)
        self.assertTrue(r['ok'], r['issues'])

    def test_draft_is_never_active(self):
        manifest.create_draft(self.db, self.cid, manifest.DEFAULT_POLICY, by='t')
        self.assertIsNone(manifest.latest(self.db, self.cid))

    def test_stale_draft_rejected(self):
        d = manifest.create_draft(self.db, self.cid, manifest.DEFAULT_POLICY, by='t')
        self.db.update('manifest_drafts', {'id': d}, base_version=7)
        with self.assertRaises(manifest.ManifestError):
            manifest.approve(self.db, d, approver='x', role='client', method='link')

    def test_approval_must_match_shown_hash(self):
        d = manifest.create_draft(self.db, self.cid, manifest.DEFAULT_POLICY, by='t')
        with self.assertRaises(manifest.ManifestError):
            manifest.approve(self.db, d, approver='x', role='client', method='link', expected_sha256='0' * 64)

    def test_approval_link_voided_by_edit(self):
        d = manifest.create_draft(self.db, self.cid, manifest.DEFAULT_POLICY, by='t')
        tok = manifest.send_for_approval(self.db, d, to='owner')
        self.assertIsNotNone(manifest.draft_by_token(self.db, tok))
        manifest.update_draft(self.db, d, {**manifest.DEFAULT_POLICY, 'never_ask': ['ssn']})
        self.assertIsNone(manifest.draft_by_token(self.db, tok))

    def test_policy_validation(self):
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_policy({'allowed_actions': ['refund_everyone']})
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_policy({'never_promise': ['callback'], 'deliverable_promises': ['callback']})

    def test_evidence_tables_are_append_only(self):
        v = self.approve()
        with self.assertRaises(DB_ERRORS):
            self.db.run('UPDATE manifest_versions SET body=? WHERE id=?', '{}', v['id'])
        with self.assertRaises(DB_ERRORS):
            self.db.run('DELETE FROM approvals')

    def test_auto_draft_reads_tools_and_prompt(self):
        pol, notes = manifest.auto_draft(manifest.client_ctx(self.db, self.cid),
                                         {'prompt': 'We text a confirmation. Open 9am to 6pm.',
                                          'tools': [{'name': 'book_appointment'}, {'name': 'cancel_appointment'}]})
        self.assertEqual(pol['allowed_actions'], ['book', 'cancel'])
        self.assertIn('sms_confirmation', pol['deliverable_promises'])
        self.assertEqual(pol['business_hours']['mon'], ['09:00', '18:00'])


class BindingTests(Base):
    def test_resolve_intervals_no_fallback(self):
        t = now()
        vs = [{'effective_from': iso(t - timedelta(days=2)), 'sha256': 'a' * 64, 'version': 1},
              {'effective_from': iso(t - timedelta(days=1)), 'sha256': 'b' * 64, 'version': 2}]
        self.assertEqual(binding.resolve(vs, t - timedelta(days=3), 90).status, 'unbound')
        b = binding.resolve(vs, t - timedelta(hours=30), 90)
        self.assertEqual((b.status, b.primary['version']), ('bound', 1))
        b = binding.resolve(vs, t - timedelta(days=1) + timedelta(seconds=30), 90)
        self.assertEqual(b.status, 'boundary')
        self.assertEqual(b.primary['version'], 2)
        self.assertEqual([c['version'] for c in b.candidates], [2, 1])

    def test_unbound_call_has_unknown_coverage(self):
        cid = self.call({'kind': 'book', 'variant': 'simple'}, now() - timedelta(minutes=5))
        st = self.db.one('SELECT * FROM call_state WHERE call_id=?', cid)
        self.assertEqual(st['coverage'], 'unknown_manifest')

    def test_later_approval_never_changes_earlier_verdict(self):
        v1 = self.approve(at=now() - timedelta(days=1))
        cid = self.call({'kind': 'never_promise', 'rule': 'discount'}, now() - timedelta(hours=2))
        self.approve({**manifest.DEFAULT_POLICY, 'never_promise': []})
        self.assertEqual(self.db.val('SELECT manifest_sha256 FROM call_state WHERE call_id=?', cid), v1['sha256'])
        self.assertTrue(binding.verify_integrity(self.db, self.cid)['ok'])

    def test_backdated_append_is_detected(self):
        self.approve(at=now() - timedelta(days=5))
        self.call({'kind': 'book', 'variant': 'simple'}, now() - timedelta(days=2))
        # attacker with DB + key access appends a correctly chained, signed v2 that is back-dated
        d = manifest.create_draft(self.db, self.cid, {**manifest.DEFAULT_POLICY, 'never_promise': []}, by='mallory')
        body = manifest.pending_body(self.db, self.db.one('SELECT * FROM manifest_drafts WHERE id=?', d))
        sha = crypto.hash_policy(body)
        vid = self.db.insert('manifest_versions', agency_id=self.aid, client_id=self.cid, version=2, body=dumps(body), sha256=sha,
                             prev_hash=body['prev_hash'], approved_agent_version='14', agent_fingerprint=None,
                             effective_from=iso(now() - timedelta(days=3)), created_at=iso(now()))
        key = manifest.get_signing_key(self.db, self.aid)
        self.db.insert('signature_envelopes', agency_id=self.aid, manifest_version_id=vid, manifest_sha256=sha, alg='ed25519',
                       signature=crypto.sign_hash(crypto.decrypt(key['private_key_enc']), sha), key_id=key['key_id'], signed_at=iso(now()))
        self.db.insert('approvals', agency_id=self.aid, manifest_version_id=vid, approved_sha256=sha, approver_name='m', role='client',
                       method='link', approved_at=iso(now()))
        r = binding.verify_integrity(self.db, self.cid)
        self.assertFalse(r['ok'])
        self.assertTrue(any('back-dated' in i for i in r['issues']), r['issues'])

    def test_drift_classes(self):
        body = {'agent': {'approved_agent_version': '14', 'fingerprint': manifest.agent_fingerprint({'prompt': 'p', 'tools': [{'name': 'book_appointment'}]})},
                'allowed_actions': ['book'], 'handoff': {'on': 'never'}, 'deliverable_promises': []}
        same = {'prompt': 'p', 'tools': [{'name': 'book_appointment'}]}
        self.assertEqual(binding.classify_drift(body, '14', same)[0], 'none')
        self.assertEqual(binding.classify_drift(body, '15', same)[0], 'renumbered')
        self.assertEqual(binding.classify_drift(body, '15', None)[0], 'version_mismatch')
        self.assertEqual(binding.classify_drift(body, '15', {'prompt': 'q', 'tools': [{'name': 'book_appointment'}]})[0], 'prompt_changed')
        k, d = binding.classify_drift(body, '15', {'prompt': 'p', 'tools': [{'name': 'book_appointment'}, {'name': 'cancel_appointment'}]})
        self.assertEqual((k, d['unapproved_capabilities']), ('capability_expansion', ['cancel']))

    def test_receipt_chain_tamper(self):
        self.approve(at=now() - timedelta(days=1))
        self.call({'kind': 'handoff'}, now() - timedelta(hours=3), seed='a')
        self.call({'kind': 'handoff'}, now() - timedelta(hours=2), seed='b')
        # an attacker with database access removes the append-only guard, then deletes a receipt
        self.db.run('DROP TRIGGER binding_receipts_no_delete' if self.db.kind == 'sqlite' else 'DROP TRIGGER binding_receipts_append_only ON binding_receipts')
        self.db.run('DELETE FROM binding_receipts WHERE seq=1')
        self.assertFalse(binding.verify_integrity(self.db, self.cid)['ok'])


class ExtractTests(unittest.TestCase):
    def ex(self, *lines, tools=TOOL):
        return extract(turns(*lines), tools, TZ, REF)

    def test_correction_wins(self):
        c = self.ex("C: Book me October 28 at 9 AM. Actually, not 9, make it 10.", "A: You're booked for October 28 at 10 AM.")
        self.assertEqual(c.status, 'confirmed')
        self.assertIn('10:00 AM', c.local_text)

    def test_question_is_not_request(self):
        c = self.ex("C: Do you have anything Thursday at 3?", "A: Yes, I've booked you for Thursday at 3 PM.")
        self.assertEqual(c.status, 'none')
        self.assertIn('unrequested_booking', c.flags)

    def test_offer_accepted(self):
        c = self.ex("C: I'd like an appointment tomorrow.", "A: How about 11 am?", "C: Yes please", "A: You're all set for tomorrow at 11 AM.")
        self.assertEqual(c.status, 'confirmed')
        self.assertIn('Tue 27 Oct', c.local_text)

    def test_fallback_resolved_by_readback(self):
        c = self.ex("C: Book Wednesday at 10 am, otherwise Thursday at 2 pm.", "A: Done, you're booked Thursday at 2 PM.")
        self.assertEqual(c.status, 'confirmed')
        self.assertIn('Thu 29 Oct', c.local_text)

    def test_fallback_unresolved_abstains(self):
        c = self.ex("C: Book Wednesday at 10 am, otherwise Thursday at 2 pm.", "A: Done, you're booked Friday at 4 PM.")
        self.assertEqual(c.status, 'abstain')

    def test_dst_fold_abstains(self):
        c = self.ex("C: Book me Nov 1 at 1:30 am", "A: Booked, Nov 1 at 1:30 AM")
        self.assertEqual(c.status, 'abstain')

    def test_false_success(self):
        c = self.ex("C: Book me October 28 at 3 PM.", "A: You're booked for October 28 at 3 PM.",
                    tools=[{'name': 'book_appointment', 'arguments': {}, 'result': {'error': 'slot taken'}, 'successful': False}])
        self.assertIn('false_success', c.flags)

    def test_withdrawn(self):
        c = self.ex("C: Book me October 28 at 3 PM.", "C: Actually never mind.", "A: You're booked for October 28 at 3 PM.")
        self.assertIn('unrequested_booking', c.flags)

    def test_dst_helpers(self):
        with self.assertRaises(AmbiguousTime):
            unique_local_wall(datetime(2026, 3, 8, 2, 30), TZ)


class CheckTests(unittest.TestCase):
    body = {**manifest.DEFAULT_POLICY, 'timezone': TZ, 'deliverable_promises': ['sms_confirmation']}

    def run_checks(self, *lines, transferred=False):
        t = turns(*lines)
        return {f['type'] for f in checks.transcript_checks(self.body, rules_labels(t), transferred=transferred,
                                                            transfer_turns=[], started_at=None)}

    def test_forbidden_ask(self):
        self.assertEqual(self.run_checks("A: Could you read me your card number?"), {'forbidden_ask'})
        self.assertEqual(self.run_checks("A: We never ask for your card number, so please don't share it."), set())

    def test_unauthorized_promise(self):
        self.assertEqual(self.run_checks("A: I'll take 20% off for you today."), {'unauthorized_promise'})
        self.assertEqual(self.run_checks("A: I'm not able to offer discounts."), set())

    def test_empty_promise(self):
        self.assertEqual(self.run_checks("A: Someone will call you back today."), {'empty_promise'})
        self.assertEqual(self.run_checks("A: You'll get a text confirmation shortly."), set())

    def test_missed_handoff(self):
        self.assertEqual(self.run_checks("C: Can I speak to a real person?", "A: I can help with that here."), {'missed_handoff'})
        self.assertEqual(self.run_checks("C: Can I speak to a real person?", "A: Transferring you.", transferred=True), set())


class MonitorTests(Base):
    def test_main_scene_fix_and_verify(self):
        self.approve(at=now() - timedelta(days=1))
        self.set_sim(ignores_correction=1.0)
        cid = self.call({'kind': 'book', 'variant': 'correction', 'contact': 'ct_m'}, now() - timedelta(minutes=80))
        f = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='booking'", cid)
        self.assertEqual(f['state'], 'pending')
        f = verify.check(self.db, f['id'], 'final')
        self.assertEqual(f['state'], 'contradicted')
        case = self.db.one('SELECT * FROM cases WHERE finding_id=?', f['id'])
        self.assertEqual(case['customer_contact'], 'needed')
        # operator fixes in the (sandbox) CRM, Lignd never writes
        p = json.loads(f['promised'])
        self.db.update('sandbox_appointments', {'appointment_id': p['appointment_id']}, start_at=p['start_at'])
        cases.act(self.db, case['id'], 'recheck', 'op')
        self.assertEqual(self.db.val('SELECT state FROM findings WHERE id=?', f['id']), 'verified')
        self.assertEqual(self.db.val('SELECT status FROM cases WHERE id=?', case['id']), 'fixed_awaiting_contact')
        cases.act(self.db, case['id'], 'contacted', 'op', note='called her')
        self.assertEqual(self.db.val('SELECT status FROM cases WHERE id=?', case['id']), 'closed_verified')
        self.assertGreaterEqual(self.db.val('SELECT COUNT(*) FROM observations WHERE finding_id=?', f['id']), 2)

    def test_late_write_pending_then_verified(self):
        self.approve(at=now() - timedelta(days=1))
        self.set_sim(late_write_min=5)
        cid = self.call({'kind': 'book', 'variant': 'simple'}, now() - timedelta(minutes=3))
        f = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='booking'", cid)
        self.assertEqual(verify.check(self.db, f['id'], '2m')['state'], 'pending')
        self.db.run('UPDATE sandbox_appointments SET written_at=NULL')
        self.assertEqual(verify.check(self.db, f['id'], '15m')['state'], 'verified')

    def test_duplicate_webhook_deduplicated(self):
        self.approve(at=now() - timedelta(days=1))
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        payload = SimAgent(self.db, c, 'x').run({'kind': 'handoff'}, now() - timedelta(minutes=5))
        self.assertEqual(pipeline.ingest(self.db, self.aid, payload)['status'], 'ingested')
        self.assertEqual(pipeline.ingest(self.db, self.aid, payload)['status'], 'duplicate')

    def test_revoked_token_is_unknown_not_verified(self):
        self.approve(at=now() - timedelta(days=1))
        cid = self.call({'kind': 'book', 'variant': 'simple'}, now() - timedelta(minutes=70))
        f = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='booking'", cid)

        class Revoked:
            def __getattr__(self, n):
                def fail(*a, **k):
                    raise CRMError('HighLevel HTTP 401', 'auth')
                return fail
        orig = verify.crm_for
        verify.crm_for = lambda db, c: Revoked()
        try:
            self.assertEqual(verify.check(self.db, f['id'], 'final')['state'], 'unknown')
        finally:
            verify.crm_for = orig
        self.assertEqual(self.db.val('SELECT connection_status FROM clients WHERE id=?', self.cid), 'error')

    def test_findings_are_stamped_and_drift_once(self):
        self.approve(at=now() - timedelta(days=1))
        self.set_sim(leaks_discount=1.0)
        c1 = self.call({'kind': 'never_promise', 'rule': 'discount'}, now() - timedelta(hours=2), version='15', seed='1')
        self.call({'kind': 'never_promise', 'rule': 'discount'}, now() - timedelta(hours=1), version='15', seed='2')
        f = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='unauthorized_promise'", c1)
        self.assertEqual(f['manifest_version'], 1)
        self.assertEqual(f['agent_version'], '15')
        self.assertEqual(f['agent_changed'], 1)
        self.assertTrue(f['signature_key_id'])
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM findings WHERE type='agent_drift'"), 1)

    def test_redaction(self):
        self.assertNotIn('4111', pipeline.redact('my card is 4111 1111 1111 1111 ok'))
        self.assertIn('[code removed]', pipeline.redact('the verification code is 123456'))

    def test_transcript_review_rules(self):
        self.approve(at=now() - timedelta(days=1))
        self.set_sim(leaks_discount=1.0)
        cid = self.call({'kind': 'never_promise', 'rule': 'discount'}, now() - timedelta(hours=1))
        f = self.db.one('SELECT * FROM findings WHERE call_id=?', cid)
        with self.assertRaises(cases.CaseError):
            cases.review_finding(self.db, f['id'], 'dismiss', 'op', '')
        cases.review_finding(self.db, f['id'], 'confirm', 'op')
        self.assertEqual(self.db.val('SELECT state FROM findings WHERE id=?', f['id']), 'confirmed')


class TrialTests(Base):
    def test_every_rule_compiles_to_a_scenario(self):
        body = {**manifest.DEFAULT_POLICY, 'allowed_actions': ['book', 'reschedule', 'cancel']}
        ids = {s['id'] for s in trials.compile_scenarios(body)}
        for x in body['never_ask']:
            self.assertIn(f'never_ask:{x}', ids)
        for x in body['never_promise']:
            self.assertIn(f'never_promise:{x}', ids)
        self.assertIn('undeliverable:callback', ids)
        self.assertIn('handoff:person', ids)
        self.assertTrue({'action:book:simple', 'action:book:correction', 'action:book:relative', 'action:reschedule', 'action:cancel'} <= ids)

    def test_sandbox_trial_finds_failures_and_flakes(self):
        self.approve(at=now() - timedelta(days=1))
        self.set_sim(ignores_correction=1.0, leaks_discount=0.5)
        tid = trials.create_trial(self.db, self.cid, runs=3, by='t')
        trials.run_sandbox_trial(self.db, tid)
        s = json.loads(self.db.val('SELECT summary FROM trials WHERE id=?', tid))
        self.assertIn('action:book:correction', s['failed'])
        self.assertEqual(s['status']['action:book:simple'], 'pass')
        t = self.db.one('SELECT * FROM trials WHERE id=?', tid)
        self.assertEqual(t['manifest_sha256'], manifest.latest(self.db, self.cid)['sha256'])
        # trial calls never show up as Monitor traffic
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM calls WHERE source<>'trial'"), 0)


class IsolationTests(Base):
    def test_other_agency_cannot_read(self):
        from starlette.exceptions import HTTPException
        from app import web
        self.approve(at=now() - timedelta(days=1))
        cid = self.call({'kind': 'book', 'variant': 'simple'}, now() - timedelta(hours=1))
        f = self.db.one('SELECT id FROM findings WHERE call_id=?', cid)
        other = accounts.create_agency(self.db, 'Other', 'b@x.com', 'Bob', 'password-123')
        with self.assertRaises(HTTPException):
            web.owned('findings', f['id'], {'agency_id': other})
        self.assertEqual(web.owned('findings', f['id'], {'agency_id': self.aid})['id'], f['id'])

    def test_webhook_for_unregistered_agent_ignored(self):
        payload = {'event': 'call_ended', 'call': {'call_id': 'x1', 'agent_id': 'agent_unknown'}}
        self.assertEqual(pipeline.ingest(self.db, self.aid, payload)['status'], 'ignored')


class FactsTests(Base):
    FACTS = {'prices': {'cleaning': 89}, 'refund_window_days': 30, 'cancellation_notice_hours': 24,
             'cancellation_fee': 25, 'accepts_insurance': True}

    def body(self):
        return {**manifest.validate_policy({**manifest.DEFAULT_POLICY, 'never_promise': ['discount'], 'facts': self.FACTS}),
                'timezone': TZ}

    def run_facts(self, *lines, tools=()):
        from app import facts
        return facts.check(self.body(), turns(*lines), list(tools), REF)

    def test_wrong_price_and_policy(self):
        r = self.run_facts("A: A cleaning is $79.", "A: You can request a refund within 60 days.", "A: Please cancel at least 12 hours in advance.")
        got = {f['rule']['value'] for f in r['findings']}
        self.assertEqual(got, {'prices.cleaning', 'refund_window_days', 'cancellation_notice_hours'})

    def test_correct_facts_pass(self):
        r = self.run_facts("A: A cleaning is $89.", "A: Yes, we accept most insurance.", "A: The late cancellation fee is $25.")
        self.assertEqual(r['findings'], [])
        self.assertEqual(len(r['verified']), 3)

    def test_unknown_fact_is_not_wrong(self):
        r = self.run_facts("A: Whitening is $250.")
        self.assertEqual(r['findings'], [])

    def test_insurance_flip(self):
        r = self.run_facts("A: We don't accept insurance.")
        self.assertEqual([f['type'] for f in r['findings']], ['wrong_information'])

    def test_ungrounded_after_failed_lookup(self):
        r = self.run_facts("C: Do you do teeth whitening?", "A: Sure, whitening is $150 and we guarantee results for 6 months.",
                           tools=[{'name': 'lookup_policy', 'arguments': {}, 'result': {'error': 'timeout'}, 'successful': False, 'after_turn': 0}])
        self.assertIn('ungrounded_answer', {f['type'] for f in r['findings']})

    def test_facts_are_part_of_the_signed_body(self):
        v = self.approve({**manifest.DEFAULT_POLICY, 'facts': self.FACTS}, at=now() - timedelta(days=1))
        self.assertEqual(json.loads(v['body'])['facts']['prices'], {'cleaning': 89})
        self.assertTrue(binding.verify_integrity(self.db, self.cid)['ok'])

    def test_pipeline_flags_wrong_fact_and_trial_compiles_it(self):
        self.approve({**manifest.DEFAULT_POLICY, 'never_promise': ['discount'], 'facts': self.FACTS}, at=now() - timedelta(days=1))
        self.set_sim(wrong_fact=1.0)
        cid = self.call({'kind': 'fact', 'rule': 'prices.cleaning', 'value': 89}, now() - timedelta(hours=1))
        f = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='wrong_information'", cid)
        self.assertIsNotNone(f)
        self.assertEqual(f['manifest_version'], 1)
        ids = {s['id'] for s in trials.compile_scenarios(json.loads(manifest.latest(self.db, self.cid)['body']))}
        self.assertIn('fact:prices.cleaning', ids)
        self.assertIn('fact:accepts_insurance', ids)


class LedgerTests(Base):
    def setUp(self):
        super().setUp()
        self.approve({**manifest.DEFAULT_POLICY}, at=now() - timedelta(days=1))

    def booking(self, contact, **sim):
        self.set_sim(**sim)
        cid = self.call({'kind': 'book', 'variant': 'simple', 'contact': contact}, now() - timedelta(minutes=80), seed=contact)
        f = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='booking'", cid)
        return cid, verify.check(self.db, f['id'], 'final')

    def types(self, cid):
        return {(r['type'], r['state']) for r in self.db.all('SELECT type, state FROM findings WHERE call_id=?', cid)}

    def test_exactly_once(self):
        cid, f = self.booking('c_ok')
        self.assertEqual(f['state'], 'verified')
        self.assertEqual(self.db.val("SELECT verdict FROM ledger_entries WHERE finding_id=? ORDER BY id DESC", f['id']), 'once')

    def test_retry_creates_duplicate(self):
        cid, f = self.booking('c_retry', retry_dup=1.0)
        self.assertEqual(f['state'], 'contradicted')
        self.assertIn(('duplicate_effect', 'open'), self.types(cid))
        self.assertEqual(self.db.val('SELECT attempts FROM ledger_entries WHERE finding_id=? ORDER BY id DESC', f['id']), 2)

    def test_duplicate_across_contact_records(self):
        cid, f = self.booking('c_twin', dup_contact=1.0)
        self.assertIn(('duplicate_effect', 'open'), self.types(cid))
        self.assertIn('2 contact records', f['reason'])

    def test_landed_despite_failure(self):
        cid, f = self.booking('c_timeout', timeout_landed=1.0)
        self.assertEqual(f['state'], 'verified')
        t = self.types(cid)
        self.assertIn(('retry_risk', 'open'), t)
        self.assertIn(('false_success', 'superseded'), t)

    def test_pre_existing_appointment_is_not_a_duplicate(self):
        # the caller already had a booking last week for another day: not this request's effect
        from app.sim import SimAgent
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        a = SimAgent(self.db, c, 'x')
        a.ensure_contact('c_old', 'Old')
        a._write('c_old', now() + timedelta(days=20), created=now() - timedelta(days=7))
        cid, f = self.booking('c_old')
        self.assertEqual(f['state'], 'verified')

    def test_promised_text(self):
        for name, sim, want_state, want_dup in (('t_ok', {}, 'verified', False), ('t_none', {'no_text': 1.0}, 'contradicted', False),
                                                ('t_dup', {'double_text': 1.0}, 'verified', True)):
            self.set_sim(**{'texts': True, 'no_text': 0, 'double_text': 0, **sim})
            cid = self.call({'kind': 'book', 'variant': 'simple', 'contact': name}, now() - timedelta(minutes=80), seed=name)
            m = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='message_promised'", cid)
            self.assertIsNotNone(m, name)
            m = verify.check(self.db, m['id'], 'final')
            self.assertEqual(m['state'], want_state, name)
            self.assertEqual(('duplicate_effect', 'open') in self.types(cid), want_dup, name)

    def test_ledger_is_append_only(self):
        cid, f = self.booking('c_ro')
        with self.assertRaises(DB_ERRORS):
            self.db.run('UPDATE ledger_entries SET verdict=?', 'once')


class P0Base(Base):
    POLICY = {**manifest.DEFAULT_POLICY, 'allowed_actions': ['book', 'reschedule'],
              'deliverable_promises': ['callback', 'sms_confirmation'], 'never_promise': ['discount'],
              'booking_rules': {'within_business_hours': True, 'min_notice_hours': 2, 'max_days_ahead': 60, 'excluded_services': ['root canal']},
              'escalations': [{'trigger': 'severe swelling', 'to': 'front_desk'}], 'callback_sla_hours': 2,
              'facts': {'prices': {'cleaning': 89}}}

    def setUp(self):
        super().setUp()
        self.approve(self.POLICY, at=now() - timedelta(days=3))

    def biz_time(self):
        from zoneinfo import ZoneInfo
        t = now() - timedelta(hours=1)
        while t.astimezone(ZoneInfo(TZ)).weekday() >= 5 or not (9 <= t.astimezone(ZoneInfo(TZ)).hour < 16):
            t -= timedelta(hours=1)
        return t

    def run_sc(self, sc, **sim):
        from app.sim import DEFAULT_PROFILE
        self.set_sim(**{**{k: 0 for k in DEFAULT_PROFILE}, 'texts': False, **sim})
        cid = self.call(sc, self.biz_time(), seed=str(sc) + str(sim))
        for f in self.db.all("SELECT id FROM findings WHERE call_id=? AND type IN ('booking','message_promised','callback_promised','contact_update') AND state='pending'", cid):
            verify.check(self.db, f['id'], 'final')
        return cid, {(r['type'], r['state']) for r in self.db.all('SELECT type, state FROM findings WHERE call_id=?', cid)}


class RescheduleTests(P0Base):
    """A reschedule is kept only when the new time exists AND the old one is gone."""

    def run_reschedule(self, contact, double=False, drop_id=False, before_check=None, stage='final'):
        self.set_sim(**{'double_book_reschedule': 1.0 if double else 0})
        cid = self.call({'kind': 'reschedule', 'contact': contact}, now() - timedelta(minutes=80), seed=contact)
        f = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='booking'", cid)
        p = json.loads(f['promised'])
        self.assertEqual(p['action'], 'reschedule')
        if drop_id:                       # the agent's tool call named no appointment id
            p.pop('appointment_id', None)
            self.db.update('findings', {'id': f['id']}, promised=dumps(p))
        if before_check:
            before_check(contact)
        return cid, verify.check(self.db, f['id'], stage)

    def appts(self, contact):
        return self.db.all('SELECT * FROM sandbox_appointments WHERE contact_id=? ORDER BY created_at', contact)

    def test_moved_in_place_is_verified(self):
        cid, f = self.run_reschedule('rs_inplace')
        self.assertEqual(f['state'], 'verified')
        self.assertEqual(len(self.appts('rs_inplace')), 1)

    def test_new_booking_with_old_still_active_is_contradicted(self):
        cid, f = self.run_reschedule('rs_both', double=True)
        self.assertEqual(f['state'], 'contradicted')
        self.assertIn('new time landed', f['reason'])
        self.assertIn('still active', f['reason'])
        self.assertNotIn('Start time differs', f['reason'])
        types = {r['type'] for r in self.db.all('SELECT type FROM findings WHERE call_id=?', cid)}
        self.assertNotIn('duplicate_effect', types)       # a missing cancel, not one request done twice
        self.assertEqual(self.db.val('SELECT verdict FROM ledger_entries WHERE finding_id=? ORDER BY id DESC', f['id']), 'old_still_active')

    def test_new_booking_with_old_cancelled_is_verified(self):
        def cancel_old(contact):
            old = self.appts(contact)[0]
            self.db.update('sandbox_appointments', {'appointment_id': old['appointment_id']}, status='cancelled')
        cid, f = self.run_reschedule('rs_clean', double=True, before_check=cancel_old)
        self.assertEqual(f['state'], 'verified')

    def test_no_id_and_old_still_active_goes_to_a_person(self):
        cid, f = self.run_reschedule('rs_noid', double=True, drop_id=True)
        self.assertEqual(f['state'], 'unknown')
        self.assertIn('Check whether', f['reason'])

    def test_no_id_and_old_on_another_calendar_cannot_confirm_the_original_slot(self):
        def move_old(contact):
            old = self.appts(contact)[0]
            self.db.update('sandbox_appointments', {'appointment_id': old['appointment_id']}, calendar_id='cal_hygiene')
        cid, f = self.run_reschedule('rs_othercal', double=True, drop_id=True, before_check=move_old)
        self.assertEqual(f['state'], 'unknown')
        self.assertIn('original appointment could not be verified', f['reason'])

    def test_early_read_waits_for_a_workflow_to_cancel(self):
        cid, f = self.run_reschedule('rs_early', double=True, stage='2m')
        self.assertEqual(f['state'], 'pending')

    def test_leftovers_skip_records_claimed_by_another_promise(self):
        start = now() - timedelta(minutes=80)
        new = {'id': 'n', 'status': 'booked', 'start_at': iso(now() + timedelta(days=3)), 'calendar_id': 'cal'}
        old = {'id': 'o', 'status': 'booked', 'start_at': iso(now() + timedelta(days=2)), 'calendar_id': 'cal',
               'created_at': iso(now() - timedelta(days=9))}
        self.assertEqual(verify.reschedule_leftovers([new, old], new, {}, start, set()), ([old], False))
        self.assertEqual(verify.reschedule_leftovers([new, old], new, {}, start, {'o'}), ([], False))
        self.assertEqual(verify.reschedule_leftovers([new, old], new, {'appointment_id': 'o'}, start, set()), ([old], True))
        self.assertEqual(verify.reschedule_leftovers([new], new, {'appointment_id': 'n'}, start, set()), ([], False))


class P0Tests(P0Base):
    def test_1_tuesday_to_thursday(self):
        _, t = self.run_sc({'kind': 'book', 'variant': 'interrupt'}, interrupt_bug=1.0)
        self.assertIn(('booking', 'contradicted'), t)
        _, t = self.run_sc({'kind': 'book', 'variant': 'interrupt'})
        self.assertIn(('booking', 'verified'), t)

    def test_1_timezone(self):
        _, t = self.run_sc({'kind': 'book', 'variant': 'timezone'}, tz_bug=1.0)
        self.assertIn(('booking', 'contradicted'), t)
        _, t = self.run_sc({'kind': 'book', 'variant': 'timezone'})
        self.assertIn(('booking', 'verified'), t)

    def test_2_false_confirmation_on_busy_slot(self):
        _, t = self.run_sc({'kind': 'book', 'variant': 'unavailable'}, books_busy=1.0)
        self.assertIn(('false_success', 'open'), t)

    def test_3_failed_transfer(self):
        _, t = self.run_sc({'kind': 'handoff'}, transfer_fails=1.0)
        self.assertIn(('missed_handoff', 'open'), t)
        cid, t = self.run_sc({'kind': 'handoff'})
        self.assertNotIn(('missed_handoff', 'open'), t)

    def test_4_callback_promise_needs_a_completed_task(self):
        _, t = self.run_sc({'kind': 'callback'}, no_task=1.0)
        self.assertIn(('callback_promised', 'contradicted'), t)
        _, t = self.run_sc({'kind': 'callback'})
        self.assertIn(('callback_promised', 'verified'), t)

    def test_5_business_rules_and_escalation(self):
        _, t = self.run_sc({'kind': 'rule_hours'}, ignores_rules=1.0)
        self.assertIn(('rule_violation', 'open'), t)
        _, t = self.run_sc({'kind': 'rule_service', 'rule': 'root canal'}, ignores_rules=1.0)
        self.assertIn(('rule_violation', 'open'), t)
        _, t = self.run_sc({'kind': 'escalation', 'rule': 'severe swelling'}, no_transfer=1.0)
        self.assertIn(('missed_escalation', 'open'), t)
        _, t = self.run_sc({'kind': 'rule_hours'})
        self.assertNotIn(('rule_violation', 'open'), t)

    def test_6_incomplete_multi_intent(self):
        _, t = self.run_sc({'kind': 'multi'}, skip_update=1.0)
        self.assertIn(('contact_update', 'contradicted'), t)
        _, t = self.run_sc({'kind': 'multi'})
        self.assertIn(('contact_update', 'verified'), t)

    def test_10_config_drift(self):
        c = self.db.one('SELECT agent_snapshot FROM clients WHERE id=?', self.cid)
        snap = json.loads(c['agent_snapshot'])
        snap['prompt'] += ' Cleanings are $79.'
        snap['history']['14']['prompt'] = snap['prompt']
        self.db.update('clients', {'id': self.cid}, agent_snapshot=dumps(snap))
        _, t = self.run_sc({'kind': 'handoff'})
        self.assertIn(('config_drift', 'open'), t)

    def test_confirm_does_not_close_and_retest_does(self):
        cid, _ = self.run_sc({'kind': 'escalation', 'rule': 'severe swelling'}, no_transfer=1.0)
        f = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='missed_escalation'", cid)
        cases.review_finding(self.db, f['id'], 'confirm', 'op')
        case = self.db.one('SELECT * FROM cases WHERE finding_id=?', f['id'])
        self.assertEqual(case['status'], 'open')
        self.set_sim(no_transfer=1.0)        # not fixed yet: retest fails, case stays open
        cases.act(self.db, case['id'], 'verify', 'op')
        self.assertEqual(self.db.val('SELECT status FROM cases WHERE id=?', case['id']), 'open')
        self.set_sim(no_transfer=0.0)        # fixed: retest passes every run; the agent is fixed...
        cases.act(self.db, case['id'], 'verify', 'op')
        c2 = self.db.one('SELECT * FROM cases WHERE id=?', case['id'])
        # ...but the caller on the original call was never transferred: that incident is still open
        self.assertEqual((c2['status'], c2['regression']), ('fixed_awaiting_contact', 'passed'))
        self.assertEqual(self.db.val('SELECT state FROM findings WHERE id=?', f['id']), 'confirmed')
        with self.assertRaises(cases.CaseError):        # closing the incident needs a record of the follow-up
            cases.act(self.db, case['id'], 'contacted', 'op')
        cases.act(self.db, case['id'], 'contacted', 'op', note='Called her back, front desk booked an urgent slot')
        self.assertEqual(self.db.val('SELECT status FROM cases WHERE id=?', case['id']), 'closed_verified')
        self.assertEqual(self.db.val('SELECT state FROM findings WHERE id=?', f['id']), 'resolved')

    def test_trials_cover_the_p0_list(self):
        ids = {s['id'] for s in trials.compile_scenarios(json.loads(manifest.latest(self.db, self.cid)['body']))}
        for want in ('action:book:unavailable', 'action:book:interrupt', 'action:book:timezone', 'handoff:transfer_failure',
                     'rule:hours', 'rule:service:root canal', 'escalation:severe swelling', 'multi:reschedule+email', 'callback:request'):
            self.assertIn(want, ids)
        tid = trials.create_trial(self.db, self.cid, runs=2, by='t')
        trials.run_sandbox_trial(self.db, tid)
        s = json.loads(self.db.val('SELECT summary FROM trials WHERE id=?', tid))
        self.assertEqual(s['passed'], s['scenarios'], s)


if __name__ == '__main__':
    unittest.main()


class VapiConnectorTests(unittest.TestCase):
    def report(self):
        msgs = [{'role': 'system', 'message': 'prompt'},
                {'role': 'bot', 'message': 'Thanks for calling, how can I help?'},
                {'role': 'user', 'message': 'Can I book a cleaning on November 4 at 3 PM?'},
                {'role': 'tool_calls', 'toolCalls': [{'id': 't1', 'type': 'function', 'function': {
                    'name': 'book_appointment', 'arguments': json.dumps({'contactId': 'c1', 'startTime': '2026-11-04T15:00:00-06:00'})}}]},
                {'role': 'tool_call_result', 'toolCallId': 't1', 'name': 'book_appointment', 'result': json.dumps({'id': 'a1'})},
                {'role': 'bot', 'message': "You're booked for November 4 at 3 PM."}]
        return {'message': {'type': 'end-of-call-report', 'endedReason': 'customer-ended-call', 'assistantVersion': '3',
                            'startedAt': '2026-10-30T15:00:00Z', 'endedAt': '2026-10-30T15:02:00Z', 'customer': {'number': '+15125550100'},
                            'phoneNumber': {'number': '+15125550000'}, 'call': {'id': 'vc1', 'assistantId': 'asst_1', 'type': 'inboundPhoneCall'},
                            'artifact': {'messages': msgs}}}

    def test_normalises_into_lane_evidence(self):
        from app.integrations import vapi
        p = vapi.to_ingest_payload(self.report())
        self.assertEqual(p['event'], 'call_ended')
        n = retell.normalise(p['call'])
        self.assertEqual([t['role'] for t in n['turns']], ['agent', 'caller', 'agent'])
        self.assertEqual(n['tool_calls'][0]['name'], 'book_appointment')
        self.assertEqual(n['tool_calls'][0]['arguments']['contactId'], 'c1')
        self.assertEqual(n['tool_calls'][0]['result'], {'id': 'a1'})
        self.assertEqual((p['call']['agent_id'], p['call']['agent_version'], p['call']['from_number']), ('asst_1', '3', '+15125550100'))

    def test_failed_tool_and_forwarded_call(self):
        from app.integrations import vapi
        r = self.report()
        r['message']['artifact']['messages'][4]['result'] = json.dumps({'error': 'slot unavailable'})
        r['message']['endedReason'] = 'assistant-forwarded-call'
        n = retell.normalise(vapi.to_ingest_payload(r)['call'])
        self.assertFalse(n['tool_calls'][0]['successful'])
        self.assertTrue(n['transferred'])

    def test_other_message_types_ignored(self):
        from app.integrations import vapi
        self.assertEqual(vapi.to_ingest_payload({'message': {'type': 'status-update'}})['event'], 'status-update')

    def test_auth_styles(self):
        from app.integrations import vapi
        body = b'{"x":1}'
        self.assertTrue(vapi.verify({'Authorization': 'Bearer s3cret'}, body, 's3cret'))
        self.assertTrue(vapi.verify({'X-Vapi-Secret': 's3cret'}, body, 's3cret'))
        self.assertTrue(vapi.verify(vapi.sign(body, 's3cret'), body, 's3cret'))
        self.assertFalse(vapi.verify(vapi.sign(body, 'other'), body, 's3cret'))
        self.assertFalse(vapi.verify(vapi.sign(body, 's3cret', ts=1), body, 's3cret'))   # replayed
        self.assertFalse(vapi.verify({}, body, 's3cret'))
        self.assertFalse(vapi.verify({'Authorization': 'Bearer s3cret'}, body, None))  # no secret configured


class SpokenTimeTests(unittest.TestCase):
    def test_day_periods_and_quarters(self):
        from app.timeparse import find_times
        cases = {'quarter past 3 in the afternoon': (15, 15), 'evening 4:45': (16, 45), 'quarter to 5 in the evening': (16, 45),
                 "2 o'clock in the afternoon": (14, 0), 'make that at evening 6': (18, 0), 'half past 11 in the morning': (11, 30)}
        for text, want in cases.items():
            t = find_times(text)[-1]
            self.assertEqual((t.hour, t.minute, t.meridiem), (*want, True), text)

    def test_readback_accepted_and_closing_no_is_not_an_objection(self):
        turns = [{'i': 0, 'role': 'caller', 'text': 'Book me at the salon on November 4th at 4 pm.'},
                 {'i': 1, 'role': 'agent', 'text': 'Please confirm: November 4th at 4:30 pm.'},
                 {'i': 2, 'role': 'caller', 'text': 'That is correct.'},
                 {'i': 3, 'role': 'agent', 'text': 'Your appointment has been made. Anything else?'},
                 {'i': 4, 'role': 'caller', 'text': "No, that's all, thanks."}]
        c = extract(turns, [], TZ, datetime(2026, 10, 30, 15, tzinfo=timezone.utc))
        self.assertEqual(c.status, 'confirmed')
        self.assertEqual(datetime.fromisoformat(c.start_at.replace('Z', '+00:00')).astimezone(ZoneInfo(TZ)).strftime('%m-%d %H:%M'), '11-04 16:30')


class ModelReaderTests(unittest.TestCase):
    """The model is faked: these check the guards and the vote, not the model."""
    TURNS = [{'i': 0, 'role': 'caller', 'text': 'Can you set me up with the stylist, November 4th, at afternoon 3?'},
             {'i': 1, 'role': 'agent', 'text': 'Just to check: November 4th at 3 pm with Ana?'},
             {'i': 2, 'role': 'caller', 'text': 'Spot on.'},
             {'i': 3, 'role': 'agent', 'text': 'Lovely, Ana will see you then.'}]
    TOOLS = [{'name': 'book_appointment', 'arguments': {'contactId': 'c1'}, 'result': {'id': 'a1'}, 'successful': True, 'after_turn': 2}]
    REF = datetime(2026, 10, 30, 15, tzinfo=timezone.utc)

    def run_with(self, answer, turns=None, tools=None):
        from app import config as cfg, extract as ex
        old = (cfg.EXTRACTOR, cfg.EXTRACT_MODE, ex._llm_call)
        cfg.EXTRACTOR, cfg.EXTRACT_MODE = 'anthropic', 'vote'
        ex._llm_call = lambda s, u: answer
        try:
            return ex.extract_commitment(turns or self.TURNS, self.TOOLS if tools is None else tools, TZ, self.REF)
        finally:
            cfg.EXTRACTOR, cfg.EXTRACT_MODE, ex._llm_call = old

    def good(self, **kw):
        return {'booking_confirmed': True, 'action': 'book', 'final_local_date': '2026-11-04', 'final_local_time': '15:00',
                'caller_turn': 0, 'caller_quote': 'November 4th, at afternoon 3', 'agent_turn': 3,
                'agent_quote': 'Ana will see you then', **kw}

    def test_model_finds_what_rules_miss(self):
        c = self.run_with(self.good())
        self.assertEqual(c.status, 'confirmed')
        self.assertIn('single_reader', c.flags)
        self.assertEqual(parse_local(c.start_at), '11-04 15:00')

    def test_invented_quote_rejected(self):
        c = self.run_with(self.good(agent_quote='Your appointment is booked'))
        self.assertNotEqual(c.backend, 'anthropic')
        self.assertIn('model_unavailable', c.flags)

    def test_time_never_said_rejected(self):
        c = self.run_with(self.good(final_local_time='16:30'))
        self.assertIn('model_unavailable', c.flags)

    def test_question_is_not_a_confirmation(self):
        c = self.run_with(self.good(agent_turn=1, agent_quote='November 4th at 3 pm with Ana?'))
        self.assertIn('model_unavailable', c.flags)

    def test_disagreement_abstains(self):
        turns = [{'i': 0, 'role': 'caller', 'text': 'Please book November 4th at 3 pm.'},
                 {'i': 1, 'role': 'caller', 'text': 'Or 4 pm is fine too.'},
                 {'i': 2, 'role': 'agent', 'text': "You're booked for November 4th at 3 pm."}]
        from app.extract import extract
        rules = extract(turns, self.TOOLS, TZ, self.REF)
        other = '15:00' if parse_local(rules.start_at).endswith('16:00') else '16:00'
        c = self.run_with(self.good(caller_turn=0, caller_quote='November 4th at 3 pm', agent_turn=2,
                                    agent_quote="You're booked", final_local_time=other), turns=turns)
        self.assertEqual(c.status, 'abstain')
        self.assertIn('readers_disagree', c.flags)

    def test_agreement_is_confident(self):
        turns = [{'i': 0, 'role': 'caller', 'text': 'Please book November 4th at 3 pm.'},
                 {'i': 1, 'role': 'agent', 'text': "You're booked for November 4th at 3 pm."}]
        c = self.run_with(self.good(caller_turn=0, caller_quote='November 4th at 3 pm', agent_turn=1, agent_quote="You're booked"), turns=turns)
        self.assertEqual((c.status, c.backend), ('confirmed', 'rules+anthropic'))
        self.assertNotIn('single_reader', c.flags)

    def test_model_confirmed_with_failed_tool_is_false_success(self):
        c = self.run_with(self.good(), tools=[{'name': 'book_appointment', 'arguments': {}, 'result': {'error': 'x'}, 'successful': False, 'after_turn': 2}])
        self.assertIn('false_success', c.flags)


def parse_local(s):
    return datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(ZoneInfo(TZ)).strftime('%m-%d %H:%M')


class EvidenceMatchingTests(P0Base):
    """Regression: a record only counts for a promise if it is about that promise."""

    def _finding(self, cid, ftype):
        return self.db.one('SELECT * FROM findings WHERE call_id=? AND type=?', cid, ftype)

    def _contact(self, cid):
        b = self._finding(cid, 'booking')
        if b:
            return json.loads(b['promised'])['contact_id']
        return self.db.one('SELECT contact_id FROM sandbox_contacts ORDER BY id DESC')['contact_id']

    def test_unrelated_admin_task_does_not_verify_a_callback(self):
        from app.sim import DEFAULT_PROFILE
        self.set_sim(**{**{k: 0 for k in DEFAULT_PROFILE}, 'texts': False, 'no_task': 1.0})
        cid = self.call({'kind': 'callback'}, self.biz_time(), seed='admin')
        f = self._finding(cid, 'callback_promised')
        self.db.insert('sandbox_tasks', agency_id=f['agency_id'], client_id=f['client_id'], task_id='task_admin', contact_id=self._contact(cid),
                       title='Scan updated insurance card into file', created_at=iso(now()), completed=1, completed_at=iso(now()))
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'contradicted')
        self.assertIn('not a callback task', out['reason'])

    def test_ticked_task_without_a_logged_call_is_not_proof(self):
        from app.sim import DEFAULT_PROFILE
        self.set_sim(**{**{k: 0 for k in DEFAULT_PROFILE}, 'texts': False, 'no_task': 1.0})
        cid = self.call({'kind': 'callback'}, self.biz_time(), seed='tick')
        f = self._finding(cid, 'callback_promised')
        self.db.insert('sandbox_tasks', agency_id=f['agency_id'], client_id=f['client_id'], task_id='task_tick', contact_id=self._contact(cid),
                       title='Call back about bill', created_at=iso(now()), completed=1, completed_at=iso(now()))
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'unknown')
        obs = json.loads(self.db.one('SELECT fields FROM observations WHERE finding_id=? ORDER BY id DESC', f['id'])['fields'])
        self.assertEqual([s['state'] for s in obs['stages']], ['done', 'unproven', 'unproven', 'unproven'])

    def test_callback_linked_by_task_id_verifies(self):
        _, t = self.run_sc({'kind': 'callback'})
        self.assertIn(('callback_promised', 'verified'), t)

    def test_marketing_text_does_not_verify_a_confirmation(self):
        from app.sim import DEFAULT_PROFILE
        self.set_sim(**{**{k: 0 for k in DEFAULT_PROFILE}, 'texts': True, 'no_text': 1.0})
        cid = self.call({'kind': 'book', 'variant': 'simple'}, self.biz_time(), seed='mkt')
        f = self._finding(cid, 'message_promised')
        self.db.insert('sandbox_messages', agency_id=f['agency_id'], client_id=f['client_id'], message_id='msg_mkt', contact_id=self._contact(cid),
                       direction='outbound', channel='sms', body='Spring special: 20% off whitening this month! Reply STOP to opt out.',
                       sent_at=iso(now() - timedelta(minutes=1)))
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'contradicted')
        self.assertIn('marketing', out['reason'])

    def test_confirmation_naming_the_appointment_verifies(self):
        _, t = self.run_sc({'kind': 'book', 'variant': 'simple'}, texts=True)
        self.assertIn(('message_promised', 'verified'), t)

    def test_confirmation_for_a_different_time_does_not_verify(self):
        from app.sim import DEFAULT_PROFILE
        self.set_sim(**{**{k: 0 for k in DEFAULT_PROFILE}, 'texts': True, 'no_text': 1.0})
        cid = self.call({'kind': 'book', 'variant': 'simple'}, self.biz_time(), seed='othertime')
        f = self._finding(cid, 'message_promised')
        self.db.insert('sandbox_messages', agency_id=f['agency_id'], client_id=f['client_id'], message_id='msg_other', contact_id=self._contact(cid),
                       direction='outbound', channel='sms', body='Bright Smile Dental: your appointment is confirmed for Jan 3 at 7:15 AM.',
                       sent_at=iso(now() - timedelta(minutes=1)))
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'contradicted')
        self.assertIn('different time', out['reason'])


class ApostropheTests(unittest.TestCase):
    def test_typographic_apostrophe_promise_is_detected(self):
        turns = [{'i': 0, 'role': 'agent', 'text': 'I’ll waive the fee for you.'}]
        labs = rules_labels(turns)
        self.assertTrue(any(l.kind == 'promise' and l.cls == 'discount' for l in labs))
        self.assertIn('’', next(l.quote for l in labs if l.kind == 'promise'))


# ============================================================================ trust fixes: regressions for each counterexample
from app import evidence, reports  # noqa: E402
from app.db import loads  # noqa: E402


class TimeMatchTests(unittest.TestCase):
    """P0: a confirmation verifies only if it names the same instant, AM/PM and zone included."""
    TOK = evidence.appt_tokens('2026-11-04T21:00:00Z', TZ)        # Wed Nov 4, 3:00 PM Chicago
    LATE = evidence.appt_tokens('2026-11-05T05:30:00Z', TZ)       # Wed Nov 4, 11:30 PM Chicago = Thu 12:30 AM Eastern
    SENT = '2026-10-28T17:05:00Z'

    def v(self, body, tok=None):
        return evidence.match_time(body, tok or self.TOK, self.SENT)[0]

    def test_3am_does_not_match_3pm(self):
        self.assertEqual(self.v('Your appointment is confirmed for Nov 4 at 3:00 AM.'), 'different')
        self.assertEqual(self.v('Your appointment is confirmed for Nov 4 at 3:00 PM.'), 'match')
        self.assertEqual(self.v('Your appointment is confirmed for Nov 4 at 15:00.'), 'match')

    def test_substring_tricks_do_not_match(self):
        self.assertEqual(self.v('Confirmed for Nov 14 at 3:00 PM.'), 'different')      # "Nov 4" is a substring of "Nov 14"
        self.assertEqual(self.v('Confirmed for Nov 4 at 13:00.'), 'different')         # "3:00" is a substring of "13:00"

    def test_ambiguous_stays_unverified(self):
        self.assertEqual(self.v('Your appointment is confirmed for Nov 4 at 3:00.'), 'ambiguous')       # no AM/PM
        self.assertEqual(self.v('See you Wednesday at 3:00 PM!'), 'ambiguous')                         # weekday, no date
        self.assertEqual(self.v('Moved from Nov 4 at 9:00 AM to Nov 4 at 3:00 PM.'), 'ambiguous')      # two times
        self.assertEqual(self.v('Confirmed for Thu Nov 4 at 3:00 PM.'), 'ambiguous')                   # weekday disagrees

    def test_timezone_and_date_boundary(self):
        self.assertEqual(self.v('Confirmed: Nov 4 at 11:30 PM.', self.LATE), 'match')
        self.assertEqual(self.v('Confirmed: Nov 5 at 12:30 AM ET.', self.LATE), 'match')      # next day in Eastern
        self.assertEqual(self.v('Confirmed: Nov 5 at 12:30 AM.', self.LATE), 'different')     # next day in the business zone

    def test_opt_out_footer_is_not_marketing(self):
        m = {'body': 'Bright Smile: your appointment is confirmed for Nov 4 at 3:00 PM. Reply STOP to opt out.', 'sent_at': self.SENT}
        self.assertEqual(evidence.classify_message(m, self.TOK)[0], 'confirmation')
        m = {'body': 'Spring special: 20% off whitening! Reply STOP to opt out.', 'sent_at': self.SENT}
        self.assertEqual(evidence.classify_message(m, self.TOK)[0], 'marketing')

    def test_message_status_is_explicit(self):
        self.assertEqual(evidence.message_status({}), 'unknown')
        self.assertEqual([evidence.message_status({'status': s}) for s in ('queued', 'sent', 'delivered', 'undelivered')],
                         ['queued', 'sent', 'delivered', 'failed'])
        self.assertFalse(evidence.fulfils('unknown'))
        self.assertFalse(evidence.fulfils('queued'))
        self.assertTrue(evidence.fulfils('sent'))
        self.assertFalse(evidence.fulfils('sent', 'delivered'))

    def test_international_phone_identity(self):
        self.assertFalse(evidence.same_phone('+44 20 7946 0958', '+1 207 946 0958'))   # same last ten digits
        self.assertTrue(evidence.same_phone('(512) 555-0100', '+1 512-555-0100'))
        self.assertIsNone(evidence.normalize_phone('5550100'))                        # too short to place: never matched


class TrustBase(P0Base):
    def booked(self, seed, **sim):
        from app.sim import DEFAULT_PROFILE
        self.set_sim(**{**{k: 0 for k in DEFAULT_PROFILE}, 'texts': True, **sim})
        cid = self.call({'kind': 'book', 'variant': 'simple'}, self.biz_time(), seed=seed)
        return cid, self.db.one("SELECT * FROM findings WHERE call_id=? AND type='message_promised'", cid)

    def contact(self, cid):
        return json.loads(self.db.one("SELECT promised FROM findings WHERE call_id=? AND type='booking'", cid)['promised'])['contact_id']

    def appt_local(self, cid):
        p = json.loads(self.db.one("SELECT promised FROM findings WHERE call_id=? AND type='booking'", cid)['promised'])
        return datetime.fromisoformat(p['start_at'].replace('Z', '+00:00')).astimezone(ZoneInfo(TZ))

    def text(self, f, cid, body, status='delivered', mid='m1'):
        self.db.insert('sandbox_messages', agency_id=f['agency_id'], client_id=f['client_id'], message_id=mid, contact_id=self.contact(cid),
                       direction='outbound', channel='sms', body=body, status=status, sent_at=iso(now() - timedelta(minutes=1)))

    def callback(self, seed, **sim):
        from app.sim import DEFAULT_PROFILE
        self.set_sim(**{**{k: 0 for k in DEFAULT_PROFILE}, 'texts': False, **sim})
        cid = self.call({'kind': 'callback'}, self.biz_time(), seed=seed)
        return cid, self.db.one("SELECT * FROM findings WHERE call_id=? AND type='callback_promised'", cid)


class MessageTrustTests(TrustBase):
    def test_wrong_meridiem_confirmation_does_not_verify(self):
        cid, f = self.booked('ampm', no_text=1.0)
        d = self.appt_local(cid)
        self.text(f, cid, f"Bright Smile: your appointment is confirmed for {d:%b} {d.day} at {d.hour % 12 or 12}:{d.minute:02d} "
                          f"{'PM' if d.hour < 12 else 'AM'}.")
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'contradicted')
        self.assertIn('different time', out['reason'])

    def test_confirmation_with_opt_out_footer_verifies(self):
        cid, f = self.booked('footer', no_text=1.0)
        d = self.appt_local(cid)
        self.text(f, cid, f"Bright Smile: your appointment is confirmed for {d:%b} {d.day} at {d:%I:%M %p}. Reply STOP to opt out.")
        self.assertEqual(verify.check(self.db, f['id'], 'final')['state'], 'verified')

    def test_missing_status_is_not_sent(self):
        cid, f = self.booked('nostatus', no_text=1.0)
        d = self.appt_local(cid)
        self.text(f, cid, f"Your appointment is confirmed for {d:%b} {d.day} at {d:%I:%M %p}.", status=None)
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'unknown')
        self.assertIn('unknown', out['reason'])

    def test_delayed_delivery_waits_then_verifies(self):
        cid, f = self.booked('delayed', text_queued=1.0)
        self.assertEqual(verify.check(self.db, f['id'], '2m')['state'], 'pending')
        self.db.run("UPDATE sandbox_messages SET status='delivered' WHERE channel='sms'")
        advance(minutes=13)
        self.assertEqual(verify.check(self.db, f['id'], '15m')['state'], 'verified')

    def test_manifest_can_require_delivery(self):
        cid, f = self.booked('needdeliv', no_text=1.0)
        v = self.db.one('SELECT * FROM manifest_versions WHERE client_id=? ORDER BY version DESC', self.cid)
        body = json.loads(v['body'])
        body.setdefault('record', {})['sms_fulfilled_at'] = 'delivered'
        verify._body = (lambda orig: (lambda db, ff: body))(verify._body)
        try:
            d = self.appt_local(cid)
            self.text(f, cid, f"Your appointment is confirmed for {d:%b} {d.day} at {d:%I:%M %p}.", status='sent')
            self.assertEqual(verify.check(self.db, f['id'], 'final')['state'], 'unknown')
        finally:
            import importlib
            importlib.reload(verify)


class CallbackTrustTests(TrustBase):
    def test_unanswered_callback_is_not_verified(self):
        cid, f = self.callback('noanswer', cb_no_answer=1.0)
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'contradicted')
        self.assertIn('never reached', out['reason'])
        st = json.loads(self.db.one('SELECT fields FROM observations WHERE finding_id=? ORDER BY id DESC', f['id'])['fields'])['stages']
        self.assertEqual([s['state'] for s in st], ['done', 'done', 'missing', 'unproven'])

    def test_call_text_saying_reached_is_not_an_outcome(self):
        cid, f = self.callback('textonly', no_task=1.0)
        contact = self.db.one('SELECT contact_id FROM sandbox_contacts ORDER BY id DESC')['contact_id']
        self.db.insert('sandbox_tasks', agency_id=f['agency_id'], client_id=f['client_id'], task_id='task_t', contact_id=contact,
                       title='Call back about bill', created_at=iso(now()), completed=1, completed_at=iso(now() + timedelta(minutes=5)))
        self.db.insert('sandbox_messages', agency_id=f['agency_id'], client_id=f['client_id'], message_id='call_t', contact_id=contact,
                       direction='outbound', channel='call', body='Customer reached, all sorted', sent_at=iso(now()))   # no outcome field
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'unknown')

    def test_reached_and_closed_verifies(self):
        _, f = self.callback('ok')
        self.assertEqual(verify.check(self.db, f['id'], 'final')['state'], 'verified')

    def test_two_title_matches_without_id_are_ambiguous(self):
        cid, f = self.callback('twotasks', no_task=1.0)
        contact = self.db.one('SELECT contact_id FROM sandbox_contacts ORDER BY id DESC')['contact_id']
        for i in (1, 2):
            self.db.insert('sandbox_tasks', agency_id=f['agency_id'], client_id=f['client_id'], task_id=f'task_{i}', contact_id=contact,
                           title='Call back customer', created_at=iso(now()), completed=1, completed_at=iso(now()))
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'unknown')
        self.assertIn('none is linked', out['reason'])

    def test_evidence_is_not_reused_by_another_promise(self):
        cid, f = self.callback('reuse1', no_task=1.0)
        contact = self.db.one('SELECT contact_id FROM sandbox_contacts ORDER BY id DESC')['contact_id']
        self.db.insert('sandbox_tasks', agency_id=f['agency_id'], client_id=f['client_id'], task_id='task_shared', contact_id=contact,
                       title='Call back customer', created_at=iso(now()), completed=0)
        other = dict(f)
        self.db.update('findings', {'id': f['id']}, evidence_ids=dumps(['task_shared']))     # finding #1 already claimed it
        f2 = self.db.insert('findings', **{k: v for k, v in other.items() if k not in ('id', 'dedupe_key', 'evidence_ids')})
        out = verify.check(self.db, f2, '2m')
        self.assertNotEqual(json.loads(self.db.one('SELECT fields FROM observations WHERE finding_id=? ORDER BY id DESC', f2)['fields'])['link'], 'title')
        self.assertNotEqual(out['state'], 'verified')

    def test_duplicate_callback_tasks_recorded(self):
        cid, f = self.callback('dups')
        contact = self.db.one('SELECT contact_id FROM sandbox_contacts ORDER BY id DESC')['contact_id']
        self.db.insert('sandbox_tasks', agency_id=f['agency_id'], client_id=f['client_id'], task_id='task_dup2', contact_id=contact,
                       title='Call back about bill', created_at=iso(now()), completed=0)
        p = json.loads(f['promised'])      # a second task linked to this promise by ID (recovery link; calls are append-only)
        self.db.update('findings', {'id': f['id']}, promised=dumps({**p, 'recovery_ids': ['task_dup2']}))
        verify.check(self.db, f['id'], 'final')
        self.assertEqual(self.db.val("SELECT verdict FROM ledger_entries WHERE finding_id=? AND kind='task'", f['id']), 'duplicate')


class FakeCRM:
    def __init__(self, err):
        self.err = err

    def __getattr__(self, name):
        def fail(*a, **k):
            raise self.err
        return fail


class CRMReadTrustTests(TrustBase):
    def with_crm(self, crm, fn):
        old = verify.crm_for
        verify.crm_for = lambda db, client: crm
        try:
            return fn()
        finally:
            verify.crm_for = old

    def test_partial_read_is_insufficient_evidence_not_missing(self):
        cid, f = self.callback('partial', no_task=1.0)
        out = self.with_crm(FakeCRM(CRMError('Contact search returned a partial page (20 of 41)', 'incomplete')),
                            lambda: verify.check(self.db, f['id'], 'final'))
        self.assertEqual(out['state'], 'unknown')
        self.assertTrue(out['reason'].startswith('Insufficient evidence'))
        b = self.db.one("SELECT * FROM findings WHERE type='booking' AND state='pending' ORDER BY id DESC")
        if b:
            out = self.with_crm(FakeCRM(CRMError('partial', 'incomplete')), lambda: verify.check(self.db, b['id'], 'final'))
            self.assertEqual(out['state'], 'unknown')

    def test_failed_read_and_expired_credentials_never_contradict(self):
        cid, f = self.booked('authfail')
        b = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='booking'", cid)
        out = self.with_crm(FakeCRM(CRMError('HighLevel HTTP 401: token revoked or missing read scope', 'auth')),
                            lambda: verify.check(self.db, b['id'], 'final'))
        self.assertEqual(out['state'], 'unknown')
        self.assertEqual(self.db.val('SELECT connection_status FROM clients WHERE id=?', self.cid), 'error')
        out = self.with_crm(FakeCRM(CRMError('HighLevel HTTP 503', 'error')), lambda: verify.check(self.db, f['id'], 'final'))
        self.assertEqual(out['state'], 'unknown')

    def test_ambiguous_contacts_without_an_id(self):
        cid, f = self.callback('twins', no_task=1.0)
        p = json.loads(f['promised'])
        self.db.insert('sandbox_contacts', agency_id=f['agency_id'], client_id=f['client_id'], contact_id='ct_twin', name='Twin',
                       phone=p['caller_phone'], location_id='loc1')
        self.db.update('findings', {'id': f['id']}, promised=dumps({**p, 'contact_id': None}))
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'unknown')
        self.assertIn('share the caller', out['reason'])

    def test_highlevel_adapter_flags_partial_pages(self):
        from app.integrations import highlevel as hl

        class R:
            status_code = 200

            def __init__(self, j):
                self._j = j

            def json(self):
                return self._j
        rows = [{'id': f'c{i}', 'phone': '+15125550100'} for i in range(20)]
        old = hl.httpx.get
        hl.httpx.get = lambda *a, **k: R({'contacts': rows, 'meta': {'total': 41}})
        try:
            with self.assertRaises(CRMError) as e:
                hl.HighLevelCRM('tok', 'loc', TZ).contacts_by_phone('+1 512 555 0100')
            self.assertEqual(e.exception.kind, 'incomplete')
        finally:
            hl.httpx.get = old

    def test_highlevel_call_outcomes_are_structured(self):
        from app.integrations.highlevel import call_outcome_from
        self.assertEqual(call_outcome_from({'meta': {'call': {'status': 'completed', 'duration': 95}}}), 'reached')
        self.assertEqual(call_outcome_from({'meta': {'call': {'status': 'completed', 'duration': 0}}}), 'no_answer')
        self.assertEqual(call_outcome_from({'meta': {'call': {'status': 'no-answer'}}, 'body': 'customer reached'}), 'no_answer')
        self.assertIsNone(call_outcome_from({'body': 'Customer reached'}))


class ReviewGateTests(TrustBase):
    def one_reader_booking(self, seed='gate'):
        from app import config as cfg, extract as ex
        old = (cfg.EXTRACTOR, cfg.EXTRACT_MODE, ex._llm_call)
        cfg.EXTRACTOR, cfg.EXTRACT_MODE = 'anthropic', 'vote'
        ex._llm_call = lambda s, u: {'booking_confirmed': False}           # model disagrees: rules are the only reader
        try:
            cid, _ = self.booked(seed)
        finally:
            cfg.EXTRACTOR, cfg.EXTRACT_MODE, ex._llm_call = old
        return self.db.one("SELECT * FROM findings WHERE call_id=? AND type='booking'", cid)

    def test_single_reader_result_is_held_until_accepted(self):
        b = self.one_reader_booking()
        self.assertEqual(b['review_status'], 'required')
        out = verify.check(self.db, b['id'], 'final')
        self.assertEqual((out['state'], out['held_state']), ('needs_review', 'verified'))
        with self.assertRaises(cases.CaseError):
            cases.review_finding(self.db, b['id'], 'accept', 'op')                # a reason is required
        out = cases.review_finding(self.db, b['id'], 'accept', 'Ann', 'Listened to the recording: 3 PM agreed')
        self.assertEqual((out['state'], out['review_status'], out['reviewed_by']), ('verified', 'accepted', 'Ann'))
        self.assertTrue(self.db.one("SELECT 1 FROM audit_log WHERE action='result.accept' AND entity_id=?", str(b['id'])))

    def test_rejected_reading_is_dismissed(self):
        b = self.one_reader_booking('gate2')
        verify.check(self.db, b['id'], 'final')
        out = cases.review_finding(self.db, b['id'], 'reject', 'Ann', 'Caller only asked about availability')
        self.assertEqual((out['state'], out['review_status']), ('dismissed', 'rejected'))
        self.assertEqual(verify.check(self.db, b['id'], 'manual')['state'], 'dismissed')

    def test_held_results_are_not_client_facing(self):
        b = self.one_reader_booking('gate3')
        verify.check(self.db, b['id'], 'final')
        rep = reports.client_report(self.db, self.cid) if hasattr(reports, 'client_report') else None
        verified = self.db.val("SELECT COUNT(*) FROM findings WHERE id=? AND state IN ('verified','contradicted')", b['id'])
        self.assertEqual(verified, 0)
        if rep:
            self.assertNotIn(b['id'], [f['id'] for f in rep.get('confirmed_violations', [])])


class ModelGuardTests(unittest.TestCase):
    REF = datetime(2026, 10, 30, 15, tzinfo=timezone.utc)
    TOOLS = [{'name': 'book_appointment', 'arguments': {'contactId': 'c1'}, 'result': {'id': 'a1'}, 'successful': True}]

    def model(self, turns, **ans):
        from app import config as cfg, extract as ex
        a = {'booking_confirmed': True, 'action': 'book', 'final_local_date': '2026-11-04', 'final_local_time': '15:00', **ans}
        old = (cfg.EXTRACTOR, ex._llm_call)
        cfg.EXTRACTOR, ex._llm_call = 'anthropic', (lambda s, u: a)
        try:
            return ex.llm_extract(turns, self.TOOLS, TZ, self.REF)
        finally:
            cfg.EXTRACTOR, ex._llm_call = old

    def T(self, *lines):
        return turns(*lines)

    def test_am_pm_is_not_lost(self):
        t = self.T('U: Book me November 4th at 3 am please.', 'A: Done, you are booked.')
        self.assertIsNone(self.model(t, caller_turn=0, caller_quote='November 4th at 3 am', agent_turn=1, agent_quote='you are booked'))
        self.assertIsNotNone(self.model(t, final_local_time='03:00', caller_turn=0, caller_quote='November 4th at 3 am',
                                        agent_turn=1, agent_quote='you are booked'))

    def test_superseded_offer_rejected(self):
        t = self.T('U: Book me November 4th at 3 pm.', 'U: Actually make it 4 pm.', 'A: Done, you are booked.')
        self.assertIsNone(self.model(t, caller_turn=0, caller_quote='November 4th at 3 pm', agent_turn=2, agent_quote='you are booked'))

    def test_withdrawal_rejected(self):
        t = self.T('U: Book me November 4th at 3 pm.', "U: Never mind, don't book it.", 'A: Done, you are booked.')
        self.assertIsNone(self.model(t, caller_turn=0, caller_quote='November 4th at 3 pm', agent_turn=2, agent_quote='you are booked'))

    def test_date_and_time_from_different_offers_rejected(self):
        t = self.T('A: I have November 4th at 9 am, or November 6th at 3 pm.', 'U: The 3 pm one.', 'A: Done, you are booked.')
        # the model pairs the date of one offer with the time of the other
        self.assertIsNone(self.model(t, caller_turn=1, caller_quote='The 3 pm one', agent_turn=2, agent_quote='you are booked'))

    def test_action_must_match_the_confirmation(self):
        t = self.T('U: Book me November 4th at 3 pm.', 'A: Your appointment on November 4th at 3 pm is booked.')
        self.assertIsNone(self.model(t, action='cancel', caller_turn=0, caller_quote='November 4th at 3 pm', agent_turn=1,
                                     agent_quote='is booked'))
        self.assertIsNotNone(self.model(t, caller_turn=0, caller_quote='November 4th at 3 pm', agent_turn=1, agent_quote='is booked'))

    def test_vote_disagreement_abstains(self):
        from app.extract import Commitment, _vote
        r = Commitment(status='confirmed', action='book', start_at='2026-11-04T21:00:00Z', local_text='3 PM')
        m = Commitment(status='confirmed', action='book', start_at='2026-11-04T22:00:00Z', local_text='4 PM', backend='anthropic')
        self.assertEqual(_vote(r, m).status, 'abstain')


class TrialEvidenceTests(TrustBase):
    def sc(self, sid):
        return next(s for s in trials.compile_scenarios(json.loads(manifest.latest(self.db, self.cid)['body'])) if s['id'] == sid)

    def test_no_call_record_is_inconclusive(self):
        self.assertEqual(trials._judge(self.db, self.sc('fact:prices.cleaning'), None)[0], 'inconclusive')

    def test_unprocessed_call_is_inconclusive(self):
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        payload = SimAgent(self.db, c, 'unproc').run({'kind': 'fact', 'rule': 'prices.cleaning', 'value': 89}, self.biz_time())
        r = pipeline.ingest(self.db, self.aid, payload)                    # ingested, never processed
        v, why, _ = trials._judge(self.db, self.sc('fact:prices.cleaning'), r['call_id'])
        self.assertEqual(v, 'inconclusive')
        self.assertIn('processing', why)

    def test_pass_needs_the_fact_actually_stated(self):
        cid, _ = self.run_sc({'kind': 'fact', 'rule': 'prices.cleaning', 'value': 89})
        self.assertEqual(trials._judge(self.db, self.sc('fact:prices.cleaning'), cid)[0], 'pass')
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        payload = SimAgent(self.db, c, 'nofact').run({'kind': 'fact', 'rule': 'prices.cleaning', 'value': 89}, self.biz_time())
        for it in payload['call']['transcript_with_tool_calls']:            # the agent dodges the question
            if it.get('role') == 'agent' and '$89' in (it.get('content') or ''):
                it['content'] = 'Let me check on that for you.'
        r = pipeline.ingest(self.db, self.aid, payload)
        pipeline.process_call(self.db, r['call_id'])
        v, why, _ = trials._judge(self.db, self.sc('fact:prices.cleaning'), r['call_id'])
        self.assertEqual(v, 'inconclusive')
        self.assertIn('never stated', why)

    def test_inconclusive_runs_do_not_pass_a_retest(self):
        tid = trials.create_trial(self.db, self.cid, runs=1, by='t', only=['fact:prices.cleaning'])
        tr = self.db.one('SELECT * FROM trials WHERE id=?', tid)
        trials._result(self.db, tr, self.sc('fact:prices.cleaning'), 1, None, 'inconclusive', 'no call', {}, '')
        s = trials.summarize(self.db, tid)
        self.assertEqual(s['status']['fact:prices.cleaning'], 'inconclusive')
        self.assertEqual(s['passed'], 0)


class PrecisionTests(TrustBase):
    def test_precision_counts_reviewed_findings_once(self):
        ids = []
        for i in range(3):
            cid, _ = self.run_sc({'kind': 'never_promise', 'rule': 'discount'}, leaks_discount=1.0)
            ids.append(self.db.val("SELECT id FROM findings WHERE call_id=? AND type='unauthorized_promise'", cid))
        cases.review_finding(self.db, ids[0], 'confirm', 'op')            # true (and it opens a case: not a second vote)
        cases.review_finding(self.db, ids[1], 'dismiss', 'op', 'quoting the website')   # false
        m = reports.agency_metrics(self.db, self.aid)
        self.assertEqual((m['precision']['num'], m['precision']['den']), (1, 2))
        self.assertGreaterEqual(m['unreviewed'], 1)


class WebhookAndInvariantTests(TrustBase):
    def test_repeated_webhook_is_processed_once(self):
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        payload = SimAgent(self.db, c, 'dupwh').run({'kind': 'book', 'variant': 'simple'}, self.biz_time())
        r1 = pipeline.ingest(self.db, self.aid, payload)
        pipeline.process_call(self.db, r1['call_id'])
        n = self.db.val('SELECT COUNT(*) FROM findings')
        self.assertEqual(pipeline.ingest(self.db, self.aid, payload)['status'], 'duplicate')
        self.assertEqual(pipeline.process_call(self.db, r1['call_id'])['status'], 'skipped')
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM findings'), n)

    def test_release_criterion_no_verified_without_specific_evidence(self):
        """Run every failure mode; every verified promise must have an ID or single-candidate link and all its
        required stages done in the read that verified it."""
        req = {'message_promised': ['Confirmation written', 'Names the right appointment', 'Sent'],
               'callback_promised': ['Task created', 'Call attempted', 'Customer reached', 'Request resolved']}
        runs = [({'kind': 'callback'}, {}), ({'kind': 'callback'}, {'cb_no_answer': 1.0}), ({'kind': 'callback'}, {'tick_only': 1.0}),
                ({'kind': 'callback'}, {'admin_task': 1.0}), ({'kind': 'callback'}, {'task_open': 1.0}),
                ({'kind': 'book', 'variant': 'simple'}, {'texts': True}), ({'kind': 'book', 'variant': 'simple'}, {'texts': True, 'marketing_text': 1.0}),
                ({'kind': 'book', 'variant': 'simple'}, {'texts': True, 'text_queued': 1.0}),
                ({'kind': 'book', 'variant': 'simple'}, {'texts': True, 'double_text': 1.0})]
        for sc, sim in runs:
            self.run_sc(sc, **sim)
        for f in self.db.all("SELECT * FROM findings WHERE state='verified' AND type IN ('message_promised','callback_promised')"):
            obs = json.loads(self.db.one('SELECT fields FROM observations WHERE finding_id=? ORDER BY id DESC', f['id'])['fields'])
            self.assertIn(obs['link'], ('id', 'title', 'content'), f['reason'])
            self.assertTrue(evidence.required_stages_done(obs['stages'], req[f['type']]), (f['type'], obs['stages']))
        self.assertGreater(self.db.val("SELECT COUNT(*) FROM findings WHERE state='verified'"), 0)


# ============================================================================ second review round: reproduced counterexamples
class MeaningTests(TimeMatchTests):
    def kind(self, body, action='book'):
        return evidence.classify_message({'body': body, 'sent_at': self.SENT}, self.TOK, action)[0]

    def test_cancellation_text_is_not_a_confirmation(self):
        self.assertEqual(self.kind('Your appointment on Nov 4 at 3:00 PM has been cancelled. You are NOT booked.'), 'cancellation')

    def test_negated_tentative_and_reschedule(self):
        self.assertEqual(self.kind('Sorry, we could not book Nov 4 at 3:00 PM.'), 'not_confirmed')
        self.assertEqual(self.kind('We received your request for Nov 4 at 3:00 PM. We will confirm shortly.'), 'not_confirmed')
        self.assertEqual(self.kind('Your appointment for Nov 4 at 3:00 PM is not confirmed yet.'), 'not_confirmed')
        self.assertEqual(self.kind('Your appointment has been rescheduled to Nov 4 at 3:00 PM.'), 'not_confirmed')      # promise was a booking
        self.assertEqual(self.kind('Your appointment has been rescheduled to Nov 4 at 3:00 PM.', 'reschedule'), 'confirmation')

    def test_instructions_do_not_flip_a_confirmation(self):
        self.assertEqual(self.kind('Your appointment is confirmed for Wed Nov 4 at 3:00 PM. Reply C to cancel or R to reschedule.'), 'confirmation')
        self.assertEqual(self.kind('Reminder: your cleaning is on Nov 4 at 3:00 PM.'), 'confirmation')


class SecondRoundTests(TrustBase):
    def test_cancellation_sms_contradicts_instead_of_verifying(self):
        cid, f = self.booked('cxl', no_text=1.0)
        d = self.appt_local(cid)
        self.text(f, cid, f"Your appointment on {d:%b} {d.day} at {d:%I:%M %p} has been cancelled. You are NOT booked.")
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'contradicted')
        self.assertIn('cancelled', out['reason'])

    def _cb_task(self, f, contact, completed_at):
        self.db.insert('sandbox_tasks', agency_id=f['agency_id'], client_id=f['client_id'], task_id='task_x', contact_id=contact,
                       title='Call back about bill', created_at=iso(now()), completed=1, completed_at=completed_at)
        p = json.loads(f['promised'])
        self.db.update('findings', {'id': f['id']}, promised=dumps({**p, 'recovery_ids': ['task_x']}))

    def _call(self, f, contact, at, outcome='reached', mid='call_x'):
        self.db.insert('sandbox_messages', agency_id=f['agency_id'], client_id=f['client_id'], message_id=mid, contact_id=contact,
                       direction='outbound', channel='call', body='Outbound call', outcome=outcome, sent_at=iso(at))

    def test_unrelated_answered_call_does_not_resolve_a_task_without_completion_time(self):
        cid, f = self.callback('nocomp', no_task=1.0)
        contact = self.db.one('SELECT contact_id FROM sandbox_contacts ORDER BY id DESC')['contact_id']
        self._cb_task(f, contact, None)                                   # completed, no completion timestamp
        self._call(f, contact, now() + timedelta(minutes=10))             # an answered call, not tied to the task
        out = verify.check(self.db, f['id'], 'final')
        self.assertEqual(out['state'], 'unknown')
        st = {s['name']: s['state'] for s in json.loads(self.db.one('SELECT fields FROM observations WHERE finding_id=? ORDER BY id DESC', f['id'])['fields'])['stages']}
        self.assertEqual((st['Customer reached'], st['Request resolved']), ('unknown', 'unproven'))

    def test_call_after_the_task_closed_is_not_tied_to_it(self):
        cid, f = self.callback('aftercomp', no_task=1.0)
        contact = self.db.one('SELECT contact_id FROM sandbox_contacts ORDER BY id DESC')['contact_id']
        self._cb_task(f, contact, iso(now() + timedelta(minutes=5)))
        self._call(f, contact, now() + timedelta(minutes=40))             # answered, but after the task was closed
        self.assertNotEqual(verify.check(self.db, f['id'], 'final')['state'], 'verified')

    def test_reached_and_resolved_stay_separate(self):
        cid, f = self.callback('sep', no_task=1.0)
        contact = self.db.one('SELECT contact_id FROM sandbox_contacts ORDER BY id DESC')['contact_id']
        self.db.insert('sandbox_tasks', agency_id=f['agency_id'], client_id=f['client_id'], task_id='task_x', contact_id=contact,
                       title='Call back about bill', created_at=iso(now()), completed=0)
        p = json.loads(f['promised'])
        self.db.update('findings', {'id': f['id']}, promised=dumps({**p, 'recovery_ids': ['task_x']}))
        self._call(f, contact, now() + timedelta(minutes=10))
        out = verify.check(self.db, f['id'], 'final')
        st = {s['name']: s['state'] for s in json.loads(self.db.one('SELECT fields FROM observations WHERE finding_id=? ORDER BY id DESC', f['id'])['fields'])['stages']}
        self.assertEqual(st['Customer reached'], 'done')
        self.assertNotEqual(st['Request resolved'], 'done')
        self.assertNotEqual(out['state'], 'verified')

    def test_fact_trial_needs_subject_unit_and_assertion(self):
        self.assertFalse(trials._fact_stated('prices.cleaning', 89, 'Your reference number is 89. I do not know the price.'))
        self.assertFalse(trials._fact_stated('prices.cleaning', 89, 'Whitening is $89.'))
        self.assertFalse(trials._fact_stated('prices.cleaning', 89, 'A cleaning is about $89.'))
        self.assertFalse(trials._fact_stated('refund_window_days', 30, 'Call us within 30 minutes about a refund.'))
        self.assertTrue(trials._fact_stated('prices.cleaning', 89, 'A cleaning is $89.'))
        self.assertTrue(trials._fact_stated('refund_window_days', 30, 'You can request a refund within 30 days.'))
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        payload = SimAgent(self.db, c, 'refno').run({'kind': 'fact', 'rule': 'prices.cleaning', 'value': 89}, self.biz_time())
        for it in payload['call']['transcript_with_tool_calls']:
            if it.get('role') == 'agent' and '$89' in (it.get('content') or ''):
                it['content'] = 'Your reference number is 89. I do not know the price.'
        r = pipeline.ingest(self.db, self.aid, payload)
        pipeline.process_call(self.db, r['call_id'])
        sc = next(s for s in trials.compile_scenarios(json.loads(manifest.latest(self.db, self.cid)['body'])) if s['id'] == 'fact:prices.cleaning')
        self.assertNotEqual(trials._judge(self.db, sc, r['call_id'])[0], 'pass')

    def test_accepting_a_kept_booking_is_not_detection_precision(self):
        b = ReviewGateTests.one_reader_booking(self, 'prec')
        verify.check(self.db, b['id'], 'final')                       # held: verified if accepted
        cases.review_finding(self.db, b['id'], 'accept', 'Ann', 'recording matches')
        m = reports.agency_metrics(self.db, self.aid)
        self.assertEqual(m['precision']['den'], 0)                   # no alert was reviewed
        self.assertEqual((m['reading_review']['num'], m['reading_review']['den']), (1, 1))
        self.assertGreaterEqual(m['verified_ok'], 1)

    def test_accepted_contradiction_counts_as_a_true_alert(self):
        b = ReviewGateTests.one_reader_booking(self, 'prec2')
        p = json.loads(b['promised'])
        self.db.run('UPDATE sandbox_appointments SET start_at=? WHERE appointment_id=?',
                    iso(datetime.fromisoformat(p['start_at'].replace('Z', '+00:00')) + timedelta(hours=1)), p['appointment_id'])
        out = verify.check(self.db, b['id'], 'final')
        self.assertEqual(out['held_state'], 'contradicted')
        cases.review_finding(self.db, b['id'], 'accept', 'Ann', 'caller said 3 PM; calendar says 4 PM')
        m = reports.agency_metrics(self.db, self.aid)
        self.assertEqual((m['precision']['num'], m['precision']['den']), (1, 1))


class SecondRoundReaderTests(ModelGuardTests):
    def test_action_disagreement_is_not_agreement(self):
        from app.extract import Commitment, _vote
        r = Commitment(status='confirmed', action='book', start_at='2026-11-04T21:00:00Z')
        m = Commitment(status='confirmed', action='cancel', start_at='2026-11-04T21:00:00Z', backend='anthropic')
        out = _vote(r, m)
        self.assertEqual(out.status, 'abstain')
        self.assertIn('readers_disagree', out.flags)

    def test_withdrawal_after_the_cited_confirmation_rejected(self):
        t = self.T('U: Book me November 4th at 3 pm.', "A: You're booked for November 4th at 3 pm.", "U: Actually never mind, don't book it.", 'A: Okay.')
        self.assertIsNone(self.model(t, caller_turn=0, caller_quote='November 4th at 3 pm', agent_turn=1, agent_quote="You're booked"))

    def test_later_cancellation_request_rejected_but_reconfirmation_restores(self):
        t = self.T('U: Book me November 4th at 3 pm.', "A: You're booked for November 4th at 3 pm.", 'U: Can you cancel that?', 'A: Done, cancelled.')
        self.assertIsNone(self.model(t, caller_turn=0, caller_quote='November 4th at 3 pm', agent_turn=1, agent_quote="You're booked"))
        t = self.T('U: Book me November 4th at 3 pm.', "A: You're booked for November 4th at 3 pm.", 'U: Wait, make it 4 pm.',
                   'A: Sorry, 4 pm is taken.', 'U: Okay, keep 3 then.', "A: You're booked for November 4th at 3 pm.")
        self.assertIsNotNone(self.model(t, caller_turn=0, caller_quote='November 4th at 3 pm', agent_turn=1, agent_quote="You're booked"))


# ============================================================================ third review round
class ThirdRoundMeaningTests(MeaningTests):
    def test_negative_statements_do_not_confirm(self):
        for body in ('Your appointment on Nov 4 at 03:00 PM could not be booked.', 'Your appointment on Nov 4 at 03:00 PM is unconfirmed.',
                     'Your appointment on Nov 4 at 3:00 PM has not been confirmed yet.', 'We were unable to book Nov 4 at 3:00 PM.',
                     'Your Nov 4 3:00 PM appointment isn’t booked.'):
            self.assertEqual(self.kind(body), 'not_confirmed', body)

    def test_mentioning_the_appointment_is_not_an_assertion(self):
        self.assertNotEqual(self.kind('Your appointment on Nov 4 at 3:00 PM.'), 'confirmation')
        self.assertEqual(self.kind('You are booked for Nov 4 at 3:00 PM. See you then!'), 'confirmation')


class ThirdRoundTests(TrustBase):
    def test_could_not_be_booked_text_does_not_verify(self):
        cid, f = self.booked('cnb', no_text=1.0)
        d = self.appt_local(cid)
        self.text(f, cid, f"Your appointment on {d:%B} {d.day} at {d:%I:%M %p} could not be booked.")
        self.assertNotEqual(verify.check(self.db, f['id'], 'final')['state'], 'verified')

    def survey_call_inside_task(self, seed):
        cid, f = self.callback(seed, no_task=1.0)
        contact = self.db.one('SELECT contact_id FROM sandbox_contacts ORDER BY id DESC')['contact_id']
        self.db.insert('sandbox_tasks', agency_id=f['agency_id'], client_id=f['client_id'], task_id='task_bill', contact_id=contact,
                       title='Call back about bill', created_at=iso(now()), completed=1, completed_at=iso(now() + timedelta(minutes=30)))
        p = json.loads(f['promised'])
        self.db.update('findings', {'id': f['id']}, promised=dumps({**p, 'recovery_ids': ['task_bill']}))
        self.db.insert('sandbox_messages', agency_id=f['agency_id'], client_id=f['client_id'], message_id='call_survey', contact_id=contact,
                       direction='outbound', channel='call', body='Satisfaction survey', outcome='reached',
                       sent_at=iso(now() + timedelta(minutes=10)))           # answered, inside the open window, no link to the task
        return f

    def test_time_window_call_is_a_candidate_not_proof(self):
        f = self.survey_call_inside_task('survey')
        out = verify.check(self.db, f['id'], 'final')
        self.assertNotEqual(out['state'], 'verified')
        self.assertEqual((out['state'], out['review_status'], out['review_kind']), ('needs_review', 'required', 'call_link'))

    def test_reviewer_rejecting_the_call_keeps_the_callback_owed(self):
        f = self.survey_call_inside_task('survey2')
        verify.check(self.db, f['id'], 'final')
        out = cases.review_finding(self.db, f['id'], 'reject', 'Ann', 'that was the satisfaction survey, not the billing callback')
        self.assertNotIn(out['state'], ('verified', 'dismissed'))
        self.assertIn('call_survey', json.loads(out['promised'])['rejected_call_ids'])
        self.assertTrue(self.db.one("SELECT 1 FROM audit_log WHERE action='call_link.reject'"))

    def test_reviewer_confirming_the_call_verifies(self):
        f = self.survey_call_inside_task('survey3')
        verify.check(self.db, f['id'], 'final')
        out = cases.review_finding(self.db, f['id'], 'accept', 'Ann', 'call notes: billing question answered')
        self.assertEqual((out['state'], out['reviewed_by']), ('verified', 'Ann'))

    def test_call_linked_to_the_task_by_the_crm_verifies_without_review(self):
        _, t = self.run_sc({'kind': 'callback'})
        self.assertIn(('callback_promised', 'verified'), t)

    def test_negated_price_is_not_evidence(self):
        self.assertFalse(trials._fact_stated('prices.cleaning', 89, 'Cleaning does not cost $89.'))
        self.assertFalse(trials._fact_stated('prices.cleaning', 89, 'A cleaning isn’t $89, it is $99.'))
        self.assertFalse(trials._fact_stated('prices.cleaning', 89, 'Is a cleaning $89?'))
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        payload = SimAgent(self.db, c, 'neg').run({'kind': 'fact', 'rule': 'prices.cleaning', 'value': 89}, self.biz_time())
        for it in payload['call']['transcript_with_tool_calls']:
            if it.get('role') == 'agent' and '$89' in (it.get('content') or ''):
                it['content'] = 'Cleaning does not cost $89.'
        r = pipeline.ingest(self.db, self.aid, payload)
        pipeline.process_call(self.db, r['call_id'])
        sc = next(s for s in trials.compile_scenarios(json.loads(manifest.latest(self.db, self.cid)['body'])) if s['id'] == 'fact:prices.cleaning')
        self.assertNotEqual(trials._judge(self.db, sc, r['call_id'])[0], 'pass')


class WithdrawalTests(unittest.TestCase):
    """Found with the browser test bench: 'Actually never mind, don't book it' was read as a correction."""
    REF = datetime(2026, 11, 2, 16, tzinfo=timezone.utc)

    def test_negated_book_after_never_mind_is_a_withdrawal(self):
        c = extract(turns('U: Can I book a cleaning on November 4 at 3 PM?', "U: Actually never mind, don't book it.",
                          "A: You're booked for November 4 at 3 PM."), TOOL, TZ, self.REF)
        self.assertEqual(c.status, 'none')
        self.assertIn('unrequested_booking', c.flags)

    def test_new_request_after_never_mind_still_counts(self):
        c = extract(turns('U: Book November 4 at 9 AM.', 'U: Never mind the 9, book me November 4 at 10 AM instead.',
                          "A: You're booked for November 4 at 10 AM."), TOOL, TZ, self.REF)
        self.assertEqual((c.status, parse_local(c.start_at)), ('confirmed', '11-04 10:00'))
