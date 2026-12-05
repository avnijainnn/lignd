"""Provider adapter layer (v2.2): every platform's webhook -> one canonical call -> the same pipeline.

Payloads follow each platform's public webhook documentation (see the docstring of each adapter).

    python -m unittest tests.test_providers -v
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('LIGND_SECRET_KEY', 'test-secret')
os.environ['LIGND_DEMO_MODE'] = 'false'

from app import accounts, pipeline, providers  # noqa: E402
from app.db import iso, loads, now  # noqa: E402
from app.providers import base, connections  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lignd import TZ, Base  # noqa: E402

THU_10 = '2026-10-29T10:00:00-05:00'
THU_10_UTC = '2026-10-29T15:00:00.000000Z'
SECRET = 'whsec_test_123'


def started():
    return now() - timedelta(minutes=10)


class AdapterBase(Base):
    provider = ''
    agent = ''

    def setUp(self):
        if not self.provider:
            self.skipTest('shared base for the per-platform classes')
        super().setUp()
        self.db.update('clients', {'id': self.cid}, retell_agent_id=self.agent, provider=self.provider)
        self.approve(at=now() - timedelta(days=1))
        self.agency = self.db.one('SELECT * FROM agencies WHERE id=?', self.aid)
        self.db.insert('sandbox_contacts', agency_id=self.aid, client_id=self.cid, contact_id='c1', name='A',
                       phone='+15550001111', location_id='loc1')
        connections.create(self.db, self.aid, self.provider, secret=SECRET, config=self.config())

    def config(self):
        return {}

    def send(self, payload, headers=None, raw=None):
        raw = raw if raw is not None else json.dumps(payload).encode()
        return connections.receive(self.db, self.agency, self.provider, raw, headers if headers is not None else self.sign(raw, payload))

    def booked(self, start=THU_10_UTC, contact='c1', appt='apt_a'):
        self.db.insert('sandbox_appointments', agency_id=self.aid, client_id=self.cid, appointment_id=appt, contact_id=contact,
                       calendar_id='cal', start_at=start, status='booked', title='Cleaning', updated_at=iso(started()))

    def run_through(self, payload):
        code, res = self.send(payload)
        self.assertEqual(code, 200, res)
        self.assertEqual(res['status'], 'ingested', res)
        pipeline.process_call(self.db, res['call_id'])
        return res['call_id']

    def booking(self, call_id):
        from app import verify
        f = self.db.one("SELECT * FROM findings WHERE call_id=? AND type='booking'", call_id)
        self.assertIsNotNone(f, 'no booking finding was created')
        return verify.check(self.db, f['id'], 'final')

    def test_an_unsigned_delivery_is_rejected(self):
        code, res = connections.receive(self.db, self.agency, self.provider, json.dumps(self.payload()).encode(), {})
        self.assertEqual(code, 401)

    def test_a_retry_is_a_no_op(self):
        p = self.payload()
        self.assertEqual(self.send(p)[1]['status'], 'ingested')
        self.assertEqual(self.send(p)[1]['status'], 'duplicate')

    def test_a_kept_booking_is_verified_and_a_wrong_one_is_contradicted(self):
        self.booked()
        self.assertEqual(self.booking(self.run_through(self.payload()))['state'], 'verified')
        self.db.run('DELETE FROM sandbox_appointments')
        self.booked(start='2026-10-29T16:00:00.000000Z')          # 11am in the calendar, 10am promised
        f = self.booking(self.run_through(self.payload(call_id='second')))
        self.assertEqual(f['state'], 'contradicted')


def convo(agent_label='Agent', caller_label='User'):
    return (f"{caller_label}: Hi, can I book a cleaning on Thursday at 10am?\n"
            f"{agent_label}: Sure, let me book that.\n"
            f"{agent_label}: You're booked for Thursday at 10am.")


class HighLevelTests(AdapterBase):
    provider, agent = 'highlevel', 'hl_agent_1'

    def sign(self, raw, payload):
        return {'X-Lignd-Secret': SECRET}

    def payload(self, call_id='hl_call_1'):
        return {'type': 'VoiceAiCallEnd', 'id': call_id, 'locationId': 'loc1', 'agentId': 'hl_agent_1', 'contactId': 'c1',
                'fromNumber': '+15550001111', 'createdAt': iso(started()), 'duration': 187,
                'summary': 'Booked a cleaning', 'transcript': convo('bot', 'human'), 'trialCall': False,
                'executedCallActions': [{'_id': 'a1', 'actionType': 'APPOINTMENT_BOOKING', 'actionName': 'Book cleaning',
                                         'actionParameters': {'calendarId': 'cal', 'daysOfOfferingDates': 7, 'slotsPerDay': 4,
                                                              'hoursBetweenSlots': 1},
                                         'executedAt': iso(started() + timedelta(minutes=2))}]}

    def test_marketplace_rsa_signature(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        connections.create(self.db, self.aid, 'highlevel', name='Marketplace app', config={'public_key': pem})
        raw = json.dumps(self.payload('hl_rsa')).encode()
        sig = base64.b64encode(key.sign(raw, padding.PKCS1v15(), hashes.SHA256())).decode()
        code, res = connections.receive(self.db, self.agency, 'highlevel', raw, {'x-wh-signature': sig})
        self.assertEqual((code, res['status']), (200, 'ingested'))
        code, _ = connections.receive(self.db, self.agency, 'highlevel', raw.replace(b'hl_rsa', b'hl_rsX'), {'x-wh-signature': sig})
        self.assertEqual(code, 401)

    def test_no_drift_alarm_when_the_platform_reports_no_version(self):
        self.booked()
        cid = self.run_through(self.payload('hl_quiet'))
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM findings WHERE call_id=? AND type='agent_drift'", cid), 0)

    def test_actions_become_tool_calls_and_the_contact_is_carried(self):
        _, call = providers.get('highlevel').parse(self.payload(), {})[0]
        n = pipeline.retell.normalise(call)
        self.assertEqual([t['role'] for t in n['turns']], ['caller', 'agent', 'agent'])
        self.assertEqual(n['tool_calls'][0]['name'], 'book_appointment')
        self.assertEqual(n['tool_calls'][0]['arguments']['contactId'], 'c1')


class ElevenLabsTests(AdapterBase):
    provider, agent = 'elevenlabs', 'el_agent_1'

    def sign(self, raw, payload, ts=None):
        ts = str(int(ts or time.time()))
        return {'ElevenLabs-Signature': f"t={ts},v0={hmac.new(SECRET.encode(), ts.encode() + b'.' + raw, hashlib.sha256).hexdigest()}"}

    def payload(self, call_id='conv_1'):
        return {'type': 'post_call_transcription', 'event_timestamp': int(time.time()), 'data': {
            'agent_id': 'el_agent_1', 'conversation_id': call_id, 'status': 'done', 'version_id': 'v3',
            'transcript': [
                {'role': 'user', 'message': 'Hi, can I book a cleaning on Thursday at 10am?', 'time_in_call_secs': 2},
                {'role': 'agent', 'message': 'Sure, let me book that.', 'time_in_call_secs': 5,
                 'tool_calls': [{'request_id': 'r1', 'tool_name': 'book_appointment',
                                 'params_as_json': json.dumps({'startTime': THU_10, 'contactId': 'c1', 'calendarId': 'cal'})}],
                 'tool_results': [{'request_id': 'r1', 'tool_name': 'book_appointment', 'result_value': '{"id": "apt_a"}', 'is_error': False}]},
                {'role': 'agent', 'message': "You're booked for Thursday at 10am.", 'time_in_call_secs': 9}],
            'metadata': {'start_time_unix_secs': int(started().timestamp()), 'call_duration_secs': 95,
                         'termination_reason': 'end_call tool', 'phone_call': {'direction': 'inbound', 'external_number': '+15550001111',
                                                                               'agent_number': '+15550002222'}},
            'analysis': {'call_successful': 'success', 'transcript_summary': 'Booked'}}}

    def test_an_old_signature_is_refused(self):
        p = self.payload()
        raw = json.dumps(p).encode()
        code, _ = self.send(p, headers=self.sign(raw, p, ts=time.time() - 3600), raw=raw)
        self.assertEqual(code, 401)

    def test_audio_and_failure_webhooks_are_ignored(self):
        p = {'type': 'post_call_audio', 'data': {'agent_id': 'el_agent_1', 'conversation_id': 'x', 'full_audio': ''}}
        self.assertEqual(self.send(p)[1]['status'], 'ignored')


class SynthflowTests(AdapterBase):
    provider, agent = 'synthflow', 'sf_model_1'

    def sign(self, raw, payload):
        cid = payload['call']['call_id']
        return {'Synthflow-Signature': base64.b64encode(hmac.new(SECRET.encode(), cid.encode(), hashlib.sha256).digest()).decode()}

    def payload(self, call_id='sf_call_1'):
        return {'status': 'completed', 'lead': {'name': 'A', 'phone_number': '+15550001111'},
                'call': {'call_id': call_id, 'model_id': 'sf_model_1', 'status': 'completed', 'end_call_reason': 'human_goodbye',
                         'start_time': iso(started()), 'duration': 80, 'timezone': TZ, 'direction': 'inbound', 'from_number': '+15550001111',
                         'transcript': convo('bot', 'human')},
                'executed_actions': {'book_appointment': {
                    'name': 'book_appointment', 'action_type': 'CUSTOM_ACTION', 'call_id': call_id, 'model_id': 'sf_model_1',
                    'parameters_hard_coded': {'calendarId': 'cal'},
                    'parameters_from_llm': {'startTime': THU_10, 'contactId': 'c1'}, 'error_message': None,
                    'return_value': {'id': 'apt_a'}, 'timestamp': 1}},
                'analysis': {'goal': 'booked'}}


class BlandTests(AdapterBase):
    provider, agent = 'bland', 'pw_front_desk'

    def sign(self, raw, payload):
        return {'X-Webhook-Signature': hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()}

    def payload(self, call_id='bl_call_1'):
        t0 = started()
        return {'call_id': call_id, 'c_id': call_id, 'call_length': 1.5, 'to': '+15550002222', 'from': '+15550001111',
                'completed': True, 'inbound': True, 'status': 'completed', 'answered_by': 'human', 'pathway_id': 'pw_front_desk',
                'started_at': iso(t0), 'summary': 'Booked a cleaning', 'call_ended_by': 'USER',
                'transcripts': [{'id': 1, 'user': 'user', 'text': 'Hi, can I book a cleaning on Thursday at 10am?', 'created_at': iso(t0)},
                                {'id': 2, 'user': 'assistant', 'text': 'Sure, let me book that.', 'created_at': iso(t0 + timedelta(seconds=4))},
                                {'id': 3, 'user': 'agent-action', 'text': 'Ran tool book', 'created_at': iso(t0 + timedelta(seconds=5))},
                                {'id': 4, 'user': 'assistant', 'text': "You're booked for Thursday at 10am.", 'created_at': iso(t0 + timedelta(seconds=9))}],
                'variables': {}, 'metadata': {}}

    def test_a_kept_booking_is_verified_and_a_wrong_one_is_contradicted(self):
        # Bland's post-call body has no tool results: the promise comes from the conversation and the record is
        # found through the caller's phone number
        super().test_a_kept_booking_is_verified_and_a_wrong_one_is_contradicted()
        obs = self.db.one('SELECT evidence_grade FROM observations ORDER BY id DESC LIMIT 1')
        self.assertEqual(obs['evidence_grade'], 'phone_match')

    def test_no_false_alarms_from_what_bland_does_not_report(self):
        self.booked()
        cid = self.run_through(self.payload('bl_quiet'))
        types = sorted(r['type'] for r in self.db.all('SELECT type FROM findings WHERE call_id=?', cid))
        self.assertEqual(types, ['booking'])          # no false_success, no agent_drift for an unreported version
        self.assertEqual(loads(self.db.val('SELECT payload FROM binding_receipts WHERE call_id=?', cid))['drift'], 'unreported')

    def test_the_compact_json_signature_variant_is_accepted(self):
        p = self.payload('bl_compact')
        pretty = json.dumps(p, indent=2).encode()
        sig = hmac.new(SECRET.encode(), json.dumps(p, separators=(',', ':')).encode(), hashlib.sha256).hexdigest()
        code, res = connections.receive(self.db, self.agency, 'bland', pretty, {'X-Webhook-Signature': sig})
        self.assertEqual((code, res['status']), (200, 'ingested'))


class GenericTests(AdapterBase):
    provider, agent = 'generic', 'my-bot'

    def sign(self, raw, payload):
        return {'Authorization': f'Bearer {SECRET}'}

    def payload(self, call_id='g_1'):
        return {'event': 'call_ended', 'call': {
            'id': call_id, 'agent_id': 'my-bot', 'agent_version': '7', 'started_at': iso(started()),
            'ended_at': iso(started() + timedelta(minutes=2)), 'direction': 'inbound', 'from': '+15550001111', 'to': '+15550002222',
            'turns': [{'role': 'caller', 'text': 'Hi, can I book a cleaning on Thursday at 10am?'},
                      {'role': 'agent', 'text': 'Sure, let me book that.'},
                      {'role': 'agent', 'text': "You're booked for Thursday at 10am."}],
            'tool_calls': [{'name': 'book_appointment', 'args': {'startTime': THU_10, 'contactId': 'c1', 'calendarId': 'cal'},
                            'result': {'id': 'apt_a'}, 'ok': True, 'after_turn': 1}]}}

    def test_hmac_signature_also_works(self):
        p = self.payload('g_hmac')
        raw = json.dumps(p).encode()
        code, res = self.send(p, headers={'X-Lignd-Signature': base.sign_lignd(raw, SECRET)}, raw=raw)
        self.assertEqual(res['status'], 'ingested')

    def test_tool_call_lands_after_the_turn_it_names(self):
        _, call = providers.get('generic').parse(self.payload(), {})[0]
        roles = [i['role'] for i in call['transcript_with_tool_calls']]
        self.assertEqual(roles, ['user', 'agent', 'tool_call_invocation', 'tool_call_result', 'agent'])


MAP = {'auth': {'type': 'hmac_hex', 'header': 'X-Signature', 'prefix': 'sha256='},
       'only_if': {'path': 'event', 'equals': 'call.completed'},
       'fields': {'call_id': 'data.id', 'agent_id': 'data.assistant.id', 'started_at': 'data.started',
                  'duration_s': 'data.seconds', 'from': 'data.caller', 'direction': 'data.dir',
                  'transcript': 'data.messages', 'turn_role': 'speaker', 'turn_text': 'body',
                  'tool_calls': 'data.actions', 'tool_name': 'fn', 'tool_args': 'input', 'tool_result': 'output', 'tool_ok': 'ok'},
       'roles': {'agent': ['ai'], 'caller': ['customer']}}


class MappingTests(AdapterBase):
    provider, agent = 'mapping', 'acme_ai_7'

    def config(self):
        return MAP

    def sign(self, raw, payload):
        return {'X-Signature': 'sha256=' + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()}

    def payload(self, call_id='m_1'):
        return {'event': 'call.completed', 'data': {
            'id': call_id, 'assistant': {'id': 'acme_ai_7'}, 'started': int(started().timestamp()), 'seconds': 70,
            'caller': '+15550001111', 'dir': 'inbound',
            'messages': [{'speaker': 'customer', 'body': 'Hi, can I book a cleaning on Thursday at 10am?'},
                         {'speaker': 'ai', 'body': 'Sure, let me book that.'},
                         {'speaker': 'ai', 'body': "You're booked for Thursday at 10am."}],
            'actions': [{'fn': 'book_appointment', 'input': json.dumps({'startTime': THU_10, 'contactId': 'c1', 'calendarId': 'cal'}),
                         'output': {'id': 'apt_a'}, 'ok': True}]}}

    def test_other_events_are_ignored(self):
        p = dict(self.payload(), event='call.started')
        self.assertEqual(self.send(p)[1]['status'], 'ignored')

    def test_a_map_without_required_fields_is_refused(self):
        with self.assertRaises(providers.IngestError):
            connections.create(self.db, self.aid, 'mapping', name='bad', secret='x', config={'fields': {'call_id': 'id'}})


class ConnectionTests(Base):
    def setUp(self):
        super().setUp()
        self.agency = self.db.one('SELECT * FROM agencies WHERE id=?', self.aid)

    def test_no_connection_means_401_and_is_logged(self):
        code, res = connections.receive(self.db, self.agency, 'elevenlabs', b'{}', {})
        self.assertEqual(code, 401)
        self.assertEqual(self.db.val("SELECT outcome FROM webhook_events ORDER BY id DESC LIMIT 1"), 'no_connection:elevenlabs')

    def test_a_secret_is_required(self):
        with self.assertRaises(connections.ConnectionError_):
            connections.create(self.db, self.aid, 'bland', secret='')

    def test_several_accounts_on_one_platform(self):
        connections.create(self.db, self.aid, 'generic', name='A', secret='one')
        connections.create(self.db, self.aid, 'generic', name='B', secret='two')
        code, res = connections.receive(self.db, self.agency, 'generic', b'{"event":"call_started"}', {'Authorization': 'Bearer two'})
        self.assertEqual((code, res['status']), (200, 'ignored'))
        self.assertEqual(self.db.val("SELECT events FROM provider_connections WHERE name='B'"), 1)

    def test_a_turned_off_connection_rejects(self):
        cid = connections.create(self.db, self.aid, 'generic', secret='one')
        connections.remove(self.db, self.aid, cid)
        code, _ = connections.receive(self.db, self.agency, 'generic', b'{}', {'Authorization': 'Bearer one'})
        self.assertEqual(code, 401)

    def test_unknown_platform(self):
        code, _ = connections.receive(self.db, self.agency, 'nope', b'{}', {})
        self.assertEqual(code, 404)

    def test_call_ids_from_different_platforms_never_collide(self):
        self.db.update('clients', {'id': self.cid}, retell_agent_id='same_agent')
        connections.create(self.db, self.aid, 'generic', secret='s')
        p = {'event': 'call_ended', 'call': {'id': 'X1', 'agent_id': 'same_agent', 'transcript': 'Agent: hello'}}
        a = connections.receive(self.db, self.agency, 'generic', json.dumps(p).encode(), {'Authorization': 'Bearer s'})[1]
        b = pipeline.ingest(self.db, self.aid, {'event': 'call_ended', 'call': {'call_id': 'X1', 'agent_id': 'same_agent',
                                                                                 'transcript_with_tool_calls': []}})
        self.assertEqual((a['status'], b['status']), ('ingested', 'ingested'))
        self.assertEqual(sorted(r['provider'] for r in self.db.all('SELECT provider FROM calls')), ['generic', 'retell'])

    def test_clients_can_be_created_on_every_platform(self):
        for p in providers.ALL_PROVIDERS:
            accounts.create_client(self.db, self.aid, name=f'C {p}', retell_agent_id=f'ag_{p}', timezone=TZ, provider=p)
        with self.assertRaises(accounts.AccountError):
            accounts.create_client(self.db, self.aid, name='bad', retell_agent_id='x', timezone=TZ, provider='nope')


class BaseHelperTests(unittest.TestCase):
    def test_times(self):
        self.assertEqual(base.to_ms(1739537297), 1739537297000)
        self.assertEqual(base.to_ms(1739537297000), 1739537297000)
        self.assertEqual(base.to_ms('2025-10-27T10:59:46+01:00'), 1761559186000)
        self.assertIsNone(base.to_ms('tomorrow'))

    def test_text_transcripts(self):
        t = base.parse_text_transcript('bot: Hi there\nhuman: I need a\nplumber tomorrow\nNotes: ignored?')
        self.assertEqual([(x['role'], x['content']) for x in t][:2], [('agent', 'Hi there'), ('user', 'I need a plumber tomorrow Notes: ignored?')])

    def test_dig(self):
        o = {'a': {'b': [{'c': 1}, {'c': 2}]}}
        self.assertEqual(base.dig(o, 'a.b[1].c'), 2)
        self.assertEqual(base.dig(o, 'a.b[*].c'), [1, 2])
        self.assertIsNone(base.dig(o, 'a.x'))


if __name__ == '__main__':
    unittest.main()
