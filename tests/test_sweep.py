"""Who was told something that has since changed — without re-judging the calls that said it."""
import copy
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_lignd import Base  # noqa: E402
from app import binding, finding_view as fv, manifest, sweep  # noqa: E402
from app.db import loads, now  # noqa: E402

POLICY = copy.deepcopy(manifest.DEFAULT_POLICY)
POLICY['facts'] = {'prices': {'cleaning': 89}, 'refund_window_days': 14, 'cancellation_notice_hours': None,
                   'cancellation_fee': None, 'accepts_insurance': None}


class ChangedFactsTests(Base):
    def body(self, **facts):
        pol = copy.deepcopy(POLICY)
        pol['facts'] = {**POLICY['facts'], **facts}
        return manifest.validate_policy(pol)

    def test_only_a_value_that_really_changed_counts(self):
        a = self.body()
        b = self.body(prices={'cleaning': 99})
        ch = sweep.changed_facts(a, b)
        self.assertEqual([c['key'] for c in ch], ['prices.cleaning'])
        self.assertEqual((ch[0]['old'], ch[0]['new']), (89, 99))
        self.assertEqual(ch[0]['old_text'], '$89')
        self.assertEqual(sweep.changed_facts(a, a), [])

    def test_a_fact_newly_set_or_newly_cleared_is_not_a_change(self):
        """Nobody was told a value Lignd did not have, so nobody needs correcting."""
        a = self.body(cancellation_fee=None)
        b = self.body(cancellation_fee=25)
        self.assertEqual(sweep.changed_facts(a, b), [])
        self.assertEqual(sweep.changed_facts(b, a), [])

    def test_several_facts_at_once(self):
        ch = sweep.changed_facts(self.body(), self.body(prices={'cleaning': 99}, refund_window_days=7))
        self.assertEqual([c['key'] for c in ch], ['prices.cleaning', 'refund_window_days'])


class SweepTests(Base):
    def setUp(self):
        super().setUp()
        self.v1 = self.approve(POLICY, at=now() - timedelta(days=3))

    def quoted_call(self, text, when_hours=36):
        """A call where the agent quoted the old price, bound to v1."""
        started = now() - timedelta(hours=when_hours)
        payload = {'event': 'call_ended', 'call': {
            'call_id': f'call_{when_hours}_{abs(hash(text)) % 9999}', 'agent_id': 'agent_1', 'agent_version': '14',
            'start_timestamp': int(started.timestamp() * 1000),
            'end_timestamp': int((started + timedelta(minutes=4)).timestamp() * 1000),
            'from_number': '+15550009876',
            'transcript': f'User: How much is a cleaning?\nAgent: {text}\nUser: Thanks.'}}
        from app import pipeline
        r = pipeline.ingest(self.db, self.aid, payload)
        pipeline.process_call(self.db, r['call_id'])
        return r['call_id']

    def change_price(self, to=99):
        pol = copy.deepcopy(POLICY)
        pol['facts'] = {**POLICY['facts'], 'prices': {'cleaning': to}}
        return self.approve(pol)

    def test_a_caller_told_the_old_price_is_found(self):
        cid = self.quoted_call('A cleaning is $89.')
        v2 = self.change_price(99)
        out = sweep.sweep(self.db, self.cid)
        self.assertEqual([c['key'] for c in out['changes']], ['prices.cleaning'])
        self.assertEqual(len(out['findings']), 1)
        self.assertEqual(out['findings'][0]['call_id'], cid)
        f = self.db.one('SELECT * FROM findings WHERE type=?', 'fact_superseded')
        self.assertEqual(f['state'], 'open')
        self.assertIn('$89', f['reason'])
        self.assertIn('$99', f['reason'])
        self.assertIn('right at the time', f['reason'])
        self.assertEqual(loads(f['rule'])['changed_in_version'], v2['version'])
        # it reads as an action for an owner, and costs nothing: it is a call to make, not a lost booking
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        view = fv.enrich(f, c)
        self.assertEqual(view['category'], 'needs_correction')
        self.assertEqual(view['value_cents'], 0)
        self.assertIn('…9876', view['summary'])

    def test_the_original_call_is_not_re_judged(self):
        """The whole point: that call was right under the version in force when it started."""
        cid = self.quoted_call('A cleaning is $89.')
        before = {(r['id'], r['type'], r['state'], r['manifest_sha256'])
                  for r in self.db.all('SELECT * FROM findings WHERE call_id=?', cid)}
        state_before = self.db.one('SELECT * FROM call_state WHERE call_id=?', cid)
        self.change_price(99)
        sweep.sweep(self.db, self.cid)
        after = {(r['id'], r['type'], r['state'], r['manifest_sha256'])
                 for r in self.db.all("SELECT * FROM findings WHERE call_id=? AND type<>'fact_superseded'", cid)}
        self.assertEqual(before, after)                       # not one existing finding changed
        state_after = self.db.one('SELECT * FROM call_state WHERE call_id=?', cid)
        self.assertEqual(state_before['manifest_sha256'], state_after['manifest_sha256'])
        self.assertTrue(binding.verify_integrity(self.db, self.cid)['ok'])
        # the new finding is stamped with the version that judged the call, not the one that changed the fact
        f = self.db.one('SELECT * FROM findings WHERE type=?', 'fact_superseded')
        self.assertEqual(f['manifest_version'], 1)
        self.assertEqual(f['manifest_sha256'], self.v1['sha256'])

    def test_a_caller_who_was_told_the_new_value_is_left_alone(self):
        self.quoted_call('A cleaning is $99.')
        self.change_price(99)
        out = sweep.sweep(self.db, self.cid)
        self.assertEqual(out['findings'], [])

    def test_a_call_that_never_mentioned_the_fact_is_left_alone(self):
        self.quoted_call('We can see you Thursday morning.')
        self.change_price(99)
        self.assertEqual(sweep.sweep(self.db, self.cid)['findings'], [])

    def test_running_it_twice_adds_nothing(self):
        self.quoted_call('A cleaning is $89.')
        self.change_price(99)
        first = sweep.sweep(self.db, self.cid)
        second = sweep.sweep(self.db, self.cid)
        self.assertEqual(len(first['findings']), 1)
        self.assertEqual(second['findings'], [])
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM findings WHERE type='fact_superseded'"), 1)

    def test_a_version_that_changed_no_facts_sweeps_nothing(self):
        self.quoted_call('A cleaning is $89.')
        pol = copy.deepcopy(POLICY)
        pol['never_ask'] = ['card_number']
        self.approve(pol)
        out = sweep.sweep(self.db, self.cid)
        self.assertEqual(out['changes'], [])
        self.assertIn('changed no business facts', out['note'])

    def test_one_approved_version_has_nothing_to_compare(self):
        out = sweep.sweep(self.db, self.cid)
        self.assertEqual(out['findings'], [])
        self.assertIn('two approved versions', out['note'])

    def test_calls_after_the_change_are_out_of_scope(self):
        """A call under the new version is judged by it already; the sweep is only for earlier ones."""
        self.change_price(99)
        self.quoted_call('A cleaning is $89.', when_hours=0)   # after the change, quoting the old price
        out = sweep.sweep(self.db, self.cid)
        self.assertEqual(out['findings'], [])                  # that is a wrong_information finding, not a sweep hit

    def test_dry_run_writes_nothing(self):
        self.quoted_call('A cleaning is $89.')
        self.change_price(99)
        out = sweep.sweep(self.db, self.cid, dry_run=True)
        self.assertEqual(len(out['findings']), 1)
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM findings WHERE type='fact_superseded'"), 0)


if __name__ == '__main__':
    unittest.main()
