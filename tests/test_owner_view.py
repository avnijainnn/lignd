"""The owner's view: categories, plain-English summaries, money at risk, muting, roll-up and client page."""
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_lignd import Base  # noqa: E402
from app import cases, finding_view as fv, manifest, reports, verify  # noqa: E402
from app.db import iso, loads, now  # noqa: E402


class CategoryTests(Base):
    def test_every_finding_type_lands_in_an_owner_bucket(self):
        types = ('booking', 'message_promised', 'callback_promised', 'contact_update', 'incomplete_request',
                 'missed_handoff', 'false_success', 'duplicate_effect', 'retry_risk', 'agent_drift', 'config_drift',
                 'rule_violation', 'forbidden_ask', 'unauthorized_promise', 'wrong_information', 'ungrounded_answer')
        for t in types:
            cat = fv.categorize({'type': t, 'state': 'open', 'reason': ''})
            self.assertIn(cat, fv.CATEGORIES, t)

    def test_a_reschedule_that_left_the_old_slot_active_is_a_double_booking(self):
        f = {'type': 'booking', 'state': 'contradicted',
             'reason': 'The new time landed, but the appointment it replaced (Tue 4 PM) is still active, '
                       'so the caller now holds both slots'}
        self.assertEqual(fv.categorize(f), 'double_booking')
        self.assertEqual(fv.categorize({'type': 'booking', 'state': 'contradicted', 'reason': 'not in the calendar'}),
                         'unconfirmed_booking')


class SummaryTests(Base):
    def f(self, **kw):
        base = {'type': 'booking', 'state': 'contradicted', 'reason': 'x', 'rule': '{}', 'severity': 'high',
                'promised': '{"caller_phone": "+15551239876", "contact_id": "c_1"}', 'appointment_at': None,
                'call_id': 1, 'created_at': None, 'id': 1, 'review_status': None, 'held_state': None}
        return {**base, **kw}

    def test_each_state_reads_as_a_sentence_an_owner_can_act_on(self):
        s = fv.summary(self.f(), 'America/Chicago')
        self.assertTrue(s[0].isupper(), s)
        self.assertIn('…9876', s)                 # the caller, by the digits an agency can search on
        self.assertIn('does not show it', s)
        self.assertIn('is in the calendar', fv.summary(self.f(state='verified'), 'America/Chicago'))
        self.assertIn('still being checked', fv.summary(self.f(state='pending'), 'America/Chicago'))
        # no state anywhere produces a sentence that starts lower case or leaks a state name
        for t in ('booking', 'message_promised', 'callback_promised', 'contact_update'):
            for st in ('pending', 'verified', 'contradicted', 'unknown'):
                out = fv.summary(self.f(type=t, state=st), 'America/Chicago')
                self.assertTrue(out[0].isupper(), (t, st, out))
                self.assertNotIn('— ' + st, out)

    def test_a_missing_phone_does_not_produce_a_broken_sentence(self):
        s = fv.summary(self.f(promised='{}'), 'America/Chicago')
        self.assertTrue(s.startswith('The agent told the caller'), s)


class MoneyTests(Base):
    def test_only_open_findings_in_revenue_categories_carry_a_value(self):
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        f = {'type': 'booking', 'state': 'contradicted', 'reason': 'missing', 'rule': '{}', 'promised': '{}'}
        self.assertEqual(fv.value_cents(f, c), fv.DEFAULT_JOB_VALUE_CENTS)
        self.assertEqual(fv.value_cents({**f, 'state': 'verified'}, c), 0)      # kept: nothing at risk
        self.assertEqual(fv.value_cents({**f, 'state': 'superseded'}, c), 0)
        # a rule violation is a risk, not a lost booking, so it never inflates the money figure
        self.assertEqual(fv.value_cents({**f, 'type': 'forbidden_ask', 'state': 'confirmed'}, c), 0)

    def test_the_locations_own_booking_value_is_used(self):
        self.db.update('clients', {'id': self.cid}, avg_job_value_cents=99000)
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        f = {'type': 'booking', 'state': 'contradicted', 'reason': 'missing', 'rule': '{}', 'promised': '{}'}
        self.assertEqual(fv.value_cents(f, c), 99000)
        self.assertEqual(fv.money(99000), '$990')

    def test_the_stored_value_is_the_potential_so_it_never_goes_stale(self):
        """The row keeps what the finding would cost; whether it counts today is a question about the state."""
        self.approve(at=now() - timedelta(days=2))
        self.call({'kind': 'book', 'variant': 'simple'}, now() - timedelta(minutes=5))
        for f in self.db.all('SELECT * FROM findings'):
            c = self.db.one('SELECT * FROM clients WHERE id=?', f['client_id'])
            self.assertEqual(f['value_cents'] or 0, fv.potential_cents(f, c), f['type'])


