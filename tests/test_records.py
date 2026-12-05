"""Systems of record beyond HighLevel, against mock responses shaped like each vendor's documented API."""
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_lignd import Base, TZ  # noqa: E402
from app import crypto, verify  # noqa: E402
from app import http as apphttp  # noqa: E402
from app.db import dumps, freeze  # noqa: E402
from app.integrations import records  # noqa: E402
from app.integrations.highlevel import CRMError, crm_for  # noqa: E402

PHONE = '+15550001111'


class Resp:
    def __init__(self, code, body):
        self.status_code, self._b = code, body
        self.text = json.dumps(body)

    def json(self):
        return self._b


class Router:
    """Answers GET/POST by (method, host+path) with canned bodies; records every request."""
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, method):
        def f(url, headers=None, params=None, json=None, timeout=None, **kw):
            u = urlparse(url)
            key = (method, u.netloc + u.path)
            self.calls.append({'method': method, 'url': url, 'headers': headers or {}, 'params': params or {}, 'json': json})
            v = self.routes.get(key)
            if v is None:
                return Resp(404, {})
            code, body = v(params or {}, json) if callable(v) else v
            return Resp(code, body)
        return f


class Mocked(unittest.TestCase):
    def setUp(self):
        freeze(datetime(2026, 10, 28, 17, 0, tzinfo=timezone.utc))
        self.addCleanup(freeze, None)
        self._g, self._p = apphttp.get, apphttp.post
        self.addCleanup(self._restore)

    def _restore(self):
        apphttp.get, apphttp.post = self._g, self._p

    def route(self, routes):
        r = Router(routes)
        apphttp.get, apphttp.post = r('GET'), r('POST')
        return r


class GoogleCalendarTests(Mocked):
    def sys(self):
        return records.GoogleCalendar({'calendar_id': 'clinic@group.calendar.google.com'}, 'ya29.tok', TZ)

    def test_event_by_id_and_by_caller_phone(self):
        ev = {'id': 'ev1', 'status': 'confirmed', 'summary': 'Cleaning', 'created': '2026-10-27T10:00:00Z',
              'start': {'dateTime': '2026-10-29T10:00:00-05:00'}, 'extendedProperties': {'private': {'phone': PHONE}}}
        base = 'www.googleapis.com/calendar/v3/calendars/clinic%40group.calendar.google.com'
        r = self.route({('GET', base + '/events/ev1'): (200, ev), ('GET', base + '/events'): (200, {'items': [ev]})})
        a = self.sys().appointment('ev1')
        self.assertEqual((a['status'], a['start_at'], a['contact_id']), ('booked', '2026-10-29T15:00:00.000000Z', f'tel:{PHONE}'))
        self.assertEqual(r.calls[0]['headers']['Authorization'], 'Bearer ya29.tok')
        s = self.sys()
        self.assertEqual(s.contacts_by_phone('(555) 000-1111'), [f'tel:{PHONE}'])
        got = s.contact_appointments(f'tel:{PHONE}')
        self.assertEqual(got[0]['id'], 'ev1')
        self.assertEqual(r.calls[-1]['params']['privateExtendedProperty'], f'phone={PHONE}')
        self.assertEqual(r.calls[-1]['params']['singleEvents'], 'true')

    def test_cancelled_event_and_no_texts(self):
        ev = {'id': 'ev2', 'status': 'cancelled', 'start': {'dateTime': '2026-10-29T10:00:00-05:00'}, 'attendees': [{'email': 'Maria@x.com'}]}
        self.route({('GET', 'www.googleapis.com/calendar/v3/calendars/clinic%40group.calendar.google.com/events/ev2'): (200, ev)})
        a = self.sys().appointment('ev2')
        self.assertEqual((a['status'], a['contact_id']), ('cancelled', 'email:maria@x.com'))
        with self.assertRaises(CRMError) as e:
            self.sys().messages('email:maria@x.com')
        self.assertEqual(e.exception.kind, 'incomplete')


