"""The Lignd plugin (plugin/lignd): local checks from a signed manifest file, reporting, Pipecat and LiveKit wrappers.

Pipecat and LiveKit are not installed here. Their objects are stood in for by small classes with the same fields
their source defines (FunctionCallParams, LLMContext.get_messages, RunContext.session.history.items, ChatMessage)."""
import asyncio
import copy
import inspect
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import typing
import unittest
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'plugin'))

from test_lignd import Base, TZ, FROZEN  # noqa: E402
from app import crypto, gate, manifest  # noqa: E402
from app import plugin as pluginmod  # noqa: E402
from app.db import dumps, now  # noqa: E402
import lignd  # noqa: E402
from lignd import Lignd, LigndError, ManifestError  # noqa: E402
from lignd._engine import db as engine_db  # noqa: E402
from lignd._engine import gate as engine_gate  # noqa: E402

THU_10 = '2026-10-29T10:00:00-05:00'
THU_14 = '2026-10-29T14:00:00-05:00'
THU_19 = '2026-10-29T19:00:00-05:00'
POLICY = copy.deepcopy(manifest.DEFAULT_POLICY)
POLICY['facts'] = {'prices': {'cleaning': 89}}
POLICY['booking_rules'] = {'within_business_hours': True, 'min_notice_hours': 2, 'max_days_ahead': 60, 'excluded_services': ['root canal']}
POLICY['never_ask'] = ['ssn', 'card_number']
SECRET = 'plugin-test-secret'


class PluginBase(Base):
    def setUp(self):
        super().setUp()
        engine_db.freeze(FROZEN)
        self.addCleanup(engine_db.freeze, None)
        self.mv = self.approve(POLICY)
        self.db.update('agencies', {'id': self.aid}, gate_secret_enc=crypto.encrypt(SECRET))
        self.agency = self.db.one('SELECT * FROM agencies WHERE id=?', self.aid)
        self.made = []
        self.addCleanup(lambda: [x.close() for x in self.made])

    def client(self):
        return self.db.one('SELECT * FROM clients WHERE id=?', self.cid)

    def tick(self):
        """Move the frozen clock on a second: a version approved "now" takes effect just after the one before it."""
        from datetime import timedelta
        from app.db import freeze
        freeze(now() + timedelta(seconds=1))
        engine_db.freeze(now())

    def bundle(self):
        return pluginmod.bundle(self.db, self.client())

    def lg(self, **kw):
        kw.setdefault('mode', 'enforce')
        kw.setdefault('report', False)
        x = Lignd(self.bundle(), **kw)
        self.made.append(x)
        return x


class BundleTests(PluginBase):
    def test_exported_file_verifies_and_carries_the_approved_manifest(self):
        b = self.bundle()
        self.assertEqual(b['manifest']['sha256'], self.mv['sha256'])
        self.assertEqual(b['agent_id'], 'agent_1')
        lg = self.lg()
        self.assertEqual((lg.version, lg.sha256, lg.timezone), (1, self.mv['sha256'], TZ))

    def test_any_change_to_the_manifest_is_rejected(self):
        b = self.bundle()
        b['manifest']['body']['allowed_actions'].append('cancel')
        with self.assertRaises(ManifestError) as e:
            Lignd(b, report=False)
        self.assertIn('changed after it was signed', str(e.exception))
        b = self.bundle()
        b['manifest']['body']['allowed_actions'].append('cancel')
        b['manifest']['sha256'] = crypto.hash_policy(b['manifest']['body'])     # re-hash without the private key
        with self.assertRaises(ManifestError) as e:
            Lignd(b, report=False)
        self.assertIn('signature is not valid', str(e.exception))

    def test_a_forger_with_their_own_key_is_caught_only_by_the_pinned_key(self):
        b = self.bundle()
        real = b['signature']['public_key']
        pub, priv = crypto.new_keypair()
        b['manifest']['body']['allowed_actions'] = ['book', 'reschedule', 'cancel']
        b['manifest']['sha256'] = crypto.hash_policy(b['manifest']['body'])
        b['signature'].update(public_key=pub, value=crypto.sign_hash(priv, b['manifest']['sha256']))
        Lignd(b, report=False).close()                    # intact, but signed by someone else: passes without a pinned key
        with self.assertRaises(ManifestError):
            Lignd(b, report=False, trusted_key=real)
        self.lg(trusted_key=real)

    def test_wrong_agent_and_malformed_files(self):
        with self.assertRaises(ManifestError):
            Lignd(self.bundle(), agent_id='someone-else', report=False)
        for bad in ({}, {'lignd_bundle': 99}, {'lignd_bundle': 1}, 'x', None):
            with self.assertRaises(ManifestError):
                Lignd(bad, report=False)
        with self.assertRaises(LigndError):
            Lignd(self.bundle(), mode='loud', report=False)

    def test_from_file_and_no_manifest_yet(self):
        p = Path(self.tmp) / 'a.lignd.json'
        p.write_text(json.dumps(self.bundle()))
        x = Lignd.from_file(p, report=False)
        self.made.append(x)
        self.assertEqual(x.mode, 'shadow')                # the safe default when nothing says otherwise
        with self.assertRaises(ManifestError):
            Lignd.from_file(Path(self.tmp) / 'missing.json')
        self.db.run('DELETE FROM approvals') if False else None
        other = pluginmod.onboard(self.db, self.aid, name='New Co', agent_id='new-agent', timezone=TZ, tools=['book_appointment'], prompt='')
        with self.assertRaises(pluginmod.PluginError):
            pluginmod.bundle(self.db, self.db.one('SELECT * FROM clients WHERE id=?', other['client_id']))