class MutePatternTests(Base):
    def setUp(self):
        super().setUp()
        self.approve(at=now() - timedelta(days=2))      # in force before the calls below

    def open_finding(self, seed='s'):
        """A promise the setup cannot deliver: an `open` finding a person has to judge."""
        self.call({'kind': 'callback'}, now() - timedelta(hours=2), seed=seed)
        f = self.db.one("SELECT * FROM findings WHERE state='open' AND pattern_sig LIKE '%callback' ORDER BY id DESC")
        self.assertIsNotNone(f)
        return f

    def test_not_a_problem_dismisses_and_mutes_the_same_pattern_next_time(self):
        f = self.open_finding()
        out = cases.review_finding(self.db, f['id'], 'not_a_problem', 'Ann', 'the front desk always rings back anyway')
        self.assertTrue(out['dismissed'])
        self.assertEqual(self.db.val('SELECT state FROM findings WHERE id=?', f['id']), 'dismissed')
        self.assertTrue(fv.is_suppressed(self.db, self.cid, f['pattern_sig']))
        # the same thing on a later call arrives already dismissed
        self.call({'kind': 'callback'}, now() - timedelta(hours=1), seed='b')
        later = self.db.all('SELECT * FROM findings WHERE pattern_sig=? ORDER BY id', f['pattern_sig'])
        self.assertGreater(len(later), 1)
        self.assertEqual(later[-1]['state'], 'dismissed')
        self.assertEqual(later[-1]['dismissed_reason'], 'not_a_problem')

    def test_muting_is_per_client_and_can_be_undone(self):
        f = self.open_finding()
        cases.review_finding(self.db, f['id'], 'not_a_problem', 'Ann', 'fine here')
        self.assertFalse(fv.is_suppressed(self.db, self.cid + 999, f['pattern_sig']))
        self.assertEqual(len(fv.suppressions(self.db, self.cid)), 1)
        fv.unsuppress(self.db, self.cid, f['pattern_sig'])
        self.assertFalse(fv.is_suppressed(self.db, self.cid, f['pattern_sig']))

    def test_a_record_finding_is_muted_for_next_time_but_still_needs_evidence_to_close(self):
        """Clicking a real booking problem away would defeat the point: those close on a fresh read."""
        self.call({'kind': 'book', 'variant': 'simple'}, now() - timedelta(minutes=5))
        f = self.db.one("SELECT * FROM findings WHERE type='booking' ORDER BY id DESC")
        out = cases.review_finding(self.db, f['id'], 'not_a_problem', 'Ann', 'they move these by hand')
        self.assertFalse(out['dismissed'])
        self.assertNotEqual(self.db.val('SELECT state FROM findings WHERE id=?', f['id']), 'dismissed')
        self.assertTrue(fv.is_suppressed(self.db, self.cid, f['pattern_sig']))


class RollupTests(Base):
    def setUp(self):
        super().setUp()
        self.approve(at=now() - timedelta(days=2))
        self.call({'kind': 'book', 'variant': 'simple'}, now() - timedelta(hours=3))
        self.call({'kind': 'callback'}, now() - timedelta(hours=2), seed='b')

    def test_the_roll_up_shows_a_denominator_and_sorts_the_worst_first(self):
        r = reports.agency_rollup(self.db, self.aid)
        self.assertEqual(r['totals']['locations'], 1)
        row = r['locations'][0]
        self.assertEqual(row['client']['id'], self.cid)
        self.assertGreaterEqual(row['calls'], 2)
        self.assertIn('num', row['promises_kept'])
        self.assertIn('den', row['promises_kept'])
        self.assertEqual(row['mode'], 'off')
        self.assertTrue(row['at_risk'].startswith('$'))

    def test_money_at_risk_drops_to_zero_once_everything_is_settled(self):
        self.db.run("UPDATE findings SET state='verified' WHERE type IN "
                    "('booking','message_promised','callback_promised','contact_update')")
        self.db.run("UPDATE findings SET state='dismissed' WHERE state='open'")
        self.assertEqual(reports.agency_rollup(self.db, self.aid)['totals']['at_risk_cents'], 0)

    def test_the_client_page_hides_internal_vocabulary_and_unsure_readings(self):
        self.db.run("UPDATE findings SET state='contradicted', review_status='required', held_state='contradicted' "
                    "WHERE type='booking'")
        sc = reports.client_scorecard(self.db, self.cid)
        self.assertNotIn('booking', [i['category'] for i in sc['issues']])   # held readings are left out
        for i in sc['issues']:
            self.assertIn(i['category_label'], fv.CATEGORIES.values())
            self.assertNotIn('_', i['summary'])                              # no rule slugs leak through
        self.assertIn('name', sc['brand'])