class CalendlyTests(Mocked):
    def test_scheduled_event_and_invitee(self):
        ev = {'uri': 'https://api.calendly.com/scheduled_events/AB12', 'name': 'Cleaning', 'status': 'active',
              'start_time': '2026-10-29T15:00:00.000000Z', 'event_type': 'https://api.calendly.com/event_types/ET1', 'created_at': '2026-10-27T10:00:00Z'}
        self.route({('GET', 'api.calendly.com/scheduled_events/AB12'): (200, {'resource': ev}),
                    ('GET', 'api.calendly.com/scheduled_events/AB12/invitees'): (200, {'collection': [{'email': 'maria@x.com', 'status': 'active'}]}),
                    ('GET', 'api.calendly.com/scheduled_events'): (200, {'collection': [dict(ev, status='canceled')], 'pagination': {}})})
        s = records.Calendly({'organization': 'https://api.calendly.com/organizations/O1'}, 'pat', TZ)
        a = s.appointment('AB12')
        self.assertEqual((a['status'], a['contact_id'], a['calendar_id']), ('booked', 'email:maria@x.com', 'https://api.calendly.com/event_types/ET1'))
        self.assertEqual(s.contact_appointments('email:maria@x.com')[0]['status'], 'cancelled')
        with self.assertRaises(CRMError) as e:
            s.contacts_by_phone(PHONE)
        self.assertEqual(e.exception.kind, 'incomplete')


class CalComTests(Mocked):
    def test_booking_with_version_header_and_pagination(self):
        b = {'uid': 'bk1', 'title': 'Cleaning', 'status': 'accepted', 'start': '2026-10-29T15:00:00.000Z',
             'eventType': {'id': 77, 'slug': 'cleaning'}, 'attendees': [{'name': 'Maria', 'email': 'maria@x.com'}], 'createdAt': '2026-10-27T10:00:00Z'}
        pages = iter([(200, {'status': 'success', 'data': [b], 'pagination': {'hasMore': True, 'nextCursor': 'c2'}}),
                      (200, {'status': 'success', 'data': [dict(b, uid='bk2', status='cancelled')], 'pagination': {'hasMore': False}})])
        r = self.route({('GET', 'api.cal.com/v2/bookings/bk1'): (200, {'status': 'success', 'data': b}),
                        ('GET', 'api.cal.com/v2/bookings'): lambda p, j: next(pages)})
        s = records.CalCom({}, 'cal_live_x', TZ)
        a = s.appointment('bk1')
        self.assertEqual((a['status'], a['calendar_id']), ('booked', '77'))
        self.assertEqual(r.calls[0]['headers']['cal-api-version'], '2026-05-01')
        got = s.contact_appointments('email:maria@x.com')
        self.assertEqual([x['status'] for x in got], ['booked', 'cancelled'])
        self.assertEqual(r.calls[-1]['params']['cursor'], 'c2')


class HubSpotTests(Mocked):
    def test_meetings_tasks_texts_and_phone_search(self):
        def batch(obj, rows):
            return ('POST', f'api.hubapi.com/crm/v3/objects/{obj}/batch/read'), (200, {'results': rows})
        rs = dict([
            (('POST', 'api.hubapi.com/crm/v3/objects/contacts/search'), (200, {'total': 1, 'results': [{'id': '901', 'properties': {'phone': '+1 (555) 000-1111'}}]})),
            (('GET', 'api.hubapi.com/crm/v4/objects/contacts/901/associations/meetings'), (200, {'results': [{'toObjectId': 5}]})),
            (('GET', 'api.hubapi.com/crm/v4/objects/contacts/901/associations/tasks'), (200, {'results': [{'toObjectId': 6}]})),
            (('GET', 'api.hubapi.com/crm/v4/objects/contacts/901/associations/communications'), (200, {'results': [{'toObjectId': 7}]})),
            batch('meetings', [{'id': '5', 'properties': {'hs_meeting_start_time': '2026-10-29T15:00:00Z', 'hs_meeting_outcome': 'SCHEDULED'}}]),
            batch('tasks', [{'id': '6', 'properties': {'hs_task_subject': 'Call Maria back', 'hs_task_status': 'NOT_STARTED', 'hs_createdate': '2026-10-28T17:00:00Z'}}]),
            batch('communications', [{'id': '7', 'properties': {'hs_communication_channel_type': 'SMS', 'hs_communication_body': 'See you Thursday at 10 AM',
                                                               'hs_timestamp': '2026-10-28T17:01:00Z'}}]),
        ])
        r = self.route(rs)
        s = records.HubSpot({}, 'pat-na1', TZ)
        self.assertEqual(s.contacts_by_phone(PHONE), ['901'])
        self.assertEqual(r.calls[0]['json']['filterGroups'][0]['filters'][0]['propertyName'], 'phone')
        self.assertEqual(s.contact_appointments('901')[0]['status'], 'booked')
        t = s.tasks('901')[0]
        self.assertEqual((t['title'], t['completed']), ('Call Maria back', False))
        m = s.messages('901')[0]
        self.assertEqual((m['channel'], m['body']), ('sms', 'See you Thursday at 10 AM'))

    def test_partial_search_is_insufficient_not_missing(self):
        self.route({('POST', 'api.hubapi.com/crm/v3/objects/contacts/search'): (200, {'total': 40, 'results': [{'id': '1', 'properties': {}}] * 20})})
        with self.assertRaises(CRMError) as e:
            records.HubSpot({}, 'pat', TZ).contacts_by_phone(PHONE)
        self.assertEqual(e.exception.kind, 'incomplete')


