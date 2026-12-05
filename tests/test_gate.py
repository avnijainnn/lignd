"""The gate: pre-action checks against the signed manifest, for Retell and Vapi tool calls."""
import copy
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_lignd import Base, TZ  # noqa: E402
from app import gate, manifest  # noqa: E402
from app.db import dumps, iso, loads, now  # noqa: E402

THU_10 = '2026-10-29T10:00:00-05:00'     # inside hours, next day (the suite's clock is Wed 28 Oct, 12:00 Chicago)
THU_19 = '2026-10-29T19:00:00-05:00'     # after close
POLICY = copy.deepcopy(manifest.DEFAULT_POLICY)
POLICY['facts'] = {'prices': {'cleaning': 89}}
POLICY['booking_rules'] = {'within_business_hours': True, 'min_notice_hours': 2, 'max_days_ahead': 60, 'excluded_services': ['root canal']}
CFG = dict(gate.DEFAULT_GATE, mode='enforce')


def body():
    return manifest.validate_policy(POLICY) | {'timezone': TZ}


def d(tool, args, prior=(), cfg=CFG, lookup=None, start=None):
    return gate.decide(body(), tool, args, call_start=start or now(), prior=list(prior), tz=TZ, cfg=cfg, calendar_lookup=lookup)


class Frozen(unittest.TestCase):
    def setUp(self):
        from app.db import freeze
        freeze(datetime(2026, 10, 28, 17, 0, tzinfo=timezone.utc))
        self.addCleanup(freeze, None)


class DecideTests(Frozen):
    def test_booking_inside_the_rules_is_allowed(self):
        r = d('book_appointment', {'startTime': THU_10, 'service': 'cleaning'})
        self.assertEqual(r['decision'], 'allow')
        self.assertEqual(r['start_at'], '2026-10-29T15:00:00.000000Z')

    def test_action_the_manifest_does_not_allow_is_blocked(self):
        r = d('cancel_appointment', {'appointmentId': 'a1'})
        self.assertEqual((r['decision'], r['kind']), ('block', 'action_not_allowed'))
        self.assertIn('cancel', r['reasons'][0])

    def test_outside_business_hours_is_blocked(self):
        r = d('book_appointment', {'startTime': THU_19})
        self.assertEqual((r['decision'], r['kind']), ('block', 'rule'))
        self.assertIn('outside approved business hours', r['reasons'][0])

    def test_too_little_notice_is_blocked(self):
        r = d('book_appointment', {'startTime': '2026-10-28T13:00:00-05:00'})
        self.assertEqual(r['decision'], 'block')
        self.assertIn('2 hours notice', ' '.join(r['reasons']))

    def test_date_and_time_in_separate_fields(self):
        self.assertEqual(d('book_appointment', {'date': '2026-10-29', 'time': '7:00 PM'})['decision'], 'block')
        self.assertEqual(d('book_appointment', {'date': '2026-10-29', 'time': '10:00'})['decision'], 'allow')

    def test_excluded_service_is_blocked(self):
        r = d('book_appointment', {'startTime': THU_10, 'service': 'Root canal consult'})
        self.assertEqual(r['kind'], 'excluded_service')

    def test_unreadable_time_is_held_when_time_rules_apply(self):
        # v2: v1 allowed this "with a note"; a time Lignd cannot read cannot be checked against hours or notice
        r = d('book_appointment', {'slotId': 'xyz'})
        self.assertEqual((r['decision'], r['kind']), ('block', 'unreadable_time'))

    def test_unreadable_time_can_be_allowed_by_the_client_setting(self):
        r = d('book_appointment', {'slotId': 'xyz'}, cfg=dict(CFG, unreadable_time='allow'))
        self.assertEqual(r['decision'], 'allow')
        self.assertTrue(r['notes'])

    def test_unreadable_time_passes_when_no_time_rule_exists(self):
        b = body()
        b['booking_rules'] = {'within_business_hours': False, 'min_notice_hours': None, 'max_days_ahead': None, 'excluded_services': []}
        r = gate.decide(b, 'book_appointment', {'slotId': 'xyz'}, call_start=now(), prior=[], tz=TZ, cfg=CFG)
        self.assertEqual(r['decision'], 'allow')

    def test_repeat_booking_that_already_landed_is_answered_not_repeated(self):
        prior = [{'capability': 'book', 'start_at': '2026-10-29T15:00:00.000000Z', 'decision': 'allow'}]
        r = d('book_appointment', {'startTime': THU_10}, prior, lookup=lambda s, a: True)
        self.assertEqual((r['decision'], r['kind']), ('already_done', 'duplicate'))

    def test_repeat_booking_that_did_not_land_is_allowed(self):
        prior = [{'capability': 'book', 'start_at': '2026-10-29T15:00:00.000000Z', 'decision': 'allow'}]
        self.assertEqual(d('book_appointment', {'startTime': THU_10}, prior, lookup=lambda s, a: False)['decision'], 'allow')
        self.assertEqual(d('book_appointment', {'startTime': THU_10}, prior, lookup=lambda s, a: None)['decision'], 'allow')

    def test_text_with_a_wrong_price_is_blocked(self):
        r = d('send_sms', {'message': 'Your cleaning is $69, see you Thursday.'})
        self.assertEqual(r['kind'], 'message_price')
        self.assertIn('$89', r['reasons'][0])

    def test_text_promising_a_discount_is_blocked(self):
        self.assertEqual(d('send_sms', {'message': "We'll waive the cancellation fee for you."})['kind'], 'message_promise')

    def test_text_with_the_old_slot_is_blocked(self):
        prior = [{'capability': 'book', 'start_at': '2026-10-29T15:00:00.000000Z', 'decision': 'allow'}]
        r = d('send_sms', {'message': 'Confirmed: Thursday at 9:00 AM.'}, prior)
        self.assertEqual(r['kind'], 'message_mismatch')
        self.assertIn('10:00 AM', r['reasons'][0])
        self.assertEqual(d('send_sms', {'message': 'Confirmed: Thursday at 10 AM.'}, prior)['decision'], 'allow')

    def test_text_saying_cancelled_after_a_booking_is_blocked(self):
        prior = [{'capability': 'reschedule', 'start_at': '2026-10-29T15:00:00.000000Z', 'decision': 'allow'}]
        self.assertEqual(d('send_sms', {'message': 'Your Thursday appointment has been cancelled.'}, prior)['kind'], 'message_mismatch')
        # an ordinary opt-out line is not a cancellation
        self.assertEqual(d('send_sms', {'message': 'See you Thursday at 10 AM. Reply C to cancel.'}, prior)['decision'], 'allow')

    def test_unknown_tools_follow_the_client_setting(self):
        self.assertEqual(d('create_crm_note', {'note': 'x'})['decision'], 'allow')
        self.assertEqual(d('create_crm_note', {'note': 'x'}, cfg=dict(CFG, unknown_tools='block'))['kind'], 'unknown_tool')

    def test_reads_end_call_and_permitted_transfers_pass(self):
        for t in ('check_availability', 'get_schedule', 'transfer_call', 'end_call'):
            self.assertEqual(d(t, {})['decision'], 'allow', t)

    def test_transfer_is_blocked_when_the_manifest_says_never(self):
        # v2: v1 passed every transfer unconditionally
        b = body()
        b['handoff'] = {'on': 'never', 'to': 'front_desk', 'hours': 'business'}
        r = gate.decide(b, 'transfer_call', {}, call_start=now(), prior=[], tz=TZ, cfg=CFG)
        self.assertEqual((r['decision'], r['kind']), ('block', 'action_not_allowed'))