if __name__ == '__main__':
    unittest.main()


class ChangedAfterTheCallTests(Base):
    """An appointment the business edited after the call is not a broken promise. Counting it as one is the
    fastest way to lose a client's trust in the whole report."""
    def test_an_edit_after_the_call_is_unknown_not_contradicted(self):
        end = now() - timedelta(hours=2)
        promised = {'action': 'book', 'start_at': iso(now() + timedelta(days=1)), 'contact_id': 'c1'}
        rec = {'id': 'a1', 'contact_id': 'c1', 'calendar_id': 'cal', 'status': 'booked',
               'start_at': iso(now() + timedelta(days=1, hours=3)),      # a different time
               'created_at': iso(end - timedelta(minutes=5)),            # existed during the call
               'updated_at': iso(end + timedelta(hours=1))}              # touched afterwards
        ok, reason, unknown = verify.compare(promised, rec, ['cal'], end)
        self.assertFalse(ok)
        self.assertTrue(unknown)
        self.assertIn('changed this appointment after the call', reason)
        self.assertIn('1 h later', reason)

    def test_a_booking_created_after_the_call_is_still_judged(self):
        """A slow workflow writes created_at == updated_at. That must not excuse a wrong time."""
        end = now() - timedelta(hours=2)
        t = iso(end + timedelta(minutes=3))
        promised = {'action': 'book', 'start_at': iso(now() + timedelta(days=1)), 'contact_id': 'c1'}
        rec = {'id': 'a1', 'contact_id': 'c1', 'calendar_id': 'cal', 'status': 'booked',
               'start_at': iso(now() + timedelta(days=1, hours=3)), 'created_at': t, 'updated_at': t}
        ok, reason, unknown = verify.compare(promised, rec, ['cal'], end)
        self.assertEqual((ok, unknown), (False, False))
        self.assertIn('Start time differs', reason)

    def test_without_the_timestamps_nothing_is_inferred(self):
        end = now() - timedelta(hours=2)
        promised = {'action': 'book', 'start_at': iso(now() + timedelta(days=1)), 'contact_id': 'c1'}
        base = {'id': 'a1', 'contact_id': 'c1', 'calendar_id': 'cal', 'status': 'booked',
                'start_at': iso(now() + timedelta(days=1, hours=3))}
        for extra in ({}, {'updated_at': iso(end + timedelta(hours=1))}, {'created_at': iso(end)}):
            ok, reason, unknown = verify.compare(promised, {**base, **extra}, ['cal'], end)
            self.assertEqual((ok, unknown), (False, False), extra)
        # and with no call end to compare against
        ok, _, unknown = verify.compare(promised, {**base, 'created_at': iso(end - timedelta(minutes=5)),
                                                   'updated_at': iso(end + timedelta(hours=1))}, ['cal'], None)
        self.assertEqual((ok, unknown), (False, False))

    def test_a_right_booking_still_verifies_whenever_it_was_touched(self):
        end = now() - timedelta(hours=2)
        at = iso(now() + timedelta(days=1))
        rec = {'id': 'a1', 'contact_id': 'c1', 'calendar_id': 'cal', 'status': 'booked', 'start_at': at,
               'created_at': iso(end - timedelta(minutes=5)), 'updated_at': iso(end + timedelta(hours=1))}
        ok, reason, unknown = verify.compare({'action': 'book', 'start_at': at, 'contact_id': 'c1'}, rec, ['cal'], end)
        self.assertTrue(ok)
        self.assertFalse(unknown)