class SalesforceTests(Mocked):
    def test_soql_reads_and_quoting(self):
        def q(p, j):
            soql = p['q']
            if soql.startswith('SELECT Id, WhoId, StartDateTime') and 'FROM Event WHERE Id' in soql:
                return 200, {'done': True, 'records': [{'Id': '00U1', 'WhoId': '003A', 'StartDateTime': '2026-10-29T15:00:00.000+0000', 'IsDeleted': False}]}
            if 'FROM Contact WHERE Phone LIKE' in soql:
                return 200, {'done': True, 'records': [{'Id': '003A', 'Phone': '(555) 000-1111'}, {'Id': '003B', 'Phone': '(555) 900-1111'}]}
            if 'FROM Task' in soql:
                return 200, {'done': True, 'records': [{'Id': '00T1', 'Subject': 'Callback', 'IsClosed': True, 'CreatedDate': '2026-10-28T17:00:00.000+0000'}]}
            return 200, {'done': True, 'records': []}
        r = self.route({('GET', 'acme.my.salesforce.com/services/data/v59.0/queryAll'): q})
        s = records.Salesforce({'instance_url': 'https://acme.my.salesforce.com'}, 'oauth', TZ)
        a = s.appointment('00U1')
        self.assertEqual((a['status'], a['contact_id'], a['start_at']), ('booked', '003A', '2026-10-29T15:00:00.000000Z'))
        self.assertEqual(s.contacts_by_phone(PHONE), ['003A'])          # 003B only shares the last digits
        self.assertTrue(s.tasks('003A')[0]['completed'])
        s.contact("x' OR Name != '")
        self.assertIn("Id = 'x\\' OR Name != \\''", r.calls[-1]['params']['q'])   # SOQL injection is escaped

    def test_requires_https_instance(self):
        with self.assertRaises(CRMError):
            records.Salesforce({'instance_url': 'http://evil'}, 'oauth', TZ).appointment('1')


class OpenDentalTests(Mocked):
    def test_local_times_status_and_auth_header(self):
        apt = {'AptNum': 18, 'PatNum': 48, 'AptStatus': 'Scheduled', 'Op': 3, 'AptDateTime': '2026-10-29 10:00:00', 'ProcDescript': 'Pro'}
        r = self.route({('GET', 'api.opendental.com/api/v1/appointments/18'): (200, apt),
                        ('GET', 'api.opendental.com/api/v1/appointments'): (200, [apt, dict(apt, AptNum=19, AptStatus='Broken')]),
                        ('GET', 'api.opendental.com/api/v1/patients'): (200, [{'PatNum': 48, 'WirelessPhone': '(555)000-1111'}, {'PatNum': 49, 'HmPhone': '(555)000-2222'}])})
        s = records.OpenDental({'developer_key': 'DEV'}, 'CUST', TZ)
        a = s.appointment(18)
        self.assertEqual((a['start_at'], a['status'], a['calendar_id'], a['contact_id']), ('2026-10-29T15:00:00.000000Z', 'booked', '3', '48'))
        self.assertEqual(r.calls[0]['headers']['Authorization'], 'ODFHIR DEV/CUST')
        self.assertEqual([x['status'] for x in s.contact_appointments('48')], ['booked', 'noshow'])
        self.assertEqual(s.contacts_by_phone(PHONE), ['48'])


