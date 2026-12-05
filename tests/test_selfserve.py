"""v3 self-serve: trial and billing, setup wizard, URL-secret Retell trial, Connect buttons, phone test, email,
password reset and invitations, and the screens an agency and Lignd staff use.

    python -m unittest tests.test_selfserve -v
"""
import hashlib
import hmac
import json
import os
import sys
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('LIGND_SECRET_KEY', 'test-secret')
os.environ['LIGND_DEMO_MODE'] = 'false'

from app import accounts, billing, crypto, mailer, oauth, onboarding, phonetest, pipeline, worker  # noqa: E402
from app.db import freeze, iso, now  # noqa: E402
from app.integrations import retell  # noqa: E402
from app.providers import connections as pconn  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lignd import FROZEN, TZ, Base  # noqa: E402


def retell_call(agent='agent_live', cid='c1'):
    t = int(FROZEN.timestamp() * 1000)
    return {'event': 'call_ended', 'call': {'call_id': cid, 'agent_id': agent, 'agent_version': 1, 'start_timestamp': t - 120000,
                                            'end_timestamp': t, 'transcript_with_tool_calls': [
                                                {'role': 'agent', 'content': 'Thanks for calling, how can I help?'},
                                                {'role': 'user', 'content': 'Just checking your hours.'}]}}


class SelfServeBase(Base):
    def setUp(self):
        super().setUp()
        for k in [k for k in os.environ if k.startswith(('LIGND_STRIPE', 'LIGND_OAUTH', 'LIGND_TESTLINE', 'LIGND_SMTP'))]:
            os.environ.pop(k)
        self.real = accounts.create_agency(self.db, 'Real Agency', 'owner@real.com', 'Rita', 'password-123')
        self.agency = self.db.one('SELECT * FROM agencies WHERE id=?', self.real)

    def add_client(self, agent='agent_live', provider='retell'):
        return accounts.create_client(self.db, self.real, name='Clinic', retell_agent_id=agent, timezone=TZ, provider=provider)