class EngineParityTests(PluginBase):
    def test_the_plugins_engine_is_the_servers_engine_byte_for_byte(self):
        r = subprocess.run([sys.executable, str(ROOT / 'plugin' / 'build_engine.py'), '--check'], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_plugin_and_server_reach_the_same_decision(self):
        said10 = [{'role': 'user', 'text': 'Can I get a cleaning Thursday at 10 AM?'}]
        cases = [('book_appointment', {'startTime': THU_10, 'service': 'cleaning'}, None),
                 ('book_appointment', {'startTime': THU_19}, None),
                 ('book_appointment', {'startTime': '2026-10-28T13:00:00-05:00'}, None),
                 ('book_appointment', {'startTime': THU_10, 'service': 'Root canal'}, None),
                 ('book_appointment', {'startTime': THU_14}, said10),
                 ('book_appointment', {'startTime': THU_10}, said10),
                 ('book_appointment', {'date': '2026-10-29', 'time': '10:00 AM'}, None),
                 ('cancel_appointment', {'appointmentId': 'a1'}, None),
                 ('send_sms', {'message': 'Your cleaning is $69. See you soon.'}, None),
                 ('send_sms', {'message': 'We guarantee you will love it, and we will refund you.'}, None),
                 ('transfer_call', {}, None), ('check_availability', {'date': '2026-10-29'}, None), ('crm_note', {}, None)]
        body = json.loads(self.mv['body'])
        lg = self.lg()
        kinds = set()
        for tool, args, tr in cases:
            want = gate.decide(body, tool, args, call_start=now(), prior=[], tz=TZ, cfg={'unknown_tools': 'allow'},
                               turns=gate._turns_from(tr) if tr else None)
            got = lg.check(tool, args, transcript=tr)
            self.assertEqual(got.status, {'allow': 'allowed', 'block': 'not_done'}[want['decision']], (tool, args))
            self.assertEqual((got.kind, got.reason), (want.get('kind'), '; '.join(want['reasons']) or None), (tool, args))
            kinds.add(got.kind)
        self.assertLessEqual({'rule', 'excluded_service', 'misheard', 'action_not_allowed', 'message_price', 'message_promise'}, kinds)


class CheckTests(PluginBase):
    def test_modes(self):
        self.assertEqual(self.lg().check('book_appointment', {'startTime': THU_19}).status, 'not_done')
        d = self.lg(mode='shadow').check('book_appointment', {'startTime': THU_19})
        self.assertEqual((d.status, d.would_block, d.say_to_caller), ('allowed', True, None))
        self.assertIn('business hours', d.reason)
        seen = []
        d = self.lg(mode='off', on_decision=seen.append).check('book_appointment', {'startTime': THU_19})
        self.assertEqual((d.allowed, seen), (True, []))

    def test_for_agent_tells_the_model_the_action_did_not_happen(self):
        out = self.lg().check('book_appointment', {'startTime': THU_19}).for_agent()
        self.assertEqual(out['status'], 'not_done')
        self.assertIn('Do not tell the caller it was done', out['lignd'])
        self.assertTrue(out['say_to_caller'])

    def test_unknown_tools_setting(self):
        self.assertTrue(self.lg().check('crm_note', {}).allowed)
        d = self.lg(unknown_tools='block').check('crm_note', {})
        self.assertEqual((d.status, d.kind), ('not_done', 'unknown_tool'))

    def test_a_failure_inside_the_check_follows_the_fail_mode(self):
        orig = engine_gate.decide
        engine_gate.decide = lambda *a, **k: 1 / 0
        self.addCleanup(setattr, engine_gate, 'decide', orig)
        d = self.lg().check('book_appointment', {'startTime': THU_10})
        self.assertEqual((d.status, d.kind), ('allowed', 'error'))
        d = self.lg(fail='closed').check('book_appointment', {'startTime': THU_10})
        self.assertEqual((d.status, d.kind), ('not_done', 'error'))
        self.assertTrue(d.say_to_caller)

    def test_mishearing_from_every_transcript_shape(self):
        class Msg:
            def __init__(self, role, text):
                self.role, self.text_content = role, text
        shapes = [[{'role': 'user', 'text': 'Thursday at 10 AM please'}],
                  [{'role': 'user', 'content': [{'type': 'text', 'text': 'Thursday at 10 AM please'}]}],
                  [{'role': 'assistant', 'content': 'How can I help?'}, {'role': 'user', 'content': 'Thursday at 10 AM please'}],
                  'Agent: How can I help?\nUser: Thursday at 10 AM please',
                  [Msg('assistant', 'How can I help?'), Msg('user', 'Thursday at 10 AM please')]]
        for tr in shapes:
            d = self.lg().check('book_appointment', {'startTime': THU_14}, transcript=tr)
            self.assertEqual((d.status, d.kind), ('not_done', 'misheard'), tr)
            self.assertIn('10', d.say_to_caller)
            self.assertTrue(self.lg().check('book_appointment', {'startTime': THU_10}, transcript=tr).allowed, tr)
        d = self.lg().check('book_appointment', {'startTime': THU_14}, transcript=[{'role': 'user', 'text': 'At 10. Actually make it 2 PM Thursday.'}])
        self.assertTrue(d.allowed)                       # the caller's correction is what counts
        d = self.lg().check('book_appointment', {'startTime': THU_14})
        self.assertTrue(d.allowed)
        self.assertIn('No transcript', ' '.join(d.notes))

    def test_text_message_must_match_the_booking_made_on_this_call(self):
        lg = self.lg()
        self.assertTrue(lg.check('book_appointment', {'startTime': THU_10}, call_id='c1').allowed)
        d = lg.check('send_sms', {'message': 'You are booked for 2:00 PM Thursday.'}, call_id='c1')
        self.assertEqual((d.status, d.kind), ('not_done', 'message_mismatch'))
        self.assertTrue(lg.check('send_sms', {'message': 'You are booked for 10:00 AM Thursday.'}, call_id='c1').allowed)
        self.assertTrue(lg.check('send_sms', {'message': 'You are booked for 2:00 PM Thursday.'}, call_id='c2').allowed)   # another call

    def test_repeat_booking_is_only_called_a_duplicate_when_the_first_is_known_to_have_landed(self):
        lg = self.lg()
        a = lg.check('book_appointment', {'startTime': THU_10}, call_id='c1')
        again = lg.check('book_appointment', {'startTime': THU_10}, call_id='c1')
        self.assertTrue(again.allowed)                                   # outcome unknown: never claim "already booked"
        self.assertIn('retry was allowed', ' '.join(again.notes))
        lg.done(a, ok=True)
        d = lg.check('book_appointment', {'startTime': THU_10}, call_id='c1')
        self.assertEqual((d.status, d.kind), ('already_booked', 'duplicate'))
        self.assertEqual(d.for_agent()['status'], 'already_booked')
        b = lg.check('book_appointment', {'startTime': THU_10}, call_id='c9')
        lg.done(b, ok=False)
        self.assertTrue(lg.check('book_appointment', {'startTime': THU_10}, call_id='c9').allowed)       # it failed: retry is right
        self.assertTrue(lg.check('book_appointment', {'startTime': THU_10}).allowed)                     # no call id: nothing linked
        look = self.lg(calendar_lookup=lambda start, args: True)
        look.check('book_appointment', {'startTime': THU_10}, call_id='k')
        self.assertEqual(look.check('book_appointment', {'startTime': THU_10}, call_id='k').status, 'already_booked')

    def test_instructions_carry_the_approved_rules(self):
        text = self.lg().instructions()
        for part in ('cleaning costs $89', 'root canal', 'Only book appointments inside business hours', 'social security'):
            self.assertIn(part, text)

    def test_many_threads_and_call_state_stays_bounded(self):
        lg = self.lg()
        errs = []

        def work(i):
            try:
                for j in range(40):
                    d = lg.check('book_appointment', {'startTime': THU_10 if j % 2 else THU_19}, call_id=f't{i}-{j % 5}')
                    assert d.status == ('allowed' if j % 2 else 'not_done')
            except Exception as e:      # pragma: no cover
                errs.append(e)
        ts = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])
        for i in range(lignd.core.MAX_CALLS + 50):
            lg.check('transfer_call', {})
        self.assertLessEqual(len(lg._calls), lignd.core.MAX_CALLS)

    def test_decision_time(self):
        lg = self.lg()
        tr = [{'role': 'user' if i % 2 else 'assistant', 'text': 'Thursday at 10 AM please' if i % 2 else 'Sure, what time works?'} for i in range(40)]
        t0 = time.perf_counter()
        for _ in range(50):
            lg.check('book_appointment', {'startTime': THU_10}, transcript=tr)
        self.assertLess((time.perf_counter() - t0) / 50, 0.25)


