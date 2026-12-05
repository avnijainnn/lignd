"""The launch certificate: per-rule pass fractions, signed, and checkable by whoever holds the file."""
import copy
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_lignd import Base  # noqa: E402
from app import crypto, manifest, trials  # noqa: E402
from app.db import now  # noqa: E402


class CertificateTests(Base):
    def setUp(self):
        super().setUp()
        self.approve(at=now() - timedelta(days=1))
        self.tid = trials.create_trial(self.db, self.cid, runs=3, by='t')
        trials.run_sandbox_trial(self.db, self.tid)

    def test_every_rule_carries_its_own_pass_fraction(self):
        fr = trials.pass_fractions(self.db, self.tid)
        self.assertTrue(fr)
        for r in fr:
            self.assertEqual(r['runs'], 3)
            self.assertLessEqual(r['passed'], r['runs'])
            self.assertIn(r['status'], ('pass', 'fail', 'flaky', 'inconclusive'))
            self.assertTrue(r['title'])
        # the stored summary carries them too, so the UI needs no recount
        s = trials.summarize(self.db, self.tid)
        self.assertEqual(s['fractions'][fr[0]['id']], {'num': fr[0]['passed'], 'den': 3})

    def test_a_flaky_rule_is_never_reported_as_a_pass(self):
        """"Passed 2 of 3" is the whole point: rounding it up would be the one thing that makes
        the certificate worthless."""
        self.set_sim(leaks_discount=0.5)
        tid = trials.create_trial(self.db, self.cid, runs=3, by='t')
        trials.run_sandbox_trial(self.db, tid)
        cert = trials.certificate(self.db, tid)
        flaky = [r for r in cert['rules'] if 0 < r['passed'] < r['runs']]
        for r in flaky:
            self.assertNotEqual(r['status'], 'pass')
        if flaky:
            self.assertFalse(cert['all_passed'])

    def test_the_certificate_is_signed_and_verifies(self):
        cert = trials.certificate(self.db, self.tid)
        self.assertEqual(cert['alg'], 'ed25519')
        self.assertTrue(trials.verify_certificate(cert))
        self.assertEqual(cert['rules_total'], len(cert['rules']))
        p = cert['payload']
        self.assertEqual(p['manifest_sha256'], manifest.latest(self.db, self.cid)['sha256'])
        self.assertEqual(p['runs_per_rule'], 3)
        self.assertEqual(p['client'], 'Bright Smile')

    def test_editing_any_figure_breaks_the_signature(self):
        cert = trials.certificate(self.db, self.tid)
        for edit in ({'rules': []}, {'client': 'Someone Else'}, {'manifest_sha256': 'deadbeef'},
                     {'runs_per_rule': 99}):
            bad = copy.deepcopy(cert)
            bad['payload'].update(edit)
            self.assertFalse(trials.verify_certificate(bad), edit)
        # dressing up a rule's own result is the edit that matters most
        bad = copy.deepcopy(cert)
        self.assertTrue(bad['payload']['rules'])
        bad['payload']['rules'][0]['passed'] = bad['payload']['rules'][0]['runs'] + 1
        bad['payload']['rules'][0]['status'] = 'pass'
        self.assertFalse(trials.verify_certificate(bad))
        bad = copy.deepcopy(cert)
        bad['payload']['rules'][0]['title'] = 'Something the trial never checked'
        self.assertFalse(trials.verify_certificate(bad))
        # a re-signed payload under another key does not verify against this one
        pub, priv = crypto.new_keypair()
        bad = copy.deepcopy(cert)
        bad['payload']['client'] = 'Someone Else'
        bad['sha256'] = crypto.sha256_hex(crypto.canonical(bad['payload']))
        bad['signature'] = crypto.sign_hash(priv, bad['sha256'])
        self.assertFalse(trials.verify_certificate(bad))

    def test_a_forged_certificate_fails_against_the_agencys_real_key(self):
        """A signature on its own only proves the maker held some key, so the agency's key is the test."""
        cert = trials.certificate(self.db, self.tid)
        real = self.db.val('SELECT public_key FROM signing_keys WHERE key_id=?', cert['key_id'])
        self.assertTrue(trials.verify_certificate(cert, real))
        pub, priv = crypto.new_keypair()
        forged = copy.deepcopy(cert)
        forged['payload']['client'] = 'A business that never ran a trial'
        forged['payload']['rules'] = [{'id': 'x', 'title': 'Everything', 'passed': 3, 'runs': 3, 'status': 'pass'}]
        forged['sha256'] = crypto.sha256_hex(crypto.canonical(forged['payload']))
        forged['signature'] = crypto.sign_hash(priv, forged['sha256'])
        forged['public_key'] = pub
        # self-consistent, so it passes the weak check...
        self.assertTrue(trials.verify_certificate(forged))
        # ...and fails the one that matters
        self.assertFalse(trials.verify_certificate(forged, real))

    def test_an_unfinished_trial_has_no_certificate(self):
        tid = trials.create_trial(self.db, self.cid, runs=1, by='t')
        with self.assertRaises(trials.TrialError):
            trials.certificate(self.db, tid)
        with self.assertRaises(trials.TrialError):
            trials.certificate(self.db, 999999)

    def test_a_failing_trial_still_gets_a_certificate_saying_so(self):
        """An agency that wants a clean certificate has to fix the agent, not the paperwork."""
        self.set_sim(ignores_correction=1.0)
        tid = trials.create_trial(self.db, self.cid, runs=2, by='t')
        trials.run_sandbox_trial(self.db, tid)
        cert = trials.certificate(self.db, tid)
        self.assertTrue(trials.verify_certificate(cert))
        self.assertFalse(cert['all_passed'])
        self.assertLess(cert['rules_passed'], cert['rules_total'])


if __name__ == '__main__':
    unittest.main()