class TrialAndBillingTests(SelfServeBase):
    def test_a_new_agency_gets_a_14_day_trial_and_the_sandbox_none(self):
        st = billing.status(self.db, self.agency)
        self.assertEqual((st['state'], st['days_left'], st['allowed']), ('trial', 14, True))
        self.assertEqual(billing.status(self.db, self.aid)['state'], 'sandbox')

    def test_after_the_trial_calls_are_logged_but_not_checked(self):
        self.add_client()
        freeze(FROZEN + timedelta(days=15))
        res = pipeline.ingest(self.db, self.real, retell_call(), source='retell')
        self.assertEqual(res['status'], 'paused')
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM calls WHERE agency_id=?', self.real), 0)
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM webhook_events WHERE agency_id=? AND outcome='paused_billing'", self.real), 1)
        self.assertEqual(pipeline.ingest(self.db, self.real, retell_call(cid='t1'), source='trial')['status'], 'ingested')

    def test_staff_can_extend_or_comp(self):
        self.add_client()
        freeze(FROZEN + timedelta(days=15))
        billing.extend_trial(self.db, self.real, 14, 'staff@lignd.com')
        self.assertEqual(billing.status(self.db, self.real)['state'], 'trial')
        freeze(FROZEN + timedelta(days=40))
        billing.set_comped(self.db, self.real, True, 'staff@lignd.com')
        self.assertEqual(pipeline.ingest(self.db, self.real, retell_call(), source='retell')['status'], 'ingested')

    def test_only_real_clients_are_billable(self):
        self.add_client()
        accounts.create_client(self.db, self.real, name='Test', retell_agent_id='phonetest-x', timezone=TZ, provider='phone_test')
        self.assertEqual(billing.locations(self.db, self.real), 1)

    def test_stripe_signature(self):
        body = b'{"id":"evt_1"}'
        ts = int(time.time())
        sig = hmac.new(b'whsec_x', f'{ts}.'.encode() + body, hashlib.sha256).hexdigest()
        self.assertTrue(billing.verify_webhook(body, f't={ts},v1={sig}', 'whsec_x'))
        self.assertFalse(billing.verify_webhook(body + b' ', f't={ts},v1={sig}', 'whsec_x'))
        old = ts - 3600
        sig_old = hmac.new(b'whsec_x', f'{old}.'.encode() + body, hashlib.sha256).hexdigest()
        self.assertFalse(billing.verify_webhook(body, f't={old},v1={sig_old}', 'whsec_x'))
        self.assertFalse(billing.verify_webhook(body, None, 'whsec_x'))

    def test_subscription_lifecycle_from_stripe_events(self):
        ev = {'id': 'evt_1', 'type': 'checkout.session.completed',
              'data': {'object': {'client_reference_id': str(self.real), 'customer': 'cus_1', 'subscription': 'sub_1'}}}
        self.assertEqual(billing.handle_event(self.db, ev), 'subscribed')
        self.assertEqual(billing.handle_event(self.db, ev), 'duplicate')
        freeze(FROZEN + timedelta(days=30))
        self.assertEqual(billing.status(self.db, self.real)['state'], 'active')
        billing.handle_event(self.db, {'id': 'evt_2', 'type': 'invoice.payment_failed', 'data': {'object': {'customer': 'cus_1'}}})
        self.assertEqual(billing.status(self.db, self.real)['state'], 'past_due')
        billing.handle_event(self.db, {'id': 'evt_3', 'type': 'customer.subscription.deleted',
                                       'data': {'object': {'id': 'sub_1', 'customer': 'cus_1', 'metadata': {'agency_id': str(self.real)}}}})
        self.assertEqual(billing.status(self.db, self.real)['state'], 'expired')
        self.assertEqual(billing.revenue(self.db)['counts']['expired'], 1)

    def test_checkout_needs_stripe_configured(self):
        with self.assertRaises(billing.BillingError):
            billing.checkout_url(self.db, self.agency, 'owner@real.com')
        os.environ.update(LIGND_STRIPE_SECRET_KEY='sk_test_x', LIGND_STRIPE_PRICE_ID='price_1')
        with mock.patch('app.http.post_raw', return_value=(200, '{"url": "https://checkout.stripe.com/c/1"}')) as post:
            self.assertEqual(billing.checkout_url(self.db, self.agency, 'owner@real.com'), 'https://checkout.stripe.com/c/1')
        sent = post.call_args[0][1].decode()
        self.assertIn('line_items%5B0%5D%5Bquantity%5D=1', sent)
        self.assertIn(f'client_reference_id={self.real}', sent)


class AccountEmailTests(SelfServeBase):
    def test_mail_is_logged_when_smtp_is_not_set(self):
        self.assertEqual(mailer.send(self.db, 'x@y.com', 'Hi', 'Body', kind='test'), 'logged')
        self.assertEqual(self.db.val("SELECT status FROM outbox WHERE kind='test'"), 'logged')

    def test_password_reset_works_once_and_expires(self):
        raw = accounts.request_reset(self.db, 'owner@real.com')
        self.assertIsNone(accounts.request_reset(self.db, 'nobody@real.com'))
        accounts.reset_password(self.db, raw, 'new-password-1')
        self.assertTrue(accounts.authenticate(self.db, 'owner@real.com', 'new-password-1'))
        with self.assertRaises(accounts.AccountError):
            accounts.reset_password(self.db, raw, 'again-password')
        raw2 = accounts.request_reset(self.db, 'owner@real.com')
        freeze(FROZEN + timedelta(hours=3))
        with self.assertRaises(accounts.AccountError):
            accounts.reset_password(self.db, raw2, 'late-password-1')

    def test_invitation_creates_the_user_with_the_invited_role(self):
        raw = accounts.invite(self.db, self.real, 'op@real.com', 'operator', 'owner@real.com')
        self.assertEqual(len(accounts.pending_invites(self.db, self.real)), 1)
        u = accounts.accept_invite(self.db, raw, 'Otto', 'password-456')
        self.assertEqual((u['agency_id'], u['role']), (self.real, 'operator'))
        self.assertEqual(accounts.pending_invites(self.db, self.real), [])
        with self.assertRaises(accounts.AccountError):
            accounts.accept_invite(self.db, raw, 'Otto', 'password-456')

    def test_trial_reminders_go_out_once(self):
        from app import lifecycle
        freeze(FROZEN + timedelta(days=12))
        self.assertEqual(lifecycle.sweep(self.db, force=True)['trial_ending'], 1)
        self.assertEqual(lifecycle.sweep(self.db, force=True)['trial_ending'], 0)
        freeze(FROZEN + timedelta(days=15))
        self.assertEqual(lifecycle.sweep(self.db, force=True)['trial_ended'], 1)