class SpeechTests(PluginBase):
    def test_wrong_price_forbidden_promise_and_forbidden_question(self):
        lg = self.lg()
        c = lg.check_speech('A cleaning is $69 with us.')
        self.assertEqual(c.kind, 'said_price')
        self.assertIn('$89', c.reason)
        self.assertIn('State the approved value', c.instruction)
        self.assertEqual(lg.check_speech('We guarantee you will be pain free.').kind, 'said_promise')
        self.assertEqual(lg.check_speech('Can you give me your social security number?').kind, 'said_ask')
        for fine in ('A cleaning is $89.', 'We never ask for your social security number.', 'See you Thursday!', '', None):
            self.assertIsNone(lg.check_speech(fine), fine)
        self.assertIsNone(self.lg(mode='off').check_speech('A cleaning is $69 with us.'))


# ------------------------------------------------------------------ framework stand-ins
class Ctx:                                  # pipecat LLMContext
    def __init__(self, messages):
        self._m = messages

    def get_messages(self):
        return self._m


@dataclass
class Params:                               # pipecat FunctionCallParams (the fields the plugin reads)
    function_name: str
    tool_call_id: str
    arguments: dict
    llm: object
    context: object
    result_callback: object


class Item:                                 # livekit ChatMessage
    def __init__(self, role, text, interrupted=False):
        self.role, self._t, self.interrupted = role, text, interrupted

    @property
    def text_content(self):
        return self._t


