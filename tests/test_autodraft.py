"""Zero-paste onboarding: read the agent and the calendars from the connected accounts, then draft."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_lignd import Base  # noqa: E402
from app import autodraft, manifest  # noqa: E402
from app.db import dumps, loads  # noqa: E402
from app.integrations import retell as retellmod  # noqa: E402


class FlowAPI(retellmod.RetellAPI):
    """A Retell account whose agent is a conversation flow, not a retell-llm."""
    def __init__(self, pages):
        self.pages = pages

    def _get(self, path):
        for k, v in self.pages.items():
            if path.startswith(k):
                return v
        raise AssertionError(f'unexpected Retell call: {path}')


class ConversationFlowTests(unittest.TestCase):
    def api(self):
        return FlowAPI({
            '/get-agent/agent_1': {'version': 3, 'agent_name': 'Front desk',
                                   'response_engine': {'type': 'conversation-flow', 'conversation_flow_id': 'flow_9'}},
            '/get-conversation-flow/flow_9': {
                'global_prompt': 'You are the front desk at Bright Smile.',
                'tools': [{'name': 'book_appointment', 'type': 'custom', 'parameters': {'properties': {'startTime': {}}}}],
                'nodes': [{'instruction': {'text': 'Offer the next free slot.'},
                           'tools': [{'name': 'check_availability', 'type': 'custom'}]},
                          {'instruction': 'Transfer anyone who asks for a person.',
                           'tools': [{'name': 'transfer_call', 'type': 'transfer_call'}]}],
                'mcps': [{'tools': [{'name': 'lookup_patient', 'input_schema': {'properties': {'phone': {}}}}]}]},
        })

    def test_a_flow_agent_yields_its_prompt_and_every_tool(self):
        snap = self.api().agent_snapshot('agent_1')
        self.assertEqual(snap['version'], '3')
        self.assertIn('front desk at Bright Smile', snap['prompt'])
        self.assertIn('Offer the next free slot', snap['prompt'])
        self.assertIn('Transfer anyone', snap['prompt'])          # a node whose instruction is a bare string
        names = sorted(t['name'] for t in snap['tools'])
        self.assertEqual(names, ['book_appointment', 'check_availability', 'lookup_patient', 'transfer_call'])
        self.assertIn('mcp', [t['type'] for t in snap['tools']])  # tools reached over MCP count too

    def test_the_draft_marks_read_tools_read_and_write_tools_write(self):
        pol, notes = manifest.auto_draft({'name': 'x', 'record_system': 'highlevel'}, self.api().agent_snapshot('agent_1'))
        self.assertEqual(pol['tools']['check_availability']['access'], 'read')
        self.assertEqual(pol['tools']['book_appointment']['access'], 'write')
        self.assertEqual(pol['tools']['lookup_patient']['access'], 'read')
        self.assertIn('book', pol['allowed_actions'])


class CalendarRulesTests(Base):
    def test_opening_hours_come_from_the_calendar_not_the_prompt(self):
        snap = {'prompt': 'We are open 9am to 4pm.', 'tools': [{'name': 'book_appointment', 'type': 'custom'}],
                'business_hours': {'mon': ['07:30', '18:00'], 'tue': ['08:00', '17:00'], 'wed': None,
                                   'thu': None, 'fri': None, 'sat': None, 'sun': None},
                'services': ['Cleaning', 'Whitening']}
        pol, notes = manifest.auto_draft(manifest.client_ctx(self.db, self.cid), snap)
        self.assertEqual(pol['business_hours']['mon'], ['07:30', '18:00'])
        self.assertIsNone(pol['business_hours']['wed'])
        self.assertTrue(any('from the calendar in HighLevel' in n for n in notes))
        self.assertTrue(any('Cleaning' in n for n in notes))

    def test_the_prompt_is_the_fallback_when_no_calendar_has_hours(self):
        snap = {'prompt': 'We are open 9am to 4pm.', 'tools': [], 'business_hours': None, 'services': []}
        pol, notes = manifest.auto_draft(manifest.client_ctx(self.db, self.cid), snap)
        self.assertEqual(pol['business_hours']['mon'], ['09:00', '16:00'])
        self.assertTrue(any('read from prompt' in n for n in notes))

    def test_a_sandbox_client_can_be_drafted_without_a_platform_round_trip(self):
        out = autodraft.draft_from_connections(self.db, self.db.one('SELECT * FROM clients WHERE id=?', self.cid), by='Ann')
        d = self.db.one('SELECT * FROM manifest_drafts WHERE id=?', out['draft_id'])
        self.assertEqual(d['state'], 'draft')
        self.assertEqual(d['source'], 'auto-draft from connected accounts')
        self.assertIn('tools', loads(d['policy']))
        self.assertTrue(out['notes'])
        # nothing is active until someone approves it
        self.assertIsNone(manifest.latest(self.db, self.cid))

    def test_a_platform_that_cannot_be_reached_still_leaves_a_draft(self):
        self.db.update('clients', {'id': self.cid}, is_sandbox=0)
        client = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        with mock.patch.object(retellmod.RetellAPI, 'agent_snapshot', side_effect=ConnectionError('offline')) as read:
            out = autodraft.draft_from_connections(self.db, client, by='Ann')
        read.assert_called_once_with(client['retell_agent_id'])
        self.assertTrue(any('Could not read the agent' in n for n in out['notes']), out['notes'])
        self.assertTrue(self.db.one('SELECT * FROM manifest_drafts WHERE id=?', out['draft_id']))

    def test_with_no_agent_and_no_stored_snapshot_it_says_so_instead_of_guessing(self):
        self.db.update('clients', {'id': self.cid}, is_sandbox=0, agent_snapshot=None)
        with mock.patch.object(retellmod.RetellAPI, 'agent_snapshot', side_effect=ConnectionError('offline')), \
                self.assertRaisesRegex(autodraft.DraftError, 'nothing is stored.*offline'):
            autodraft.draft_from_connections(self.db, self.db.one('SELECT * FROM clients WHERE id=?', self.cid), by='Ann')


class HighLevelHourParsingTests(unittest.TestCase):
    def crm(self, pages):
        from app.integrations.highlevel import HighLevelCRM
        c = HighLevelCRM.__new__(HighLevelCRM)
        c.token, c.location_id, c.tz = 't', 'loc1', 'America/Chicago'
        def get(path, family, params=None):      # longest prefix wins, so /calendars/a beats /calendars/
            best = max((k for k in pages if path.startswith(k)), key=len, default=None)
            return pages.get(best)
        c._get = get
        return c

    def test_days_are_mapped_from_highlevels_sunday_first_numbering(self):
        crm = self.crm({'/calendars/cal_a': {'calendar': {
            'name': 'Cleaning', 'slotDuration': 30,
            'openHours': [{'daysOfTheWeek': [1, 2], 'hours': [{'openHour': 8, 'openMinute': 0,
                                                               'closeHour': 17, 'closeMinute': 30}]},
                          {'daysOfTheWeek': [0], 'hours': [{'openHour': 10, 'closeHour': 14}]}]}}})
        r = crm.calendar_rules(['cal_a'])
        self.assertEqual(r['business_hours']['mon'], ['08:00', '17:30'])
        self.assertEqual(r['business_hours']['tue'], ['08:00', '17:30'])
        self.assertEqual(r['business_hours']['sun'], ['10:00', '14:00'])
        self.assertIsNone(r['business_hours']['sat'])
        self.assertEqual(r['services'], ['Cleaning'])

    def test_several_calendars_keep_their_own_hours_and_no_widest_window(self):
        # v2: v1 merged these into mon 07:00-18:00, which let a 07:30 booking on calendar A (9-4) pass
        crm = self.crm({'/calendars/': {'calendars': [{'id': 'a'}, {'id': 'b'}]},
                        '/calendars/a': {'calendar': {'name': 'A', 'openHours': [
                            {'daysOfTheWeek': [1], 'hours': [{'openHour': 9, 'closeHour': 16}]}]}},
                        '/calendars/b': {'calendar': {'name': 'B', 'openHours': [
                            {'daysOfTheWeek': [1], 'hours': [{'openHour': 7, 'closeHour': 18}]}]}}})
        r = crm.calendar_rules()
        self.assertIsNone(r['business_hours'])
        self.assertTrue(r['calendars_differ'])
        self.assertEqual(r['calendar_hours']['a']['mon'], ['09:00', '16:00'])
        self.assertEqual(r['calendar_hours']['b']['mon'], ['07:00', '18:00'])
        self.assertEqual(r['services'], ['A', 'B'])

    def test_calendars_that_agree_still_give_business_hours(self):
        same = {'openHours': [{'daysOfTheWeek': [1], 'hours': [{'openHour': 9, 'closeHour': 17}]}]}
        crm = self.crm({'/calendars/': {'calendars': [{'id': 'a'}, {'id': 'b'}]},
                        '/calendars/a': {'calendar': {'name': 'A', **same}}, '/calendars/b': {'calendar': {'name': 'B', **same}}})
        r = crm.calendar_rules()
        self.assertEqual(r['business_hours']['mon'], ['09:00', '17:00'])
        self.assertFalse(r['calendars_differ'])

    def test_a_booking_is_judged_against_its_own_calendars_hours(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from app import checks
        body = {'timezone': 'America/Chicago', 'business_hours': {d: None for d in ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')},
                'calendar_hours': {'a': {'mon': ['09:00', '16:00']}, 'b': {'mon': ['07:00', '18:00']}},
                'booking_rules': {'within_business_hours': True}}
        at = datetime(2026, 11, 16, 7, 30, tzinfo=ZoneInfo('America/Chicago'))     # a Monday, 07:30
        self.assertIs(checks.hours_verdict(body, at, 'a'), False)
        self.assertIs(checks.hours_verdict(body, at, 'b'), True)
        self.assertIsNone(checks.hours_verdict(body, at, None))              # unknown calendar: not judged
        self.assertEqual(len(checks.booking_rule_checks(body, at, None, [], calendar_id='a')), 1)
        self.assertEqual(checks.booking_rule_checks(body, at, None, [], calendar_id=None), [])

    def test_a_calendar_with_no_hours_set_returns_none_rather_than_inventing_any(self):
        crm = self.crm({'/calendars/cal_a': {'calendar': {'name': 'Cleaning'}}})
        r = crm.calendar_rules(['cal_a'])
        self.assertIsNone(r['business_hours'])
        self.assertEqual(r['services'], ['Cleaning'])


if __name__ == '__main__':
    unittest.main()