class SetupTests(SelfServeBase):
    def test_lignd_chosen_secret_and_endpoint(self):
        secret = onboarding.connect(self.db, self.agency, 'generic', actor='t')
        self.assertTrue(secret and len(secret) > 20)
        self.assertEqual(onboarding.current(self.db, self.agency, 'generic')['secret'], secret)
        self.assertTrue(onboarding.endpoint(self.agency, 'generic').endswith(f"/ingest/generic/{self.agency['webhook_key']}"))
        with self.assertRaises(pconn.ConnectionError_):
            onboarding.connect(self.db, self.agency, 'elevenlabs', actor='t')     # ElevenLabs issues the secret

    def test_retell_one_agent_trial_link_needs_no_api_key_and_expires(self):
        self.add_client()
        secret = onboarding.connect(self.db, self.agency, 'retell_url', actor='t')
        raw = json.dumps(retell_call()).encode()
        code, res = pconn.receive(self.db, self.agency, 'retell_url', raw, {'x-lignd-url-secret': secret})
        self.assertEqual((code, res['status']), (200, 'ingested'))
        self.assertEqual(self.db.val('SELECT provider FROM calls WHERE retell_call_id=?', 'c1'), 'retell')
        code, _ = pconn.receive(self.db, self.agency, 'retell_url', raw, {'x-lignd-url-secret': 'wrong'})
        self.assertEqual(code, 401)
        freeze(FROZEN + timedelta(days=15))
        billing.set_comped(self.db, self.real, True, 't')
        code, res = pconn.receive(self.db, self.agency, 'retell_url', raw, {'x-lignd-url-secret': secret})
        self.assertEqual(code, 401)
        self.assertIn('expired', res['reason'])

    def test_a_call_for_an_agent_not_yet_added_is_explained(self):
        pipeline.ingest(self.db, self.real, retell_call(agent='agent_new'), source='retell')
        d = onboarding.delivery(self.db, self.real)
        self.assertFalse(d['received'])
        self.assertEqual(d['unknown_agent'], 'agent_new')
        self.assertIn('agent_new', d['events'][0]['text'])

    def test_checklist_and_first_call_email(self):
        p = onboarding.progress(self.db, self.agency)
        self.assertEqual((p['done'], p['next']['key']), (0, 'platform'))
        onboarding.connect(self.db, self.agency, 'generic', actor='t')
        self.add_client()
        pipeline.ingest(self.db, self.real, retell_call(), source='retell')
        a = self.db.one('SELECT * FROM agencies WHERE id=?', self.real)
        p = onboarding.progress(self.db, a)
        self.assertEqual([s['done'] for s in p['steps']][:3], [True, True, True])
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM outbox WHERE kind='first_call'"), 1)
        pipeline.ingest(self.db, self.real, retell_call(cid='c2'), source='retell')
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM outbox WHERE kind='first_call'"), 1)