class History:
    def __init__(self, items):
        self.items = items


class Session:                              # livekit AgentSession
    def __init__(self, items=()):
        self.history = History(list(items))
        self.handlers, self.replies = {}, []

    def on(self, event, cb):
        self.handlers[event] = cb

    def generate_reply(self, *, instructions=None):
        self.replies.append(instructions)


class RunContext:                           # livekit RunContext
    def __init__(self, session):
        self.session = session


class Ev:
    def __init__(self, item):
        self.item = item


class PipecatTests(PluginBase):
    def run_tool(self, lg, handler, args, ctx, name='book_appointment'):
        got = []

        async def cb(result, *a, **kw):
            got.append(result)
        asyncio.run(lg.pipecat(handler)(Params(name, 'tc1', args, None, ctx, cb)))
        return got

    def test_allowed_runs_the_handler_and_blocked_answers_for_it(self):
        ran = []

        async def book(params):
            ran.append(dict(params.arguments))
            await params.result_callback({'status': 'booked', 'id': 'apt_1'})
        lg = self.lg()
        ctx = Ctx([{'role': 'system', 'content': 'You are a receptionist.'}, {'role': 'user', 'content': 'Thursday at 10 AM please'}])
        self.assertEqual(self.run_tool(lg, book, {'startTime': THU_10}, ctx), [{'status': 'booked', 'id': 'apt_1'}])
        self.assertEqual(len(ran), 1)
        out = self.run_tool(lg, book, {'startTime': THU_14}, Ctx(ctx.get_messages()))
        self.assertEqual((out[0]['status'], len(ran)), ('not_done', 1))
        self.assertIn('10', out[0]['say_to_caller'])

    def test_retry_after_a_confirmed_booking_is_answered_already_booked(self):
        ran = []

        async def book(params):
            ran.append(1)
            await params.result_callback({'status': 'booked'})
        lg = self.lg(booked=lambda r: isinstance(r, dict) and r.get('status') == 'booked')
        ctx = Ctx([{'role': 'user', 'content': 'Thursday at 10 AM please'}])
        self.run_tool(lg, book, {'startTime': THU_10}, ctx)
        out = self.run_tool(lg, book, {'startTime': THU_10}, ctx)            # same context object = same call
        self.assertEqual((out[0]['status'], len(ran)), ('already_booked', 1))
        other = self.run_tool(lg, book, {'startTime': THU_10}, Ctx(ctx.get_messages()))
        self.assertEqual((other[0]['status'], len(ran)), ('booked', 2))      # another call books normally

    def test_a_handler_that_fails_lets_the_retry_through(self):
        n = []

        async def book(params):
            n.append(1)
            if len(n) == 1:
                raise RuntimeError('calendar timed out')
            await params.result_callback({'status': 'booked'})
        lg = self.lg(booked=lambda r: True)
        ctx = Ctx([])
        with self.assertRaises(RuntimeError):
            self.run_tool(lg, book, {'startTime': THU_10}, ctx)
        self.assertEqual(self.run_tool(lg, book, {'startTime': THU_10}, ctx), [{'status': 'booked'}])

    def test_register_and_watch(self):
        class LLM:
            def __init__(self):
                self.fns = {}

            def register_function(self, name, handler):
                self.fns[name] = handler

        async def h(params):
            await params.result_callback('ok')
        llm, lg = LLM(), self.lg()
        lg.register_pipecat(llm, {'book_appointment': h, 'transfer_call': h})
        self.assertEqual(sorted(llm.fns), ['book_appointment', 'transfer_call'])

        class Agg:
            def event_handler(self, name):
                def deco(f):
                    self.name, self.f = name, f
                    return f
                return deco

        class TurnMsg:
            content = 'A cleaning is $69 with us.'
        agg, flags = Agg(), []
        lg.watch_pipecat(agg, on_flag=flags.append)
        asyncio.run(agg.f(agg, TurnMsg()))
        self.assertEqual((agg.name, [c.kind for c in flags]), ('on_assistant_turn_stopped', ['said_price']))