class NexHealthTests(Mocked):
    def test_token_then_reads(self):
        appt = {'id': 1001, 'patient_id': 77, 'start_time': '2026-10-29T15:00:00Z', 'cancelled': False, 'confirmed': True, 'operatory_id': 12}
        r = self.route({('POST', 'nexhealth.info/authenticates'): (201, {'code': True, 'data': {'token': 'jwt.abc'}}),
                        ('GET', 'nexhealth.info/appointments/1001'): (200, {'code': True, 'data': appt}),
                        ('GET', 'nexhealth.info/appointments'): (200, {'code': True, 'data': [appt, dict(appt, id=1002, cancelled=True)]}),
                        ('GET', 'nexhealth.info/patients'): (200, {'code': True, 'data': {'patients': [{'id': 77, 'bio': {'cell_phone_number': '5550001111'}}]}})})
        s = records.NexHealth({'subdomain': 'brightsmile', 'location_id': '55'}, 'nexkey', TZ)
        a = s.appointment(1001)
        self.assertEqual((a['status'], a['contact_id'], a['calendar_id']), ('booked', '77', '12'))
        self.assertEqual(r.calls[0]['headers']['Authorization'], 'nexkey')
        self.assertEqual(r.calls[1]['headers']['Authorization'], 'Bearer jwt.abc')
        self.assertEqual(r.calls[1]['params']['subdomain'], 'brightsmile')
        self.assertEqual([x['status'] for x in s.contact_appointments('77')], ['booked', 'cancelled'])
        self.assertEqual(s.contacts_by_phone(PHONE), ['77'])
        self.assertEqual(sum(1 for c in r.calls if c['url'].endswith('/authenticates')), 1)   # token reused


class ErrorMappingTests(Mocked):
    def test_auth_and_rate_limit(self):
        self.route({('GET', 'api.cal.com/v2/bookings/x'): (401, {}), ('GET', 'api.cal.com/v2/bookings/y'): (429, {})})
        s = records.CalCom({}, 'k', TZ)
        with self.assertRaises(CRMError) as e:
            s.appointment('x')
        self.assertEqual(e.exception.kind, 'auth')
        with self.assertRaises(CRMError) as e:
            s.appointment('y')
        self.assertEqual(e.exception.kind, 'network')
        self.assertIsNone(records.CalCom({}, 'k', TZ).appointment('missing'))   # 404 -> not found, not an error


class DispatchTests(Base, Mocked):
    def setUp(self):
        Base.setUp(self)
        Mocked.setUp(self)

    def test_client_record_system_selects_the_adapter_and_the_verifier_reads_it(self):
        self.db.update('clients', {'id': self.cid}, is_sandbox=0,
                       record_config=dumps({'system': 'calcom', 'token_enc': crypto.encrypt('cal_live_x')}))
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        crm = crm_for(self.db, c)
        self.assertIsInstance(crm, records.CalCom)
        b = {'uid': 'bk1', 'status': 'accepted', 'start': '2026-10-29T15:00:00.000Z', 'eventType': {'id': 77},
             'attendees': [{'email': 'maria@x.com'}]}
        self.route({('GET', 'api.cal.com/v2/bookings/bk1'): (200, {'status': 'success', 'data': b})})
        ok, reason, _ = verify.compare({'action': 'book', 'contact_id': 'email:maria@x.com', 'start_at': '2026-10-29T15:00:00Z'},
                                       crm.appointment('bk1'), [])
        self.assertTrue(ok, reason)
        ok, reason, _ = verify.compare({'action': 'book', 'contact_id': 'email:maria@x.com', 'start_at': '2026-10-29T14:00:00Z'},
                                       crm.appointment('bk1'), [])
        self.assertEqual(reason, 'Start time differs from what the caller finally agreed')

    def test_highlevel_stays_the_default_and_manifest_names_the_system(self):
        from app import manifest
        c = self.db.one('SELECT * FROM clients WHERE id=?', self.cid)
        self.assertIsNone(records.system_for(c))
        self.db.update('clients', {'id': self.cid}, record_config=dumps({'system': 'nexhealth'}))
        v = self.approve()
        self.assertEqual(v.j('body')['record']['system'], 'nexhealth')


if __name__ == '__main__':
    unittest.main()