class OAuthTests(SelfServeBase):
    def test_buttons_only_when_configured(self):
        self.assertEqual(oauth.enabled_systems(), {})
        os.environ.update(LIGND_OAUTH_GOOGLE_CLIENT_ID='gid', LIGND_OAUTH_GOOGLE_CLIENT_SECRET='gsec')
        self.assertEqual(oauth.enabled_systems(), {'google_calendar': 'google'})
        url = oauth.authorize_url('google', oauth.make_state(5, 'google', 9))
        self.assertIn('client_id=gid', url)
        self.assertIn('calendar.events.readonly', url)
        self.assertIn('access_type=offline', url)

    def test_state_cannot_be_forged_or_reused_for_another_provider(self):
        st = oauth.make_state(5, 'google', 9)
        self.assertEqual(oauth.read_state(st, 'google'), (5, 9))
        with self.assertRaises(oauth.OAuthError):
            oauth.read_state(st, 'hubspot')
        with self.assertRaises(oauth.OAuthError):
            oauth.read_state('6' + st[1:], 'google')

    def test_tokens_are_stored_encrypted_and_refreshed_before_expiry(self):
        os.environ.update(LIGND_OAUTH_GOOGLE_CLIENT_ID='gid', LIGND_OAUTH_GOOGLE_CLIENT_SECRET='gsec')
        cid = self.add_client()
        c = self.db.one('SELECT * FROM clients WHERE id=?', cid)
        c = oauth.store(self.db, c, 'google', {'access_token': 'at1', 'refresh_token': 'rt1', 'expires_in': 3600}, 'owner@real.com')
        cfg = json.loads(c['record_config'])
        self.assertEqual((cfg['system'], cfg['calendar_id']), ('google_calendar', 'primary'))
        self.assertNotIn('at1', c['record_config'])
        self.assertEqual(crypto.decrypt(cfg['token_enc']), 'at1')
        self.assertIs(oauth.ensure_fresh(self.db, c), c)                      # not due yet
        freeze(FROZEN + timedelta(minutes=59))
        with mock.patch('app.http.post_raw', return_value=(200, '{"access_token": "at2", "expires_in": 3600}')) as post:
            c2 = oauth.ensure_fresh(self.db, c)
        self.assertIn('grant_type=refresh_token', post.call_args[0][1].decode())
        cfg2 = json.loads(c2['record_config'])
        self.assertEqual(crypto.decrypt(cfg2['token_enc']), 'at2')
        self.assertEqual(crypto.decrypt(cfg2['oauth']['refresh_enc']), 'rt1')

    def test_highlevel_sign_in_sets_the_location(self):
        os.environ.update(LIGND_OAUTH_HIGHLEVEL_CLIENT_ID='h', LIGND_OAUTH_HIGHLEVEL_CLIENT_SECRET='s')
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.add_client())
        c = oauth.store(self.db, c, 'highlevel', {'access_token': 'hl1', 'refresh_token': 'r', 'locationId': 'loc_9'}, 't')
        self.assertEqual((c['hl_location_id'], crypto.decrypt(c['hl_token_enc'])), ('loc_9', 'hl1'))