class LiveKitTests(PluginBase):
    def test_tool_keeps_its_signature_and_reads_the_call_from_the_run_context(self):
        lg = self.lg()
        ran = []

        @lg.tool
        async def book_appointment(context: 'RunContext', start_time: str, service: str = 'cleaning') -> str:
            """Book an appointment."""
            ran.append(start_time)
            return 'booked'
        self.assertEqual(list(inspect.signature(book_appointment).parameters), ['context', 'start_time', 'service'])
        self.assertEqual(typing.get_type_hints(book_appointment)['start_time'], str)       # what LiveKit's function_tool reads
        self.assertEqual((book_appointment.__name__, book_appointment.__doc__), ('book_appointment', 'Book an appointment.'))
        s = Session([Item('assistant', 'How can I help?'), Item('user', 'Thursday at 10 AM please')])
        self.assertEqual(asyncio.run(book_appointment(RunContext(s), THU_10)), 'booked')
        out = json.loads(asyncio.run(book_appointment(RunContext(s), start_time=THU_14)))
        self.assertEqual((out['status'], ran), ('not_done', [THU_10]))

    def test_methods_and_sync_tools(self):
        lg = self.lg(booked=lambda r: r == 'booked')

        class Agent:
            @lg.tool(name='book_appointment')
            def book(self, context: RunContext, start_time: str):
                return 'booked'
        a, s = Agent(), Session()
        self.assertEqual(a.book(RunContext(s), THU_10), 'booked')
        self.assertEqual(json.loads(a.book(RunContext(s), THU_10))['status'], 'already_booked')
        self.assertEqual(json.loads(a.book(RunContext(Session()), THU_19))['status'], 'not_done')

    def test_watch_corrects_at_most_twice_and_only_in_enforce_mode(self):
        lg, s = self.lg(), Session()
        lg.watch_livekit(s)
        on = s.handlers['conversation_item_added']
        on(Ev(Item('user', 'A cleaning is $69, right?')))
        self.assertEqual(s.replies, [])
        for _ in range(4):
            on(Ev(Item('assistant', 'A cleaning is $69 with us.')))
        self.assertEqual(len(s.replies), 2)
        self.assertIn('$89', s.replies[0])
        quiet, s2 = self.lg(mode='shadow'), Session()
        flags = []
        quiet.watch_livekit(s2, on_flag=flags.append)
        s2.handlers['conversation_item_added'](Ev(Item('assistant', 'A cleaning is $69 with us.')))
        self.assertEqual((s2.replies, len(flags)), ([], 1))


# ------------------------------------------------------------------ the server side
class ServerTests(PluginBase):
    def item(self, **kw):
        base = {'id': 'd1', 'call_id': 'c1', 'tool': 'book_appointment', 'capability': 'book', 'args': {'startTime': THU_19, 'note': 'my card is 4111 1111 1111 1111'},
                'decision': 'block', 'kind': 'rule', 'reasons': ['Requested outside approved business hours'], 'enforced': 'block',
                'mode': 'enforce', 'manifest_sha256': self.mv['sha256'], 'framework': 'pipecat'}
        return {**base, **kw}

    def rows(self):
        return self.db.all("SELECT * FROM gate_decisions WHERE platform='plugin' ORDER BY id")

    def test_record_is_idempotent_and_only_accepts_this_clients_manifests(self):
        p = {'agent_id': 'agent_1', 'plugin_version': '0.1.0', 'decisions': [
            self.item(), self.item(id='d2', decision='allow', kind=None, reasons=[], enforced='allow'),
            self.item(id='d3', manifest_sha256='0' * 64), self.item(id='d4', decision='maybe'), {'no': 'id'},
            self.item(id='d5', tool='(speech)', capability='speech', decision='flag', kind='said_price', args={}, said='A cleaning is $69.')]}
        self.assertEqual(pluginmod.record(self.db, self.agency, p), {'stored': 3, 'duplicates': 0, 'rejected': 3})
        self.assertEqual(pluginmod.record(self.db, self.agency, p), {'stored': 0, 'duplicates': 3, 'rejected': 3})
        rows = self.rows()
        self.assertEqual([r['call_ref'] for r in rows], ['plugin:c1'] * 3)
        self.assertEqual(rows[0]['manifest_version_id'], self.mv['id'])
        self.assertNotIn('4111', rows[0]['args'])                          # card numbers are removed before storing
        s = gate.summary(self.db, self.cid)
        self.assertEqual((s['checked'], s['blocked'], s['allowed'], s['flagged']), (2, 1, 1, 1))
        with self.assertRaises(pluginmod.PluginError):
            pluginmod.record(self.db, self.agency, {'agent_id': 'nobody', 'decisions': []})
        with self.assertRaises(pluginmod.PluginError):
            pluginmod.record(self.db, self.agency, {'agent_id': 'agent_1', 'decisions': [self.item()] * 201})

    def test_tool_lists_in_every_common_shape(self):
        openai = [{'type': 'function', 'function': {'name': 'book_appointment', 'description': 'd', 'parameters': {'type': 'object', 'properties': {'start': {}}}}}]
        flat = [{'name': 'cancel_appointment', 'description': 'd', 'parameters': {}}]
        gemini = [{'function_declarations': [{'name': 'reschedule_appointment'}, {'name': 'transfer_call'}]}]
        anthropic = [{'name': 'send_sms', 'input_schema': {'type': 'object', 'properties': {'message': {}}}}]
        pipecat = {'standard_tools': [{'name': 'check_availability', 'properties': {'date': {}}, 'required': ['date']}]}
        names = [t['name'] for src in (openai, flat, gemini, anthropic, pipecat, json.dumps(['end_call'])) for t in pluginmod.read_tools(src)]
        self.assertEqual(names, ['book_appointment', 'cancel_appointment', 'reschedule_appointment', 'transfer_call', 'send_sms', 'check_availability', 'end_call'])
        self.assertEqual(pluginmod.read_tools(pipecat)[0]['parameters']['required'], ['date'])
        for bad in ([], {}, [{'description': 'no name'}]):
            with self.assertRaises(pluginmod.PluginError):
                pluginmod.read_tools(bad)

    def test_onboard_drafts_from_tools_and_prompt_then_export_after_approval(self):
        tools = [{'type': 'function', 'function': {'name': n}} for n in ('book_appointment', 'cancel_appointment', 'transfer_call', 'crm_note')]
        r = pluginmod.onboard(self.db, self.aid, name='Acme Dental', agent_id='acme-frontdesk', timezone=TZ, tools=tools,
                              prompt='We are open 9am to 6pm. We text a confirmation after booking.')
        self.assertEqual(r['policy']['allowed_actions'], ['book', 'cancel'])
        self.assertEqual(r['policy']['business_hours']['mon'], ['09:00', '18:00'])
        self.assertIn('crm_note', ' '.join(r['notes']))
        with self.assertRaises(pluginmod.PluginError):
            pluginmod.onboard(self.db, self.aid, name='Again', agent_id='acme-frontdesk', timezone=TZ, tools=tools, prompt='')
        manifest.approve(self.db, r['draft_id'], approver='Dr Lee', role='client', method='link')
        out = Path(self.tmp) / 'acme.lignd.json'
        os.environ['DATABASE_URL'] = ''
        slug = self.agency['slug']
        self.assertEqual(pluginmod.main(['export', '--agency', slug, '--agent-id', 'acme-frontdesk', '--out', str(out)]), 0)
        x = Lignd.from_file(out, mode='enforce', report=False)
        self.made.append(x)
        self.assertEqual(x.agent_id, 'acme-frontdesk')
        self.assertTrue(x.check('cancel_appointment', {'id': 'a'}).allowed)
        self.assertEqual(x.check('reschedule_appointment', {'id': 'a'}).kind, 'action_not_allowed')
        self.assertEqual(pluginmod.main(['export', '--agency', slug, '--agent-id', 'nope', '--out', str(out)]), 1)


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


