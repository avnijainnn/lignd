"""Agency dashboard, Lignd staff console, and network benchmarks (k-anonymous by agency).

    python -m unittest tests.test_dashboards -v
"""
import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('LIGND_SECRET_KEY', 'test-secret')
os.environ['LIGND_DEMO_MODE'] = 'false'

from app import accounts, dashboards  # noqa: E402
from app.db import iso, now  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lignd import TZ, Base  # noqa: E402


class DashboardBase(Base):
    def add_agency_with_rate(self, name, kept, broken, vertical='dental', sandbox=False):
        aid = accounts.create_agency(self.db, name, f'{name.lower().replace(" ", "")}@x.com', 'Owner', 'password-123', sandbox=sandbox)
        cid = accounts.create_client(self.db, aid, name=f'{name} client', retell_agent_id=f'ag_{aid}', timezone=TZ, vertical=vertical)
        t = iso(now() - timedelta(days=2))
        for i in range(kept + broken):
            call = self.db.insert('calls', agency_id=aid, client_id=cid, retell_call_id=f'{aid}_{i}', provider='retell',
                                  agent_id=f'ag_{aid}', agent_version='1', started_at=t, ended_at=t, transcript='', turns='[]',
                                  tool_calls='[]', meta='{}', source='retell', received_at=t)
            self.db.insert('findings', agency_id=aid, client_id=cid, call_id=call, type='booking', severity='high',
                           state='verified' if i < kept else 'contradicted', reason='r', created_at=t, updated_at=t)
        return aid, cid


class BenchmarkTests(DashboardBase):
    def test_nothing_is_published_below_the_agency_threshold(self):
        for i in range(4):
            self.add_agency_with_rate(f'Agency {i}', 18, 2)
        b = dashboards.benchmarks(self.db, 30)
        self.assertFalse(b['verticals']['dental']['published'])
        self.assertIsNone(b['verticals']['dental']['quartiles'])
        self.assertIsNone(b['all'])

    def test_a_median_is_published_with_enough_agencies(self):
        rates = [(19, 1), (18, 2), (17, 3), (16, 4), (10, 10)]
        for i, (k, b) in enumerate(rates):
            self.add_agency_with_rate(f'Agency {i}', k, b)
        q = dashboards.benchmarks(self.db, 30)['verticals']['dental']['quartiles']
        self.assertEqual(q['median'], 85.0)                       # 95, 90, 85, 80, 50 -> 85
        self.assertEqual(q['n'], 5)

    def test_a_client_with_few_checks_does_not_count(self):
        for i in range(5):
            self.add_agency_with_rate(f'Agency {i}', 4, 1)          # 5 checks each, under the 10 minimum
        self.assertEqual(dashboards.benchmarks(self.db, 30)['verticals'], {})

    def test_sandbox_agencies_never_count_toward_what_agencies_see(self):
        for i in range(5):
            self.add_agency_with_rate(f'Sandbox {i}', 18, 2, sandbox=True)
        self.assertEqual(dashboards.benchmarks(self.db, 30)['verticals'], {})
        self.assertIn('dental', dashboards.benchmarks(self.db, 30, include_sandbox=True)['verticals'])


class AgencyDashboardTests(DashboardBase):
    def test_the_dashboard_only_shows_this_agencys_locations(self):
        mine, _ = self.add_agency_with_rate('Mine', 9, 1)
        other, _ = self.add_agency_with_rate('Other', 5, 5)
        d = dashboards.agency_dashboard(self.db, mine, 30)
        self.assertEqual({c['client']['agency_id'] for c in d['compare']}, {mine})
        self.assertEqual(d['rollup']['totals']['promises_kept'], {'num': 9, 'den': 10})
        self.assertEqual(sum(x['calls'] for x in d['series']), 10)

    def test_another_agencys_rate_never_appears_as_a_benchmark(self):
        mine, _ = self.add_agency_with_rate('Mine', 10, 0)
        self.add_agency_with_rate('Other', 5, 5)
        d = dashboards.agency_dashboard(self.db, mine, 30)
        self.assertTrue(all(not c['published'] and c['median'] is None for c in d['compare']))

    def test_chart_draws_every_day(self):
        mine, _ = self.add_agency_with_rate('Mine', 9, 1)
        svg = dashboards.chart_svg(dashboards.daily_series(self.db, 14, agency_id=mine))
        self.assertTrue(svg.startswith('<svg'))
        self.assertEqual(svg.count('<rect'), 14)


class StaffConsoleTests(DashboardBase):
    def test_staff_console_sees_every_agency_and_flags_risk(self):
        a, _ = self.add_agency_with_rate('Busy', 9, 1)
        quiet = accounts.create_agency(self.db, 'Quiet', 'q@x.com', 'Q', 'password-123')
        accounts.create_client(self.db, quiet, name='Q client', retell_agent_id='ag_q', timezone=TZ)
        o = dashboards.staff_console(self.db, 30)
        names = [x['agency']['name'] for x in o['agencies']]
        self.assertIn('Busy', names)
        self.assertIn('Quiet', names)
        q = next(x for x in o['agencies'] if x['agency']['name'] == 'Quiet')
        self.assertIn('no calls this week', q['risk'])
        self.assertEqual(names[0], 'Quiet')                          # needs attention first

    def test_staff_and_agency_views_report_the_same_kept_rate(self):
        a, cid = self.add_agency_with_rate('Same', 8, 2)
        t = iso(now() - timedelta(days=1))
        trial = self.db.insert('calls', agency_id=a, client_id=cid, retell_call_id='trial_1', provider='retell', agent_id='x',
                               agent_version='1', started_at=t, ended_at=t, transcript='', turns='[]', tool_calls='[]',
                               meta='{}', source='trial', received_at=t)
        self.db.insert('findings', agency_id=a, client_id=cid, call_id=trial, type='booking', severity='high',
                       state='contradicted', reason='r', created_at=t, updated_at=t)        # trial calls never count
        row = next(x for x in dashboards.staff_console(self.db, 30)['agencies'] if x['agency']['id'] == a)
        mine = dashboards.agency_dashboard(self.db, a, 30)['rollup']['totals']['promises_kept']
        self.assertEqual((row['checks'], row['kept_rate']), (mine['den'], 80.0))

    def test_only_explicitly_granted_operators_are_staff(self):
        self.assertTrue(dashboards.is_staff({'staff_enabled': 1, 'is_sandbox': 0}))
        self.assertFalse(dashboards.is_staff({'email': 'ops@lignd.com'}))
        self.assertFalse(dashboards.is_staff({'staff_enabled': 1, 'is_sandbox': 1}))
        self.assertFalse(dashboards.is_staff(None))


if __name__ == '__main__':
    unittest.main()