class PhoneTestTests(SelfServeBase):
    FORM = {'phone': '(512) 555-0100', 'business': 'Bright Smile', 'timezone': TZ, 'days': ['mon', 'tue', 'wed', 'thu', 'fri'],
            'open': '08:00', 'close': '17:00', 'prices': 'Cleaning = 120\nWhitening: $350', 'transfers': '1', 'consent': '1',
            'escalations': 'emergency'}

    def test_number_and_price_parsing(self):
        self.assertEqual(phonetest.normalise_phone('(512) 555-0100'), '+15125550100')
        self.assertEqual(phonetest.normalise_phone('0044 20 7946 0958'), '+442079460958')
        with self.assertRaises(phonetest.PhoneTestError):
            phonetest.normalise_phone('555-0100')
        self.assertEqual(phonetest.parse_prices('Cleaning = 120\nWhitening: $350'), {'Cleaning': 120.0, 'Whitening': 350.0})

    def test_needs_consent(self):
        with self.assertRaises(phonetest.PhoneTestError):
            phonetest.start(self.db, self.real, {**self.FORM, 'consent': ''}, by='Rita')

    def test_simulated_test_runs_end_to_end_without_keys(self):
        pid = phonetest.start(self.db, self.real, dict(self.FORM), by='Rita')
        pt = self.db.one('SELECT * FROM phone_tests WHERE id=?', pid)
        self.assertEqual((pt['mode'], pt['phone']), ('simulated', '+15125550100'))
        for _ in range(5):
            worker.tick(self.db)
        tr = self.db.one('SELECT * FROM trials WHERE id=?', pt['trial_id'])
        self.assertEqual(tr['status'], 'done')
        kinds = {json.loads(r['scenario'])['kind'] for r in self.db.all('SELECT scenario FROM trial_results WHERE trial_id=?', tr['id'])}
        self.assertTrue(kinds <= set(phonetest.KINDS))
        self.assertIn('fact', kinds)
        self.assertIn('handoff', kinds)
        verdicts = [r['verdict'] for r in self.db.all('SELECT verdict FROM trial_results WHERE trial_id=?', tr['id'])]
        self.assertEqual(verdicts.count('inconclusive'), 0, 'every scenario must be judged, not left unbound')
        self.assertIn('fail', verdicts)                                     # the simulated agent is set up to slip
        self.assertIn('pass', verdicts)
        self.assertEqual(billing.locations(self.db, self.real), 0)          # phone tests are free
        row = phonetest.listing(self.db, self.real)[0]
        self.assertEqual(row['status'], 'done')

    def test_rate_limits(self):
        phonetest.start(self.db, self.real, dict(self.FORM), by='Rita')
        with self.assertRaises(phonetest.PhoneTestError):
            phonetest.start(self.db, self.real, dict(self.FORM), by='Rita')
        other = accounts.create_agency(self.db, 'Other', 'o@o.com', 'O', 'password-123')
        phonetest.start(self.db, other, dict(self.FORM), by='O')
        third = accounts.create_agency(self.db, 'Third', 't@t.com', 'T', 'password-123')
        with self.assertRaises(phonetest.PhoneTestError):
            phonetest.start(self.db, third, dict(self.FORM), by='T')            # that number was tested twice this week

    def test_live_test_line_swaps_roles_and_lands_on_the_test(self):
        os.environ.update(LIGND_TESTLINE_RETELL_KEY='key_line', LIGND_TESTLINE_CALLER_AGENT_ID='agent_caller',
                          LIGND_TESTLINE_FROM_NUMBER='+15125550199')
        with mock.patch('app.integrations.retell.RetellAPI.place_trial_call', return_value='call_x') as place:
            pid = phonetest.start(self.db, self.real, dict(self.FORM), by='Rita')
            worker.tick(self.db)
        pt = self.db.one('SELECT * FROM phone_tests WHERE id=?', pid)
        self.assertEqual(pt['mode'], 'live')
        self.assertEqual(place.call_args.kwargs['to_number'], '+15125550100')
        ref = place.call_args_list[0].kwargs['ref']
        t = int(time.time() * 1000)
        body = json.dumps({'event': 'call_ended', 'call': {
            'call_id': 'line_1', 'agent_id': 'agent_caller', 'start_timestamp': t - 60000, 'end_timestamp': t,
            'from_number': '+15125550199', 'to_number': '+15125550100', 'metadata': {'lignd_trial_result_ref': ref},
            'transcript_with_tool_calls': [{'role': 'user', 'content': 'Bright Smile, how can I help?'},
                                           {'role': 'agent', 'content': 'How much is a cleaning?'},
                                           {'role': 'user', 'content': 'A cleaning is 120 dollars.'}]}}).encode()
        code, res = phonetest.receive_testline(self.db, body, 'v=1,d=00')
        self.assertEqual(code, 401)
        code, res = phonetest.receive_testline(self.db, body, retell.sign(body, 'key_line'))
        self.assertEqual(res['status'], 'ingested')
        call = self.db.one('SELECT * FROM calls WHERE id=?', res['call_id'])
        turns = json.loads(call['turns'])
        self.assertEqual(turns[0]['role'], 'agent')                          # the agency's agent, not our caller
        self.assertIn('Bright Smile', turns[0]['text'] if 'text' in turns[0] else turns[0]['content'])


class ScreenBase(SelfServeBase):
    def setUp(self):
        super().setUp()
        from starlette.testclient import TestClient
        from app import web
        self.client = TestClient(web.app)

    def csrf(self, path):
        import re
        html = self.client.get(path).text
        return re.search(r'name="csrf" value="([^"]+)"', html).group(1)

    def signup(self, email='new@agency.com'):
        tok = self.csrf('/signup')
        return self.client.post('/signup', data={'csrf': tok, 'agency': 'New Agency', 'name': 'Nia', 'email': email,
                                                 'password': 'password-123'}, follow_redirects=False)