class LiveServer:
    """The real plugin routes on a real socket, so the plugin's own HTTP client is what gets tested."""
    def __init__(self):
        import uvicorn
        from starlette.applications import Starlette
        from starlette.routing import Route
        from app import web
        app = Starlette(routes=[Route('/plugin/manifest/{key:str}', web.plugin_manifest),
                                Route('/plugin/report/{key:str}', web.plugin_report, methods=['POST'])])
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=self.port, log_level='error'))
        self.t = threading.Thread(target=self.server.run, daemon=True)
        self.t.start()
        for _ in range(200):
            if self.server.started:
                break
            time.sleep(0.02)

    def stop(self):
        self.server.should_exit = True
        self.t.join(5)


class ConnectTests(PluginBase):
    def setUp(self):
        super().setUp()
        if os.environ.get('LIGND_TEST_PG'):
            self.skipTest('socket test uses the SQLite test database')
        self.srv = LiveServer()
        self.addCleanup(self.srv.stop)
        self.url = f"http://127.0.0.1:{self.srv.port}/plugin/manifest/{self.agency['webhook_key']}"
        self.cache = str(Path(self.tmp) / 'cache.lignd.json')

    def connect(self, **kw):
        kw.setdefault('mode', 'enforce')
        kw.setdefault('refresh_s', 0)
        x = Lignd.connect(self.url, agent_id='agent_1', secret=SECRET, **kw)
        self.made.append(x)
        return x

    def test_download_check_report_end_to_end(self):
        lg = self.connect(cache=self.cache)
        self.assertEqual((lg.source, lg.sha256), ('server', self.mv['sha256']))
        self.assertTrue(Path(self.cache).exists())
        lg.check('book_appointment', {'startTime': THU_19}, call_id='c1')
        lg.check('book_appointment', {'startTime': THU_10}, call_id='c1')
        lg.check_speech('A cleaning is $69 with us.', call_id='c1')
        self.assertTrue(lg.flush(5))
        rows = self.db.all("SELECT * FROM gate_decisions WHERE platform='plugin' ORDER BY id")
        self.assertEqual([(r['decision'], r['kind']) for r in rows], [('block', 'rule'), ('allow', None), ('flag', 'said_price')])
        self.assertEqual({r['call_ref'] for r in rows}, {'plugin:c1'})
        self.assertEqual(lg.reporter.sent, 3)

    def test_wrong_secret_unknown_agent_and_etag(self):
        from lignd.report import fetch_bundle
        with self.assertRaises(LigndError):
            Lignd.connect(self.url, agent_id='agent_1', secret='wrong')
        with self.assertRaises(LigndError):
            Lignd.connect(self.url, agent_id='nobody', secret=SECRET)
        with self.assertRaises(LigndError):
            Lignd.connect(self.url, agent_id='agent_1', secret=None)
        b, etag = fetch_bundle(self.url, SECRET, 'agent_1')
        self.assertEqual(fetch_bundle(self.url, SECRET, 'agent_1', etag=etag), (None, etag))

    def test_server_down_at_startup_uses_the_cache_or_refuses_to_start(self):
        self.connect(cache=self.cache)
        dead = f"http://127.0.0.1:{free_port()}/plugin/manifest/{self.agency['webhook_key']}"
        x = Lignd.connect(dead, agent_id='agent_1', secret=SECRET, cache=self.cache, refresh_s=0, mode='enforce', timeout=1)
        self.made.append(x)
        self.assertEqual(x.source, 'cache')
        self.assertEqual(x.check('book_appointment', {'startTime': THU_19}).status, 'not_done')
        x.flush(0.2)                                                    # unreachable: queued, never raised into the app
        self.assertEqual(x.reporter.sent, 0)
        with self.assertRaises(LigndError):
            Lignd.connect(dead, agent_id='agent_1', secret=SECRET, timeout=1)

    def test_a_new_manifest_is_picked_up_and_calls_in_progress_keep_the_old_one(self):
        lg = self.connect(cache=self.cache)
        self.assertEqual(lg.check('cancel_appointment', {'id': 'a'}, call_id='old').status, 'not_done')
        p2 = copy.deepcopy(POLICY)
        p2['allowed_actions'] = ['book', 'reschedule', 'cancel']
        v2 = self.approve(p2)
        self.tick()
        from lignd.report import fetch_bundle
        lg._adopt(fetch_bundle(self.url, SECRET, 'agent_1')[0])
        self.assertEqual((lg.version, lg.sha256), (2, v2['sha256']))
        self.assertTrue(lg.check('cancel_appointment', {'id': 'a'}, call_id='new').allowed)
        self.assertEqual(lg.check('cancel_appointment', {'id': 'a'}, call_id='old').status, 'not_done')
        forged = self.bundle()
        pub, priv = crypto.new_keypair()
        forged['signature'].update(public_key=pub, value=crypto.sign_hash(priv, forged['manifest']['sha256']))
        with self.assertRaises(ManifestError):                          # an update must come from the key already trusted
            lg._adopt(forged)

    def test_background_refresh(self):
        lg = self.connect(refresh_s=0)
        etag = None
        t = threading.Thread(target=lg._refresh_loop, args=(self.url, SECRET, None, 0.05, 2, etag), daemon=True)
        t.start()
        p2 = copy.deepcopy(POLICY)
        p2['allowed_actions'] = ['book', 'cancel']
        self.approve(p2)
        self.tick()
        for _ in range(100):
            if lg.version == 2:
                break
            time.sleep(0.05)
        self.assertEqual(lg.version, 2)

    def test_reports_survive_an_outage(self):
        import lignd.report as rep
        calls, real = [], rep._request

        def flaky(url, **kw):
            calls.append(1)
            if len(calls) < 3:
                raise OSError('down')
            return real(url, **kw)
        lg = self.connect()
        rep._request = flaky
        self.addCleanup(setattr, rep, '_request', real)
        lg.reporter._stop.wait = lambda s: False                        # do not sleep through the backoff in a test
        lg.check('book_appointment', {'startTime': THU_19}, call_id='c1')
        self.assertTrue(lg.flush(5))
        self.assertEqual((lg.reporter.sent, lg.reporter.dropped, len(calls)), (1, 0, 3))
        self.assertEqual(self.db.val("SELECT COUNT(*) FROM gate_decisions WHERE platform='plugin'"), 1)