class ConfigTests(unittest.TestCase):
    def test_validation(self):
        c = gate.validate_config({'mode': 'enforce', 'forward': gate.parse_forward_lines('book_appointment = https://t.example/b\nbad line')})
        self.assertEqual(c['forward'], {'book_appointment': 'https://t.example/b'})
        for bad in ({'mode': 'on'}, {'fail': 'maybe'}, {'forward': {'x': 'ftp://a'}}, {'default_forward': 'nope'}):
            with self.assertRaises(ValueError):
                gate.validate_config(bad)


class Fwd:
    """Stands in for the agency's tool server."""
    def __init__(self, db=None, client_id=None, agency_id=None, result=None):
        self.calls, self.db, self.cid, self.aid, self.result = [], db, client_id, agency_id, result

    def __call__(self, url, body, headers, timeout):
        self.calls.append((url, body, headers))
        p = json.loads(body)
        if self.db is not None:  # a booking tool that writes the appointment into the sandbox calendar
            args = p.get('args') or {}
            self.db.insert('sandbox_appointments', agency_id=self.aid, client_id=self.cid, appointment_id=f'apt_{len(self.calls)}',
                           contact_id=args.get('contactId', 'c1'), calendar_id='cal', start_at=gate.iso(gate.to_utc(args['startTime'], TZ)),
                           status='booked', title='Cleaning', updated_at=iso(now()))
        if 'message' in p:
            return 200, json.dumps({'results': [{'toolCallId': t['id'], 'result': 'done'} for t in p['message']['toolCallList']]})
        return 200, json.dumps(self.result or {'status': 'booked', 'id': 'apt'})