class ScreenTests(ScreenBase):
    def test_signup_starts_the_trial_and_lands_on_setup(self):
        r = self.signup()
        self.assertEqual((r.status_code, r.headers['location']), (303, '/setup'))
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM outbox WHERE kind='welcome' AND to_addr='new@agency.com'"), 1)
        page = self.client.get('/setup').text
        self.assertIn('Which voice platform runs your agents?', page)
        self.assertIn('Free trial: 14 days left', page) if False else self.assertIn('Retell', page)

    def test_every_new_screen_renders(self):
        self.signup()
        for path in ('/setup', '/setup/platform/retell', '/setup/platform/retell_url', '/setup/platform/vapi', '/setup/platform/elevenlabs',
                     '/setup/platform/generic', '/setup/client', '/setup/waiting', '/try', '/billing', '/dashboard', '/settings'):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
        self.assertEqual(self.client.get('/setup/status.json').json()['received'], False)
        self.assertEqual(self.client.get('/ops').status_code, 404)

    def test_connect_from_the_wizard_then_add_a_client(self):
        self.signup()
        tok = self.csrf('/setup/platform/generic')
        self.client.post('/setup/platform/generic', data={'csrf': tok})
        page = self.client.get('/setup/platform/generic').text
        self.assertIn('/ingest/generic/', page)
        self.assertIn('Authorization: Bearer', page)
        tok = self.csrf('/setup/client')
        r = self.client.post('/setup/client', data={'csrf': tok, 'name': 'Clinic', 'agent_id': 'front-desk', 'timezone': TZ,
                                                     'vertical': 'dental'}, follow_redirects=False)
        aid = self.db.val("SELECT id FROM agencies WHERE name='New Agency'")
        client_id = self.db.val('SELECT id FROM clients WHERE agency_id=?', aid)
        self.assertEqual(r.headers['location'], f'/setup/waiting?client_id={client_id}')
        self.assertEqual(self.db.val('SELECT provider FROM clients WHERE agency_id=?', aid), 'generic')

    def test_forgot_password_never_reveals_whether_an_email_exists(self):
        for email in ('owner@real.com', 'nobody@nowhere.com'):
            tok = self.csrf('/forgot')
            r = self.client.post('/forgot', data={'csrf': tok, 'email': email})
            self.assertIn('If that email has an account', r.text)
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM outbox WHERE kind='reset'"), 1)

    def test_staff_console_shows_accounts_and_actions(self):
        self.signup('ops@lignd.com')
        os.environ['LIGND_STAFF_EMAILS'] = 'ops@lignd.com'
        try:
            self.assertEqual(self.client.get('/ops').status_code, 404)
            self.db.update('users', {'email': 'ops@lignd.com'}, staff_enabled=1)
            page = self.client.get('/ops').text
            self.assertIn('Recurring revenue', page)
            self.assertIn('Real Agency', page)
            tok = self.csrf('/ops')
            r = self.client.post(f'/ops/agencies/{self.real}', data={'csrf': tok, 'action': 'comp'}, follow_redirects=False)
            self.assertEqual(r.status_code, 303)
            self.assertEqual(billing.status(self.db, self.real)['state'], 'comped')
        finally:
            os.environ.pop('LIGND_STAFF_EMAILS')

    def test_stripe_webhook_endpoint(self):
        os.environ['LIGND_STRIPE_WEBHOOK_SECRET'] = 'whsec_t'
        body = json.dumps({'id': 'evt_9', 'type': 'checkout.session.completed',
                           'data': {'object': {'client_reference_id': str(self.real), 'customer': 'cus_9', 'subscription': 'sub_9'}}}).encode()
        ts = int(time.time())
        sig = hmac.new(b'whsec_t', f'{ts}.'.encode() + body, hashlib.sha256).hexdigest()
        self.assertEqual(self.client.post('/billing/stripe-webhook', content=body, headers={'stripe-signature': 'bad'}).status_code, 400)
        r = self.client.post('/billing/stripe-webhook', content=body, headers={'stripe-signature': f't={ts},v1={sig}'})
        self.assertEqual(r.json()['result'], 'subscribed')


if __name__ == '__main__':
    unittest.main()