class LocalLogAndCliTests(PluginBase):
    def test_local_log_and_callback(self):
        log, seen = Path(self.tmp) / 'decisions.jsonl', []
        lg = self.lg(log_path=str(log), on_decision=seen.append, report_args=False)
        lg.check('book_appointment', {'startTime': THU_19, 'phone': '+15550001111'}, call_id='c1')
        line = json.loads(log.read_text().strip())
        self.assertEqual((line['decision'], line['args'], line['manifest_sha256']), ('block', {}, self.mv['sha256']))
        self.assertEqual(seen[0]['id'], line['id'])

    def test_command_line(self):
        f = Path(self.tmp) / 'a.lignd.json'
        f.write_text(json.dumps(self.bundle()))
        env = dict(os.environ, PYTHONPATH=str(ROOT / 'plugin'))
        run = lambda *a: subprocess.run([sys.executable, '-m', 'lignd.cli', *a], capture_output=True, text=True, env=env, cwd=self.tmp)
        r = run('verify', str(f))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Manifest v1 for agent agent_1', r.stdout)
        r = run('check', str(f), 'cancel_appointment', '{}')
        self.assertEqual((r.returncode, json.loads(r.stdout)['kind']), (3, 'action_not_allowed'))
        self.assertIn('cleaning costs $89', run('instructions', str(f)).stdout)
        b = self.bundle()
        b['manifest']['body']['allowed_actions'] = []
        f.write_text(json.dumps(b))
        r = run('verify', str(f))
        self.assertEqual(r.returncode, 1)
        self.assertIn('NOT VALID', r.stderr)

    def test_the_plugin_imports_nothing_from_the_server(self):
        code = ("import sys; import lignd; from lignd._engine import gate, extract; "
                "bad=[m for m in sys.modules if m=='app' or m.startswith('app.')]; print(bad); sys.exit(1 if bad else 0)")
        r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, cwd=self.tmp, env=dict(os.environ, PYTHONPATH=str(ROOT / 'plugin')))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == '__main__':
    unittest.main()