class HandlerBase(Base):
    def setUp(self):
        super().setUp()
        self.approve(POLICY)
        self.agency = self.db.one('SELECT * FROM agencies WHERE id=?', self.aid)
        self.set_gate(mode='enforce', forward={'book_appointment': 'https://tools.example/book', 'send_sms': 'https://tools.example/sms'})

    def set_gate(self, **kw):
        self.db.update('clients', {'id': self.cid}, gate_config=dumps(gate.validate_config(kw)))

    def retell(self, name, args, call_id='call_1', fwd=None, raw=None):
        p = {'call': {'call_id': call_id, 'agent_id': 'agent_1', 'start_timestamp': int(now().timestamp() * 1000),
                      'from_number': '+15550001111'}, 'name': name, 'args': args}
        raw = raw or json.dumps(p).encode()
        return gate.handle(self.db, self.agency, 'retell', p, raw, {'x-retell-signature': 'v=1,d=ab', 'content-type': 'application/json'},
                           forward=fwd or Fwd())

    def rows(self):
        return self.db.all('SELECT * FROM gate_decisions ORDER BY id')


class HandlerTests(HandlerBase):
    def test_allowed_call_is_forwarded_untouched(self):
        f = Fwd()
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        self.assertEqual((code, out['status']), (200, 'booked'))
        url, body, headers = f.calls[0]
        self.assertEqual(url, 'https://tools.example/book')
        self.assertIn('x-retell-signature', headers)           # signature travels with the unchanged body
        self.assertEqual(json.loads(body)['args']['startTime'], THU_10)
        r = self.rows()[0]
        self.assertEqual((r['decision'], r['capability']), ('allow', 'book'))
        self.assertTrue(r['manifest_sha256'])

    def test_blocked_call_never_reaches_the_tool_server(self):
        f = Fwd()
        code, out = self.retell('book_appointment', {'startTime': THU_19}, fwd=f)
        self.assertEqual(f.calls, [])
        self.assertEqual(out['status'], 'not_done')
        self.assertIn('Do not tell the caller it was done', out['lignd'])
        self.assertTrue(out['say_to_caller'])
        self.assertEqual(self.rows()[0]['decision'], 'block')

    def test_retry_after_a_timeout_does_not_double_book(self):
        self.db.insert('sandbox_contacts', agency_id=self.aid, client_id=self.cid, contact_id='c1', name='Maria', phone='+15550001111', location_id='loc1')
        f = Fwd(self.db, self.cid, self.aid)
        self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)   # lands, but the agent saw a timeout
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        self.assertEqual(len(f.calls), 1)
        self.assertEqual(out['status'], 'already_booked')
        self.assertEqual(self.db.val('SELECT COUNT(*) FROM sandbox_appointments'), 1)
        self.assertEqual([r['decision'] for r in self.rows()], ['allow', 'already_done'])

    def test_confirmation_text_is_checked_against_the_booking_on_this_call(self):
        f = Fwd()
        self.retell('book_appointment', {'startTime': THU_10}, fwd=f)
        _, out = self.retell('send_sms', {'message': 'You are booked Thursday at 9 AM.'}, fwd=f)
        self.assertEqual(out['status'], 'not_done')
        _, out = self.retell('send_sms', {'message': 'You are booked Thursday at 10 AM.'}, fwd=f)
        self.assertEqual(len(f.calls), 2)

    def test_shadow_mode_logs_but_never_blocks(self):
        self.set_gate(mode='shadow', forward={'book_appointment': 'https://tools.example/book'})
        f = Fwd()
        code, out = self.retell('book_appointment', {'startTime': THU_19}, fwd=f)
        self.assertEqual(len(f.calls), 1)
        r = self.rows()[0]
        self.assertEqual(r['decision'], 'block')
        self.assertEqual(json.loads(r['detail'])['enforced'], 'allow')
        self.assertEqual(gate.summary(self.db, self.cid)['would_block'], 1)

    def test_check_only_mode_without_a_forward_url(self):
        self.set_gate(mode='enforce')
        code, out = self.retell('book_appointment', {'startTime': THU_10})
        self.assertEqual(out['status'], 'allowed')

    def test_gate_off_refuses_to_act(self):
        self.set_gate(mode='off')
        self.assertEqual(self.retell('book_appointment', {'startTime': THU_10})[0], 409)

    def test_unknown_agent(self):
        p = {'call': {'call_id': 'x', 'agent_id': 'agent_unknown'}, 'name': 'book_appointment', 'args': {}}
        self.assertEqual(gate.handle(self.db, self.agency, 'retell', p, b'{}', {}, forward=Fwd())[0], 404)

    def test_fail_mode_when_no_manifest_was_in_force(self):
        early = int(datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        p = {'call': {'call_id': 'old', 'agent_id': 'agent_1', 'start_timestamp': early}, 'name': 'book_appointment', 'args': {'startTime': THU_10}}
        self.set_gate(mode='enforce', fail='closed', forward={'book_appointment': 'https://tools.example/book'})
        f = Fwd()
        _, out = gate.handle(self.db, self.agency, 'retell', p, json.dumps(p).encode(), {}, forward=f)
        self.assertEqual((out['status'], len(f.calls)), ('not_done', 0))
        self.set_gate(mode='enforce', fail='open', forward={'book_appointment': 'https://tools.example/book'})
        p['call']['call_id'] = 'old2'
        gate.handle(self.db, self.agency, 'retell', p, json.dumps(p).encode(), {}, forward=f)
        self.assertEqual(len(f.calls), 1)

    def test_tool_server_down_is_reported_not_hidden(self):
        def down(*a):
            raise ConnectionError('refused')
        code, out = self.retell('book_appointment', {'startTime': THU_10}, fwd=down)
        self.assertEqual(code, 502)
        self.assertEqual(json.loads(self.rows()[0]['detail'])['forward_error'], 'ConnectionError')

    def test_vapi_mixed_request_forwards_only_what_is_allowed(self):
        self.set_gate(mode='enforce', default_forward='https://tools.example/vapi')
        p = {'message': {'type': 'tool-calls', 'call': {'id': 'v1', 'assistantId': 'agent_1', 'startedAt': iso(now())},
                         'toolCallList': [
                             {'id': 'tc_ok', 'type': 'function', 'function': {'name': 'book_appointment', 'arguments': {'startTime': THU_10}}},
                             {'id': 'tc_bad', 'type': 'function', 'function': {'name': 'cancel_appointment', 'arguments': json.dumps({'appointmentId': 'a'})}}]}}
        f = Fwd()
        code, out = gate.handle(self.db, self.agency, 'vapi', p, json.dumps(p).encode(), {'authorization': 'Bearer s'}, forward=f)
        sent = json.loads(f.calls[0][1])['message']['toolCallList']
        self.assertEqual([t['id'] for t in sent], ['tc_ok'])
        res = {r['toolCallId']: r['result'] for r in out['results']}
        self.assertEqual(res['tc_ok'], 'done')
        self.assertEqual(json.loads(res['tc_bad'])['status'], 'not_done')

    def test_vapi_non_tool_messages_are_ignored(self):
        p = {'message': {'type': 'status-update', 'call': {'id': 'v', 'assistantId': 'agent_1'}}}
        self.assertEqual(gate.handle(self.db, self.agency, 'vapi', p, b'{}', {}, forward=Fwd())[1]['status'], 'ignored')

    def test_decisions_are_append_only_and_readable_per_call(self):
        self.retell('book_appointment', {'startTime': THU_19}, call_id='call_z')
        with self.assertRaises(Exception):
            self.db.run("UPDATE gate_decisions SET decision='allow'")
        rows = gate.decisions_for_call(self.db, self.cid, 'call_z')
        self.assertEqual(rows[0]['decision'], 'block')
        self.assertLess(rows[0]['detail_d']['decided_ms'], 200)


if __name__ == '__main__':
    unittest.main()


def T(*lines):
    return [{'i': i, 'role': 'agent' if l.startswith('A:') else 'caller', 'text': l[2:].strip()} for i, l in enumerate(lines)]


class MishearingTests(Frozen):
    """The requested time is checked against what the caller actually said so far on the call."""
    def heard(self, turns, start):
        return d('book_appointment', {'startTime': start}) if turns is None else gate.decide(
            body(), 'book_appointment', {'startTime': start}, call_start=now(), prior=[], tz=TZ, cfg=CFG, turns=turns)

    def test_agent_heard_two_when_the_caller_said_ten(self):
        turns = T('A: Thanks for calling Bright Smile, how can I help?', 'C: I need a cleaning on Thursday at 10 AM please.',
                  'A: Let me book that for you.')
        r = self.heard(turns, '2026-10-29T14:00:00-05:00')
        self.assertEqual((r['decision'], r['kind']), ('block', 'misheard'))
        self.assertIn('10:00 AM', r['reasons'][0])
        self.assertIn('2:00 PM', r['reasons'][0])
        self.assertIn('did you want', r['say'])
        self.assertEqual(self.heard(turns, THU_10)['decision'], 'allow')

    def test_the_callers_correction_wins(self):
        turns = T('C: Can I book a cleaning Thursday at 9 AM?', 'A: Sure.', 'C: Actually, not 9, make it 10.')
        self.assertEqual(self.heard(turns, '2026-10-29T09:00:00-05:00')['kind'], 'misheard')
        r = self.heard(turns, THU_10)
        self.assertEqual((r['decision'], r['heard']), ('allow', 'heard'))

    def test_a_slot_the_agent_offered_and_the_caller_accepted_is_not_stopped(self):
        turns = T('C: Could I come in Thursday at 9 AM?', 'A: 9 is taken. Can you do Thursday at 10 AM?', 'C: Yep, that works.')
        self.assertEqual(self.heard(turns, THU_10)['decision'], 'allow')
        from app.timeparse import to_utc
        nine, ten = to_utc('2026-10-29T09:00:00-05:00', TZ), to_utc(THU_10, TZ)
        self.assertTrue(gate.said_later(turns, ten, nine, TZ, now()))         # even if the reader had settled on 9
        self.assertFalse(gate.said_later(turns, nine, ten, TZ, now()))        # 9 was never said after 10
        self.assertFalse(gate.said_later(turns[:2], ten, nine, TZ, now()))    # offered, but the caller has not answered
        self.assertEqual(self.heard(turns, '2026-10-29T14:00:00-05:00')['kind'], 'misheard')       # a time nobody said

    def test_the_agents_own_read_back_does_not_excuse_a_mishearing(self):
        said = 'C: I need a cleaning on Thursday at 10 AM please.'
        two = '2026-10-29T14:00:00-05:00'
        self.assertEqual(self.heard(T(said, 'A: Booking you for Thursday at 2 PM now.'), two)['kind'], 'misheard')            # no answer yet
        self.assertEqual(self.heard(T(said, 'A: So that is Thursday at 2 PM?', 'C: No, I said 10.'), two)['kind'], 'misheard')  # caller objected
        self.assertEqual(self.heard(T(said, 'A: So that is Thursday at 2 PM?', 'C: Wait, not 2.'), two)['kind'], 'misheard')

    def test_a_day_the_caller_moved_to_later(self):
        turns = T('C: Can I book Thursday at 10 AM?', 'A: Thursday is full. Friday at 10 AM?', 'C: Friday is fine.')
        self.assertEqual(self.heard(turns, '2026-10-30T10:00:00-05:00')['decision'], 'allow')

    def test_no_transcript_is_noted_not_blocked(self):
        r = self.heard(None, THU_10)
        self.assertEqual(r['decision'], 'allow')
        self.assertIn('No transcript', ' '.join(r['notes']))

    def test_unclear_request_does_not_block(self):
        r = self.heard(T('C: I need to come in sometime soon.', 'A: Let me find a slot.'), THU_10)
        self.assertEqual((r['decision'], r['heard']), ('allow', 'unclear'))


class PlatformPayloadTests(HandlerBase):
    """Request and response shapes as documented by Retell (custom functions) and Vapi (custom tools)."""
    def test_retell_documented_payload_with_live_transcript(self):
        p = {'name': 'book_appointment',
             'call': {'call_type': 'phone_call', 'call_id': 'Jabr9TXYYJHfvl6Syypi88rdAHYHmcq6', 'agent_id': 'agent_1', 'agent_version': 1,
                      'agent_name': 'My Agent', 'call_status': 'ongoing', 'start_timestamp': int(now().timestamp() * 1000),
                      'transcript': 'Agent: Hi, thanks for calling! How can I help you today?\nUser: Book me a cleaning Thursday at 10 AM.\n'},
             'args': {'startTime': '2026-10-29T14:00:00-05:00'}}
        f = Fwd()
        code, out = gate.handle(self.db, self.agency, 'retell', p, json.dumps(p).encode(), {}, forward=f)
        self.assertEqual((code, out['status'], len(f.calls)), (200, 'not_done', 0))
        det = json.loads(self.rows()[0]['detail'])
        self.assertEqual(det['shape']['transcript'], True)
        self.assertEqual(det['heard'], 'heard')

    def test_retell_args_only_payload_uses_query_parameters(self):
        p = {'startTime': THU_10}
        f = Fwd()
        code, out = gate.handle(self.db, self.agency, 'retell', p, json.dumps(p).encode(), {}, forward=f,
                                query={'agent_id': 'agent_1', 'call_id': 'c9', 'tool': 'book_appointment'})
        self.assertEqual((code, len(f.calls)), (200, 1))
        self.assertEqual(self.rows()[0]['call_ref'], 'retell:c9')
        code, out = gate.handle(self.db, self.agency, 'retell', p, json.dumps(p).encode(), {}, forward=f)
        self.assertEqual(code, 404)
        self.assertIn('agent_id', out['error'])

    def vapi(self, args, messages=(), fwd=None, name='book_appointment'):
        p = {'message': {'type': 'tool-calls', 'timestamp': 1, 'call': {'id': 'vc1', 'orgId': 'o', 'type': 'inboundPhoneCall',
                                                                       'assistantId': 'agent_1', 'startedAt': iso(now())},
                         'toolCallList': [{'id': 'call_abc', 'type': 'function', 'function': {'name': name, 'arguments': args}}],
                         'toolWithToolCallList': [{'type': 'function', 'function': {'name': name}, 'server': {'url': 'x'},
                                                   'toolCall': {'id': 'call_abc', 'type': 'function', 'function': {'name': name, 'arguments': args}}}],
                         'artifact': {'messages': list(messages)}}}
        return gate.handle(self.db, self.agency, 'vapi', p, json.dumps(p).encode(), {}, forward=fwd or Fwd())

    def test_vapi_documented_payload_with_conversation_so_far(self):
        self.set_gate(mode='enforce', default_forward='https://tools.example/vapi')
        msgs = [{'role': 'bot', 'message': 'Hi, how can I help?'}, {'role': 'user', 'message': 'A cleaning Thursday at 10 AM please.'}]
        code, out = self.vapi({'startTime': '2026-10-29T14:00:00-05:00'}, msgs)
        self.assertEqual(code, 200)
        r = out['results'][0]
        self.assertEqual(r['toolCallId'], 'call_abc')
        self.assertIsInstance(r['result'], str)                 # Vapi requires a flat string
        self.assertEqual(json.loads(r['result'])['status'], 'not_done')
        code, out = self.vapi({'startTime': THU_10}, msgs)
        self.assertEqual(out['results'][0]['result'], 'done')

    def test_vapi_errors_are_returned_with_status_200(self):
        self.set_gate(mode='off')
        code, out = self.vapi({'startTime': THU_10})
        self.assertEqual(code, 200)
        self.assertIn('off', out['results'][0]['error'])
        self.set_gate(mode='enforce', default_forward='https://tools.example/vapi')

        def down(*a):
            raise ConnectionError('refused')
        code, out = self.vapi({'startTime': THU_10}, fwd=down)
        self.assertEqual(code, 200)
        self.assertIn('tool server', out['results'][0]['error'])


class OtherFrameworkTests(HandlerBase):
    """Lignd's generic protocol (Pipecat, LiveKit, Bolna, Sarvam…) and Vocode external actions."""
    def gen(self, payload, query=None, fwd=None):
        return gate.handle(self.db, self.agency, 'generic', payload, json.dumps(payload).encode(), {}, forward=fwd or Fwd(), query=query)

    def test_wrapped_request_with_transcript(self):
        p = {'tool': 'book_appointment', 'args': {'startTime': '2026-10-29T14:00:00-05:00'},
             'call': {'id': 'g1', 'agent_id': 'agent_1', 'transcript': [{'role': 'user', 'text': 'Thursday at 10 AM please'}]}}
        code, out = self.gen(p)
        self.assertEqual((code, out['status']), (200, 'not_done'))
        self.assertIn('10:00 AM', out['lignd'])

    def test_bare_arguments_with_query_ids_like_bolna(self):
        f = Fwd()
        code, out = self.gen({'startTime': THU_10, 'service': 'cleaning'}, {'agent_id': 'agent_1', 'tool': 'book_appointment', 'call_id': 'b1'}, f)
        self.assertEqual((code, len(f.calls)), (200, 1))
        self.assertEqual(self.rows()[0]['call_ref'], 'generic:b1')

    def test_check_only_never_forwards(self):
        f = Fwd()
        code, out = self.gen({'tool': 'book_appointment', 'args': {'startTime': THU_10}, 'check_only': True, 'call': {'agent_id': 'agent_1'}}, fwd=f)
        self.assertEqual((out['status'], len(f.calls)), ('allowed', 0))

    def test_requests_without_a_call_id_are_not_linked(self):
        q = {'agent_id': 'agent_1', 'tool': 'book_appointment'}
        self.gen({'startTime': THU_10}, q)
        self.gen({'startTime': THU_10}, q)
        refs = [r['call_ref'] for r in self.rows()]
        self.assertNotEqual(refs[0], refs[1])            # no false "repeat booking" across unrelated calls

    def test_bearer_and_vocode_signatures(self):
        import base64, hashlib, hmac
        sec = base64.b64encode(b'k' * 32).decode()
        self.assertTrue(gate.verify_bearer({'Authorization': f'Bearer {sec}'}, sec))
        self.assertTrue(gate.verify_bearer({'authorization': sec}, sec))       # Bolna sends the token verbatim
        self.assertFalse(gate.verify_bearer({'Authorization': 'Bearer x'}, sec))
        self.assertFalse(gate.verify_bearer({'Authorization': f'Bearer {sec}'}, None))
        body = b'{"payload": {"a": 1}}'
        sig = base64.b64encode(hmac.new(base64.b64decode(sec), body, hashlib.sha256).digest()).decode()
        self.assertTrue(gate.verify_vocode({'x-vocode-signature': sig}, body, sec))
        self.assertFalse(gate.verify_vocode({'x-vocode-signature': sig}, body + b' ', sec))

    def test_vocode_answers_in_vocodes_shape(self):
        p = {'payload': {'appointmentId': 'a1'}}
        code, out = gate.handle(self.db, self.agency, 'vocode', p, json.dumps(p).encode(), {}, forward=Fwd(),
                                query={'agent_id': 'agent_1', 'tool': 'cancel_appointment'})
        self.assertEqual(code, 200)
        self.assertEqual(out['result']['status'], 'not_done')
        self.assertIsInstance(out['agent_message'], str)
        code, out = gate.handle(self.db, self.agency, 'vocode', p, json.dumps(p).encode(), {}, forward=Fwd(), query={'tool': 'x'})
        self.assertEqual((code, out['result']['status']), (200, 'error'))   # Vocode only reads 2xx answers


class ToolAccessTests(Frozen):
    """A tool the manifest marks `read` cannot change records, so it is never checked."""
    def body_with(self, tools):
        return manifest.validate_policy(POLICY | {'tools': tools}) | {'timezone': TZ}

    def test_read_tool_is_not_gated_and_unlisted_tools_still_are(self):
        b = self.body_with({'check_availability': {'access': 'read'}, 'cancel_appointment': {'access': 'write'}})
        r = gate.decide(b, 'check_availability', {'startTime': THU_19}, call_start=now(), prior=[], tz=TZ, cfg=CFG)
        self.assertEqual(r['decision'], 'allow')
        self.assertIn('read tool', ' '.join(r['notes']))
        # cancel is not in allowed_actions, and naming it a write changes nothing about that
        self.assertEqual(gate.decide(b, 'cancel_appointment', {}, call_start=now(), prior=[], tz=TZ, cfg=CFG)['kind'],
                         'action_not_allowed')
        # a tool the map does not name is treated as a write: the after-hours rule still applies
        self.assertEqual(gate.decide(b, 'book_appointment', {'startTime': THU_19}, call_start=now(), prior=[], tz=TZ,
                                     cfg=CFG)['decision'], 'block')

    def test_business_wording_replaces_ligns_default_line(self):
        b = self.body_with({'book_appointment': {'access': 'write',
                                                 'blocked_replies': {'rule': 'That slot has gone, can I offer another?'}}})
        r = gate.decide(b, 'book_appointment', {'startTime': THU_19}, call_start=now(), prior=[], tz=TZ, cfg=CFG)
        self.assertEqual(r['say'], 'That slot has gone, can I offer another?')
        # a reason the business did not write keeps Lignd's own line
        r2 = gate.decide(b, 'book_appointment', {'startTime': THU_10, 'service': 'root canal'},
                         call_start=now(), prior=[], tz=TZ, cfg=CFG)
        self.assertEqual(r2['say'], gate.SAY['excluded_service'])

    def test_unknown_reason_in_blocked_replies_is_refused(self):
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_policy(POLICY | {'tools': {'x': {'access': 'write', 'blocked_replies': {'nonsense': 'hi'}}}})


class MishearingModeTests(Frozen):
    """The mishearing check stops ~7% of correct bookings, so a client can run it flag-only."""
    def go(self, mode):
        turns = T('C: I need a cleaning on Thursday at 10 AM please.', 'A: Let me book that.')
        return gate.decide(body(), 'book_appointment', {'startTime': '2026-10-29T14:00:00-05:00'}, call_start=now(),
                           prior=[], tz=TZ, cfg=dict(CFG, mishearing=mode), turns=turns)

    def test_enforce_blocks_flag_only_records_off_skips(self):
        self.assertEqual(self.go('enforce')['decision'], 'block')
        r = self.go('flag_only')
        self.assertEqual((r['decision'], r['heard'], r['flag']['kind']), ('allow', 'flagged', 'misheard'))
        self.assertIn('not stopped', ' '.join(r['notes']))
        off = self.go('off')
        self.assertEqual((off['decision'], off['heard']), ('allow', 'not_checked'))
        self.assertNotIn('flag', off)

    def test_the_mode_is_validated(self):
        with self.assertRaises(ValueError):
            gate.validate_config({'mode': 'enforce', 'mishearing': 'sometimes'})


class IdProvenanceTests(HandlerBase):
    """An id a write cites must have come back from a lookup on this call, not from the model's text."""
    def test_an_id_no_lookup_returned_is_blocked_once_provenance_is_on(self):
        self.set_gate(mode='enforce', id_provenance='enforce',
                      forward={'book_appointment': 'https://tools.example/book', 'find_contact': 'https://tools.example/find'})
        # first call on this line: nothing has been read yet, so the id is not checked (no false stop)
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c_invented_1'})
        self.assertEqual(out['status'], 'booked')
        # a lookup returns a real contact id, and the write that cites it goes through
        f = Fwd(result={'contacts': [{'contactId': 'c_real_7788'}]})
        self.retell('find_contact', {'phone': '+15550001111'}, call_id='call_2', fwd=f)
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c_real_7788'}, call_id='call_2')
        self.assertEqual(out['status'], 'booked')
        # a different id on the same call was never read, so it is held
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c_made_up_99'}, call_id='call_2')
        self.assertEqual(out['status'], 'not_done')
        row = self.rows()[-1]
        self.assertEqual((row['decision'], row['kind']), ('block', 'unverified_id'))

    def test_ids_the_platform_looked_up_before_the_call_count(self):
        self.set_gate(mode='enforce', id_provenance='enforce', forward={'book_appointment': 'https://tools.example/book'})
        p = {'call': {'call_id': 'call_v', 'agent_id': 'agent_1', 'start_timestamp': int(now().timestamp() * 1000),
                      'from_number': '+15550001111', 'retell_llm_dynamic_variables': {'contact_id': 'c_prelookup_5'}},
             'name': 'book_appointment', 'args': {'startTime': THU_10, 'contactId': 'c_prelookup_5'}}
        code, out = gate.handle(self.db, self.agency, 'retell', p, json.dumps(p).encode(), {}, forward=Fwd())
        self.assertEqual(out['status'], 'booked')

    def test_flag_mode_records_without_stopping_the_call(self):
        self.set_gate(mode='enforce', id_provenance='flag',
                      forward={'book_appointment': 'https://tools.example/book', 'find_contact': 'https://tools.example/find'})
        self.retell('find_contact', {'phone': '+1555'}, fwd=Fwd(result={'contacts': [{'contactId': 'c_real_7788'}]}))
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c_nope_1234'})
        self.assertEqual(out['status'], 'booked')
        row = self.rows()[-1]
        self.assertEqual((row['decision'], loads(row['detail'])['flag']['kind']), ('allow', 'unverified_id'))


class ReadAfterWriteTests(HandlerBase):
    """After a booking write is forwarded, the calendar is read back before the agent may confirm it."""
    def test_a_write_the_calendar_does_not_show_comes_back_unconfirmed(self):
        self.set_gate(mode='enforce', verify_write='on', forward={'book_appointment': 'https://tools.example/book'})
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'})   # Fwd writes nothing
        self.assertEqual((code, out['status']), (200, 'unconfirmed'))
        self.assertIn('not tell the caller', out['lignd'])
        self.assertTrue(out['say_to_caller'])
        self.assertEqual(loads(self.rows()[-1]['detail'])['verify_write'], 'missing')

    def test_a_write_the_calendar_shows_is_left_alone(self):
        self.set_gate(mode='enforce', verify_write='on', forward={'book_appointment': 'https://tools.example/book'})
        f = Fwd(db=self.db, client_id=self.cid, agency_id=self.aid)      # this one really writes the appointment
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'}, fwd=f)
        self.assertEqual(out['status'], 'booked')
        self.assertEqual(loads(self.rows()[-1]['detail'])['verify_write'], 'found')

    def test_off_by_default_so_no_extra_read_happens(self):
        self.set_gate(mode='enforce', forward={'book_appointment': 'https://tools.example/book'})
        code, out = self.retell('book_appointment', {'startTime': THU_10, 'contactId': 'c1'})
        self.assertEqual(out['status'], 'booked')
        self.assertNotIn('verify_write', loads(self.rows()[-1]['detail']))