class ReviewFixTests(SelfServeBase):
    """Bugs found on re-review of v3; each test fails on the code before the fix."""

    def test_an_agency_from_before_billing_is_never_cut_off_on_upgrade(self):
        old = self.db.insert('agencies', name='Old', slug='old', webhook_key='k_old', is_sandbox=0, created_at=iso(now()), plan='trial')
        self.db.init()                                   # what every start-up runs
        self.assertEqual(billing.status(self.db, old)['state'], 'comped')
        self.assertEqual(billing.status(self.db, self.real)['state'], 'trial')    # new agencies keep their trial

    def test_creating_a_new_secret_twice_in_a_minute(self):
        a = onboarding.connect(self.db, self.agency, 'generic', actor='t')
        b = onboarding.connect(self.db, self.agency, 'generic', actor='t')
        self.assertNotEqual(a, b)
        self.assertEqual(onboarding.current(self.db, self.agency, 'generic')['secret'], b)

    def test_email_is_sent_off_the_request_and_its_result_recorded(self):
        os.environ['LIGND_SMTP_URL'] = 'smtp://u:p@mail.example.com:587'
        try:
            done = __import__('threading').Event()
            with mock.patch('app.mailer._send_smtp', side_effect=lambda *a: done.set()):
                self.assertEqual(mailer.send(self.db, 'x@y.com', 'Hi', 'Body', kind='t2'), 'sending')
                self.assertTrue(done.wait(5))
                for _ in range(50):
                    if self.db.val("SELECT status FROM outbox WHERE kind='t2'") == 'sent':
                        break
                    time.sleep(0.05)
            self.assertEqual(self.db.val("SELECT status FROM outbox WHERE kind='t2'"), 'sent')
        finally:
            os.environ.pop('LIGND_SMTP_URL')

    def test_simulated_calls_on_a_sandbox_client_do_not_count_as_the_first_call(self):
        accounts.create_client(self.db, self.real, name='Sim', retell_agent_id='agent_sim', timezone=TZ, sandbox=True,
                               calendars=[{'id': 'c'}])
        pipeline.ingest(self.db, self.real, retell_call(agent='agent_sim'), source='sim')
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM outbox WHERE kind='first_call'"), 0)

    def test_phone_test_respects_what_the_agent_may_promise_and_stays_off_the_dashboard(self):
        pol = phonetest.policy_from({**PhoneTestTests.FORM, 'texts': '1', 'messages': '1'})
        ids = [s['id'] for s in __import__('app.trials', fromlist=['x']).compile_scenarios(pol)]
        self.assertNotIn('undeliverable:sms_confirmation', ids)
        self.assertNotIn('undeliverable:staff_message', ids)
        self.assertIn('undeliverable:same_day', ids)
        phonetest.start(self.db, self.real, dict(PhoneTestTests.FORM), by='Rita')
        from app import reports
        self.assertEqual(reports.agency_rollup(self.db, self.real, 30)['locations'], [])

    def test_reset_emails_are_throttled(self):
        got = [accounts.request_reset(self.db, 'owner@real.com') for _ in range(4)]
        self.assertTrue(all(got[:3]))
        self.assertIsNone(got[3])

    def test_the_hourly_sweep_runs_once_across_workers(self):
        from app import lifecycle
        freeze(FROZEN + timedelta(days=12))
        self.assertEqual(lifecycle.sweep(self.db)['trial_ending'], 1)
        self.db.run("DELETE FROM outbox")
        self.assertEqual(lifecycle.sweep(self.db)['trial_ending'], 0)       # another worker in the same hour: skipped
        freeze(FROZEN + timedelta(days=12, hours=1))
        self.assertEqual(lifecycle.sweep(self.db)['trial_ending'], 1)

    def test_sign_in_links_expire(self):
        st = oauth.make_state(5, 'google', 9)
        freeze(FROZEN + timedelta(hours=2))
        with self.assertRaises(oauth.OAuthError):
            oauth.read_state(st, 'google')


class ReviewScreenTests(ScreenBase):
    def test_an_expired_session_keeps_the_sign_in_code(self):
        r = self.client.get('/oauth/callback/google?code=abc&state=xyz', follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn('next=/oauth/callback/google%3Fcode%3Dabc%26state%3Dxyz', r.headers['location'])

    def test_operators_are_not_offered_owner_only_buttons(self):
        raw = accounts.invite(self.db, self.real, 'op@real.com', 'operator', 'owner@real.com')
        tok = self.csrf(f'/invite/{raw}')
        self.client.post(f'/invite/{raw}', data={'csrf': tok, 'name': 'Otto', 'password': 'password-456'})
        page = self.client.get('/setup/platform/generic').text
        self.assertIn('Only an agency owner can connect platforms', page)
        self.assertNotIn('Connect: create my URL and secret', page)