class SettingsReachThePluginTests(PluginBase):
    """The server dials these per client. If they stopped at the bundle, a decision made inside a customer's
    agent and one made by the hosted gate would differ for the same client, which is the one thing the
    byte-for-byte engine copy exists to prevent."""
    def set_gate(self, **kw):
        self.db.update('clients', {'id': self.cid}, gate_config=dumps(gate.validate_config(dict(mode='enforce', **kw))))

    def test_the_bundle_carries_every_setting_the_gate_has(self):
        self.set_gate(mishearing='flag_only', id_provenance='enforce', verify_write='on')
        s = self.bundle()['settings']
        self.assertEqual((s['mishearing'], s['id_provenance'], s['verify_write']), ('flag_only', 'enforce', 'on'))
        lg = self.lg()
        self.assertEqual((lg.mishearing, lg.id_provenance, lg.verify_write), ('flag_only', 'enforce', 'on'))

    def test_mishearing_flag_only_lets_the_call_through_in_the_plugin_too(self):
        turns = [{'role': 'user', 'text': 'Thursday at 10 AM please'}]
        self.set_gate(mishearing='enforce')
        self.assertEqual(self.lg().check('book_appointment', {'startTime': THU_14}, transcript=turns).status, 'not_done')
        self.set_gate(mishearing='flag_only')
        d = self.lg().check('book_appointment', {'startTime': THU_14}, transcript=turns)
        self.assertTrue(d.allowed)
        self.set_gate(mishearing='off')
        self.assertTrue(self.lg().check('book_appointment', {'startTime': THU_14}, transcript=turns).allowed)

    def test_an_explicit_argument_still_beats_the_bundle(self):
        self.set_gate(mishearing='flag_only')
        self.assertEqual(self.lg(mishearing='enforce').mishearing, 'enforce')
        with self.assertRaises(LigndError):
            self.lg(mishearing='sometimes')

    def test_ids_a_tool_returned_are_what_a_later_write_is_checked_against(self):
        self.set_gate(id_provenance='enforce')
        lg = self.lg()
        # nothing has been looked up yet: the id is not checked, so a correct booking is never stopped
        self.assertTrue(lg.check('book_appointment', {'startTime': THU_10, 'contactId': 'c_unknown_1'}, call_id='k1').allowed)
        # a lookup returns a contact, and the write that cites it goes through
        d = lg.check('find_contact', {'phone': '+15551112222'}, call_id='k2')
        lg.done(d, result={'contacts': [{'contactId': 'c_real_7788'}]})
        self.assertTrue(lg.check('book_appointment', {'startTime': THU_10, 'contactId': 'c_real_7788'}, call_id='k2').allowed)
        # an id nothing returned on this call is held
        held = lg.check('book_appointment', {'startTime': THU_10, 'contactId': 'c_made_up_99'}, call_id='k2')
        self.assertEqual((held.status, held.kind), ('not_done', 'unverified_id'))
        # ids the agent already held count once declared
        lg.saw_ids(['c_prelookup_5'], call_id='k3')
        self.assertTrue(lg.check('book_appointment', {'startTime': THU_10, 'contactId': 'c_prelookup_5'}, call_id='k3').allowed)

    def test_a_write_the_records_do_not_show_comes_back_unconfirmed(self):
        self.set_gate(verify_write='on')
        lg = self.lg(calendar_lookup=lambda start, args: False)
        d = lg.check('book_appointment', {'startTime': THU_10}, call_id='k1')
        self.assertTrue(d.allowed)
        lg.done(d, result={'status': 'booked'})
        self.assertTrue(d.unconfirmed)
        out = d.unconfirmed_for_agent()
        self.assertEqual(out['status'], 'unconfirmed')
        self.assertIn('not tell the caller', out['lignd'])
        # found in the records, or the setting off: nothing is rewritten
        lg2 = self.lg(calendar_lookup=lambda start, args: True)
        d2 = lg2.check('book_appointment', {'startTime': THU_10}, call_id='k2')
        lg2.done(d2, result={'status': 'booked'})
        self.assertFalse(d2.unconfirmed)
        self.set_gate(verify_write='off')
        lg3 = self.lg(calendar_lookup=lambda start, args: False)
        d3 = lg3.check('book_appointment', {'startTime': THU_10}, call_id='k3')
        lg3.done(d3, result={'status': 'booked'})
        self.assertFalse(d3.unconfirmed)

    def test_a_read_tool_in_the_manifest_is_not_checked_by_the_plugin_either(self):
        pol = copy.deepcopy(POLICY)
        pol['tools'] = {'check_availability': {'access': 'read'},
                        'book_appointment': {'access': 'write', 'blocked_replies': {'rule': 'Only during opening hours.'}}}
        self.tick()
        self.approve(pol)
        lg = self.lg()
        self.assertTrue(lg.check('check_availability', {'startTime': THU_19}).allowed)
        d = lg.check('book_appointment', {'startTime': THU_19})
        self.assertEqual(d.status, 'not_done')
        self.assertEqual(d.say_to_caller, 'Only during opening hours.')
