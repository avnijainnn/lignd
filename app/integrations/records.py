"""Systems of record beyond HighLevel. Read-only by construction: GET requests (plus HubSpot's search POST, which reads).

Each adapter answers the same questions the verifier and the gate ask HighLevel:
  appointment(id) · contact_appointments(contact) · contacts_by_phone(phone) · contact(contact) · contact_phone(contact)
  · tasks(contact) · messages(contact) · contact_in_location(contact) · location_settings() · ping()
and returns records in the same shapes, with appointment status mapped to Lignd's words (booked, cancelled, noshow,
pending). A question a system cannot answer (Google Calendar holds no texts; Calendly cannot search by phone) raises
CRMError(kind='incomplete'), so the verifier reports insufficient evidence instead of a false "missing".

Supported: google_calendar, calendly, calcom, hubspot, salesforce, open_dental, nexhealth. Built from each
vendor's public API documentation and mock-tested; confirm against one real account before a pilot.
"""
from __future__ import annotations

import json
import time
from datetime import timedelta
from urllib.parse import quote

from .. import crypto
from .. import http as httpx
from ..db import iso, now
from ..timeparse import to_utc
from .highlevel import CRMError, digits

SYSTEMS = {
    'highlevel': 'HighLevel', 'google_calendar': 'Google Calendar', 'calendly': 'Calendly', 'calcom': 'Cal.com',
    'hubspot': 'HubSpot', 'salesforce': 'Salesforce', 'open_dental': 'Open Dental', 'nexhealth': 'NexHealth',
}
# what each one needs in the client's record settings (the token is stored encrypted)
FIELDS = {
    'google_calendar': ['calendar_id'], 'calendly': ['organization'], 'calcom': [], 'hubspot': [],
    'salesforce': ['instance_url'], 'open_dental': ['developer_key'], 'nexhealth': ['subdomain', 'location_id'],
}


def _iso(v, tz):
    try:
        return iso(to_utc(v, tz)) if v else None
    except (ValueError, TypeError):
        return None


class RecordSystem:
    name = 'record system'

    def __init__(self, cfg: dict, token: str, tz: str):
        if not token:
            raise CRMError(f'{self.name} credentials not configured for this client', 'auth')
        self.cfg, self.token, self.tz = cfg, token, tz

    # -- HTTP with the same error mapping as HighLevel
    def _req(self, method: str, url: str, *, headers: dict, params=None, body=None):
        try:
            if method == 'GET':
                r = httpx.get(url, headers=headers, params=params, timeout=12)
            else:
                r = httpx.post(url, headers=headers, params=params, json=body, timeout=12)
        except httpx.HTTPError as e:
            raise CRMError(f'network: {type(e).__name__}', 'network')
        except Exception as e:  # requests' exceptions when httpx is absent
            raise CRMError(f'network: {type(e).__name__}', 'network')
        if r.status_code == 404:
            return None
        if r.status_code in (401, 403):
            raise CRMError(f'{self.name} HTTP {r.status_code}: credentials revoked or missing read access', 'auth')
        if r.status_code == 429:
            raise CRMError(f'{self.name} rate limit', 'network')
        if r.status_code not in (200, 201):
            raise CRMError(f'{self.name} HTTP {r.status_code}', 'error')
        try:
            return r.json()
        except ValueError:
            raise CRMError(f'invalid JSON from {self.name}')

    def unsupported(self, what: str):
        raise CRMError(f'{self.name} does not hold {what}; connect a system that does to check this promise', 'incomplete')

    def appt(self, id_, contact, calendar, start, status, title=None, created=None):
        return {'id': str(id_) if id_ is not None else None, 'contact_id': contact, 'calendar_id': str(calendar) if calendar is not None else None,
                'start_at': _iso(start, self.tz), 'status': status, 'title': title, 'created_at': _iso(created, self.tz)}

    # defaults
    def tasks(self, contact_id):
        self.unsupported('tasks')

    def messages(self, contact_id):
        self.unsupported('texts or emails')

    def contact_in_location(self, contact_id) -> bool:
        return True

    def contact_phone(self, contact_id):
        return (self.contact(contact_id) or {}).get('phone')

    def location_settings(self) -> dict:
        self.ping()
        return {'calendars': [], 'timezone': self.tz}


# ===================================================================== calendars
class GoogleCalendar(RecordSystem):
    """Google Calendar API v3, read-only scope (calendar.events.readonly). A contact is the attendee's email
    ("email:…") or the caller's phone ("tel:+…") stored in the event's private extended property `phone` or text."""
    name = 'Google Calendar'
    BASE = 'https://www.googleapis.com/calendar/v3'
    STATUS = {'confirmed': 'booked', 'tentative': 'pending', 'cancelled': 'cancelled'}

    @property
    def cal(self):
        return quote(self.cfg.get('calendar_id') or 'primary', safe='')

    def _get(self, path, params=None):
        return self._req('GET', f'{self.BASE}/calendars/{self.cal}{path}', headers={'Authorization': f'Bearer {self.token}'}, params=params)

    def _norm(self, e, contact=None):
        st = (e.get('start') or {}).get('dateTime') or (e.get('start') or {}).get('date')
        if not contact:
            ph = ((e.get('extendedProperties') or {}).get('private') or {}).get('phone')
            emails = [a.get('email') for a in e.get('attendees') or [] if a.get('email') and not a.get('organizer') and not a.get('self')]
            contact = f'tel:{digits(ph)}' if ph and digits(ph) else (f'email:{emails[0].lower()}' if emails else None)
        record = self.appt(e.get('id'), contact, self.cfg.get('calendar_id') or 'primary', st,
                           self.STATUS.get(e.get('status'), e.get('status')), e.get('summary'), e.get('created'))
        record['updated_at'] = _iso(e.get('updated'), self.tz)
        return record

    def appointment(self, appt_id):
        e = self._get(f'/events/{quote(str(appt_id), safe="")}')
        if e is None:
            self.location_settings()  # distinguish a missing event from an inaccessible calendar
        return self._norm(e) if e else None

    def _events(self, params):
        out, page = [], None
        for _ in range(5):
            j = self._get('/events', dict(params, singleEvents='true', showDeleted='true', maxResults=250,
                                          timeMin=iso(now() - timedelta(days=90)), **({'pageToken': page} if page else {})))
            if j is None:
                raise CRMError('The selected Google Calendar could not be read', 'scope')
            out += j.get('items') or []
            page = j.get('nextPageToken')
            if not page:
                return out
        raise CRMError('Google Calendar returned more pages than Lignd reads; cannot rule out other events', 'incomplete')

    def contact_appointments(self, contact_id):
        kind, _, val = str(contact_id).partition(':')
        if kind == 'tel':
            evs = self._events({'privateExtendedProperty': f'phone={val}'}) or \
                [e for e in self._events({'q': val.lstrip('+')}) if val in digits_in(e)]
        elif kind == 'email':
            evs = [e for e in self._events({'q': val}) if any((a.get('email') or '').lower() == val for a in e.get('attendees') or [])]
        else:
            return []
        return [self._norm(e, contact_id) for e in evs]

    def contacts_by_phone(self, phone):
        d = digits(phone)
        return [f'tel:{d}'] if d else []

    def contact(self, contact_id):
        kind, _, val = str(contact_id).partition(':')
        return {'id': contact_id, 'email': val if kind == 'email' else None, 'phone': val if kind == 'tel' else None}

    def location_settings(self):
        meta = self._get('')
        if not meta or not meta.get('id'):
            raise CRMError('The selected Google Calendar was not found or is not shared with this connection.', 'scope')
        # "primary" is a Google alias. Use the configured key consistently in event reads and approved rules.
        return {'calendars': [{'id': self.cfg.get('calendar_id') or 'primary', 'name': meta.get('summary'),
                               'provider_id': meta['id']}], 'timezone': meta.get('timeZone')}

    def ping(self):
        self.location_settings()
        return 'connected'


def digits_in(e: dict) -> str:
    text = ' '.join(str(e.get(k) or '') for k in ('description', 'summary', 'location'))
    return ' '.join(d for d in (digits(w) for w in text.replace(',', ' ').split()) if d)


class Calendly(RecordSystem):
    """Calendly API v2 (personal access token). A contact is the invitee's email. Calendly cannot search by phone."""
    name = 'Calendly'
    BASE = 'https://api.calendly.com'

    def _get(self, path, params=None):
        return self._req('GET', path if path.startswith('http') else self.BASE + path, headers={'Authorization': f'Bearer {self.token}'}, params=params)

    def _norm(self, ev, contact=None):
        uuid = (ev.get('uri') or '').rstrip('/').rsplit('/', 1)[-1]
        if not contact:
            inv = (self._get(f'/scheduled_events/{uuid}/invitees') or {}).get('collection') or []
            contact = f"email:{inv[0]['email'].lower()}" if inv and inv[0].get('email') else None
        status = {'active': 'booked', 'canceled': 'cancelled'}.get(ev.get('status'), ev.get('status'))
        return self.appt(uuid, contact, ev.get('event_type') or 'calendly', ev.get('start_time'), status, ev.get('name'), ev.get('created_at'))

    def appointment(self, appt_id):
        j = self._get(f'/scheduled_events/{appt_id}')
        return self._norm(j['resource']) if j and j.get('resource') else None

    def contact_appointments(self, contact_id):
        kind, _, email = str(contact_id).partition(':')
        if kind != 'email':
            return []
        out, url, params = [], '/scheduled_events', {'organization': self.cfg.get('organization'), 'invitee_email': email, 'count': 100,
                                                     'min_start_time': iso(now() - timedelta(days=90))}
        for _ in range(5):
            j = self._get(url, params) or {}
            out += [self._norm(ev, contact_id) for ev in j.get('collection') or []]
            nxt = (j.get('pagination') or {}).get('next_page')
            if not nxt:
                return out
            url, params = nxt, None
        raise CRMError('Calendly returned more pages than Lignd reads', 'incomplete')

    def contacts_by_phone(self, phone):
        raise CRMError('Calendly cannot look up invitees by phone; the booking tool must pass the invitee email', 'incomplete')

    def contact(self, contact_id):
        kind, _, email = str(contact_id).partition(':')
        return {'id': contact_id, 'email': email if kind == 'email' else None, 'phone': None}

    def ping(self):
        self._get('/users/me')
        return 'connected'


class CalCom(RecordSystem):
    """Cal.com API v2 (cal_ API key, cal-api-version header). A contact is the attendee's email."""
    name = 'Cal.com'
    BASE = 'https://api.cal.com/v2'
    VERSION = '2026-05-01'
    STATUS = {'accepted': 'booked', 'cancelled': 'cancelled', 'rejected': 'cancelled', 'pending': 'pending', 'awaiting_host': 'pending'}

    def _get(self, path, params=None):
        return self._req('GET', self.BASE + path, headers={'Authorization': f'Bearer {self.token}', 'cal-api-version': self.cfg.get('api_version') or self.VERSION},
                         params=params)

    def _norm(self, b, contact=None):
        att = [a for a in b.get('attendees') or [] if a.get('email')]
        contact = contact or (f"email:{att[0]['email'].lower()}" if att else None)
        return self.appt(b.get('uid'), contact, (b.get('eventType') or {}).get('id') or b.get('eventTypeId') or 'calcom', b.get('start'),
                         self.STATUS.get(b.get('status'), b.get('status')), b.get('title'), b.get('createdAt'))

    def appointment(self, appt_id):
        j = self._get(f'/bookings/{appt_id}')
        d = (j or {}).get('data')
        return self._norm(d) if isinstance(d, dict) else None

    def contact_appointments(self, contact_id):
        kind, _, email = str(contact_id).partition(':')
        if kind != 'email':
            return []
        out, cursor = [], None
        for _ in range(5):
            j = self._get('/bookings', {'attendeeEmail': email, 'limit': 100, **({'cursor': cursor} if cursor else {})}) or {}
            out += [self._norm(b, contact_id) for b in j.get('data') or []]
            pg = j.get('pagination') or {}
            cursor = pg.get('nextCursor')
            if not pg.get('hasMore') or not cursor:
                return out
        raise CRMError('Cal.com returned more pages than Lignd reads', 'incomplete')

    def contacts_by_phone(self, phone):
        raise CRMError('Cal.com cannot look up attendees by phone; the booking tool must pass the attendee email', 'incomplete')

    def contact(self, contact_id):
        kind, _, email = str(contact_id).partition(':')
        return {'id': contact_id, 'email': email if kind == 'email' else None, 'phone': None}

    def ping(self):
        self._get('/me')
        return 'connected'


# ===================================================================== CRMs
class HubSpot(RecordSystem):
    """HubSpot CRM v3/v4 (private app token, read scopes). Meetings are appointments; tasks and SMS/WhatsApp
    communications are read through the contact's associations."""
    name = 'HubSpot'
    BASE = 'https://api.hubapi.com'
    MEETING = {'SCHEDULED': 'booked', 'RESCHEDULED': 'booked', 'COMPLETED': 'showed', 'CANCELED': 'cancelled', 'NO_SHOW': 'noshow'}

    def _h(self):
        return {'Authorization': f'Bearer {self.token}', 'Content-Type': 'application/json'}

    def _get(self, path, params=None):
        return self._req('GET', self.BASE + path, headers=self._h(), params=params)

    def _post(self, path, body):
        return self._req('POST', self.BASE + path, headers=self._h(), body=body)

    def _assoc(self, contact_id, to):
        j = self._get(f'/crm/v4/objects/contacts/{contact_id}/associations/{to}', {'limit': 500}) or {}
        if (j.get('paging') or {}).get('next'):
            raise CRMError(f'HubSpot contact has more {to} than Lignd reads', 'incomplete')
        return [str(r['toObjectId']) for r in j.get('results') or []]

    def _batch(self, obj, ids, props):
        if not ids:
            return []
        j = self._post(f'/crm/v3/objects/{obj}/batch/read', {'properties': props, 'inputs': [{'id': i} for i in ids]}) or {}
        return j.get('results') or []

    def _meeting(self, m, contact):
        p = m.get('properties') or {}
        return self.appt(m.get('id'), contact, 'hubspot', p.get('hs_meeting_start_time'),
                         self.MEETING.get((p.get('hs_meeting_outcome') or 'SCHEDULED').upper(), 'pending'), p.get('hs_meeting_title'), p.get('hs_createdate'))

    def appointment(self, appt_id):
        m = self._get(f'/crm/v3/objects/meetings/{appt_id}', {'properties': 'hs_meeting_start_time,hs_meeting_outcome,hs_meeting_title,hs_createdate',
                                                                'associations': 'contacts'})
        if not m:
            return None
        cs = ((m.get('associations') or {}).get('contacts') or {}).get('results') or []
        return self._meeting(m, str(cs[0]['id']) if cs else None)

    def contact_appointments(self, contact_id):
        return [self._meeting(m, str(contact_id)) for m in self._batch('meetings', self._assoc(contact_id, 'meetings'),
                                                                       ['hs_meeting_start_time', 'hs_meeting_outcome', 'hs_meeting_title', 'hs_createdate'])]

    def contacts_by_phone(self, phone):
        want = digits(phone)
        if not want:
            return []
        groups = [{'filters': [{'propertyName': p, 'operator': 'EQ', 'value': v}]} for p in ('phone', 'mobilephone') for v in (want, want.lstrip('+'))]
        j = self._post('/crm/v3/objects/contacts/search', {'filterGroups': groups, 'properties': ['phone', 'mobilephone'], 'limit': 20}) or {}
        if (j.get('total') or 0) > len(j.get('results') or []):
            raise CRMError('HubSpot contact search returned a partial page; cannot rule out other records', 'incomplete')
        return [r['id'] for r in j.get('results') or []
                if want in (digits((r.get('properties') or {}).get('phone')), digits((r.get('properties') or {}).get('mobilephone')))]

    def contact(self, contact_id):
        c = self._get(f'/crm/v3/objects/contacts/{contact_id}', {'properties': 'email,phone,mobilephone'})
        if not c:
            return None
        p = c.get('properties') or {}
        return {'id': str(c.get('id')), 'email': p.get('email'), 'phone': p.get('phone') or p.get('mobilephone')}

    def tasks(self, contact_id):
        out = []
        for t in self._batch('tasks', self._assoc(contact_id, 'tasks'),
                             ['hs_task_subject', 'hs_task_body', 'hs_task_status', 'hs_timestamp', 'hs_createdate', 'hs_task_completion_date']):
            p = t.get('properties') or {}
            out.append({'id': t.get('id'), 'title': p.get('hs_task_subject'), 'body': p.get('hs_task_body'),
                        'created_at': _iso(p.get('hs_createdate'), self.tz), 'due_at': _iso(p.get('hs_timestamp'), self.tz),
                        'completed': (p.get('hs_task_status') or '').upper() == 'COMPLETED',
                        'completed_at': _iso(p.get('hs_task_completion_date'), self.tz)})
        return out

    def messages(self, contact_id):
        out = []
        for m in self._batch('communications', self._assoc(contact_id, 'communications'),
                             ['hs_communication_channel_type', 'hs_communication_body', 'hs_timestamp', 'hs_communication_logged_from']):
            p = m.get('properties') or {}
            ch = (p.get('hs_communication_channel_type') or '').upper()
            out.append({'id': m.get('id'), 'contact_id': str(contact_id), 'direction': 'outbound',
                        'channel': {'SMS': 'sms', 'WHATS_APP': 'whatsapp'}.get(ch, ch.lower() or 'other'),
                        'body': p.get('hs_communication_body'), 'sent_at': _iso(p.get('hs_timestamp'), self.tz),
                        'status': 'delivered', 'outcome': None, 'task_id': None})
        return out

    def ping(self):
        self._get('/crm/v3/objects/contacts', {'limit': 1})
        return 'connected'


class Salesforce(RecordSystem):
    """Salesforce REST API (OAuth access token + instance URL), read through SOQL. Events are appointments,
    Tasks are tasks; a contact is a Contact Id."""
    name = 'Salesforce'
    API = 'v59.0'

    def _q(self, soql):
        base = (self.cfg.get('instance_url') or '').rstrip('/')
        if not base.startswith('https://'):
            raise CRMError('Salesforce instance URL not configured', 'auth')
        j = self._req('GET', f'{base}/services/data/{self.cfg.get("api_version") or self.API}/queryAll', headers={'Authorization': f'Bearer {self.token}'},
                      params={'q': soql}) or {}
        if not j.get('done', True):
            raise CRMError('Salesforce returned a partial result; cannot rule out other records', 'incomplete')
        return j.get('records') or []

    @staticmethod
    def _lit(v) -> str:
        return "'" + str(v).replace('\\', '\\\\').replace("'", "\\'") + "'"

    def _event(self, e):
        st = 'cancelled' if e.get('IsDeleted') else 'booked'
        return self.appt(e.get('Id'), e.get('WhoId'), 'salesforce', e.get('StartDateTime'), st, e.get('Subject'), e.get('CreatedDate'))

    def appointment(self, appt_id):
        r = self._q(f'SELECT Id, WhoId, StartDateTime, Subject, CreatedDate, IsDeleted FROM Event WHERE Id = {self._lit(appt_id)}')
        return self._event(r[0]) if r else None

    def contact_appointments(self, contact_id):
        return [self._event(e) for e in self._q(f'SELECT Id, WhoId, StartDateTime, Subject, CreatedDate, IsDeleted FROM Event '
                                                f'WHERE WhoId = {self._lit(contact_id)} ORDER BY StartDateTime DESC LIMIT 200')]

    def contacts_by_phone(self, phone):
        want = digits(phone)
        if not want:
            return []
        local = want.lstrip('+')
        rows = self._q('SELECT Id, Phone, MobilePhone FROM Contact WHERE Phone LIKE ' + self._lit('%' + local[-7:]) +
                       ' OR MobilePhone LIKE ' + self._lit('%' + local[-7:]) + ' LIMIT 50')
        return [r['Id'] for r in rows if want in (digits(r.get('Phone')), digits(r.get('MobilePhone')))]

    def contact(self, contact_id):
        r = self._q(f'SELECT Id, Email, Phone, MobilePhone FROM Contact WHERE Id = {self._lit(contact_id)}')
        return {'id': r[0]['Id'], 'email': r[0].get('Email'), 'phone': r[0].get('Phone') or r[0].get('MobilePhone')} if r else None

    def tasks(self, contact_id):
        return [{'id': t['Id'], 'title': t.get('Subject'), 'body': t.get('Description'), 'created_at': _iso(t.get('CreatedDate'), self.tz),
                 'due_at': _iso(t.get('ActivityDate'), self.tz), 'completed': bool(t.get('IsClosed')), 'completed_at': _iso(t.get('CompletedDateTime'), self.tz)}
                for t in self._q('SELECT Id, Subject, Description, Status, IsClosed, ActivityDate, CreatedDate, CompletedDateTime FROM Task '
                                 f'WHERE WhoId = {self._lit(contact_id)} AND IsDeleted = false ORDER BY CreatedDate DESC LIMIT 200')]

    def ping(self):
        self._q('SELECT Id FROM Organization LIMIT 1')
        return 'connected'


# ===================================================================== practice management
class OpenDental(RecordSystem):
    """Open Dental API (Authorization: ODFHIR {DeveloperKey}/{CustomerKey}). Appointments are read by PatNum;
    AptDateTime is the practice's local time. A contact is a PatNum; the operatory (Op) is the calendar."""
    name = 'Open Dental'
    BASE = 'https://api.opendental.com/api/v1'
    STATUS = {'Scheduled': 'booked', 'ASAP': 'booked', 'Complete': 'showed', 'Broken': 'noshow', 'UnschedList': 'cancelled', 'Planned': 'pending'}

    def _get(self, path, params=None):
        return self._req('GET', (self.cfg.get('base_url') or self.BASE).rstrip('/') + path,
                         headers={'Authorization': f"ODFHIR {self.cfg.get('developer_key')}/{self.token}", 'Content-Type': 'application/json'}, params=params)

    def _norm(self, a):
        return self.appt(a.get('AptNum'), str(a['PatNum']) if a.get('PatNum') is not None else None, a.get('Op'), a.get('AptDateTime'),
                         self.STATUS.get(a.get('AptStatus'), (a.get('AptStatus') or '').lower() or None), a.get('ProcDescript'), a.get('SecDateTEntry'))

    def appointment(self, appt_id):
        a = self._get(f'/appointments/{int(appt_id)}')
        return self._norm(a) if a else None

    def contact_appointments(self, contact_id):
        rows = self._get('/appointments', {'PatNum': int(contact_id), 'dateStart': (now() - timedelta(days=90)).strftime('%Y-%m-%d')}) or []
        if len(rows) >= 100:
            raise CRMError('Open Dental returned a full page of appointments; cannot rule out others', 'incomplete')
        return [self._norm(a) for a in rows]

    def contacts_by_phone(self, phone):
        want = digits(phone)
        if not want:
            return []
        rows = self._get('/patients', {'Phone': want.lstrip('+')[-10:]}) or []
        return [str(p['PatNum']) for p in rows if want in {digits(p.get(k)) for k in ('HmPhone', 'WkPhone', 'WirelessPhone')}]

    def contact(self, contact_id):
        p = self._get(f'/patients/{int(contact_id)}')
        return {'id': str(p['PatNum']), 'email': p.get('Email'), 'phone': p.get('WirelessPhone') or p.get('HmPhone') or p.get('WkPhone')} if p else None

    def ping(self):
        self._get('/appointments', {'date': now().strftime('%Y-%m-%d'), 'Limit': 1})
        return 'connected'


class NexHealth(RecordSystem):
    """NexHealth (one API over Dentrix, Eaglesoft, Open Dental, Denticon and other practice systems). The API key
    buys a short-lived bearer token from /authenticates; times are UTC. A contact is a NexHealth patient id."""
    name = 'NexHealth'
    BASE = 'https://nexhealth.info'
    VERSION = 'v20240412'

    def __init__(self, cfg, token, tz):
        super().__init__(cfg, token, tz)
        self._bearer, self._exp = None, 0

    def _auth(self):
        if self._bearer and time.time() < self._exp:
            return self._bearer
        j = self._req('POST', self.BASE + '/authenticates', headers={'Authorization': self.token, 'Nex-Api-Version': self.VERSION, 'Accept': 'application/vnd.Nexhealth+json;version=2'}) or {}
        tok = (j.get('data') or {}).get('token')
        if not tok:
            raise CRMError('NexHealth did not return a token', 'auth')
        self._bearer, self._exp = tok, time.time() + 50 * 60
        return tok

    def _get(self, path, params=None):
        p = {'subdomain': self.cfg.get('subdomain'), **(params or {})}
        return self._req('GET', self.BASE + path, params=p, headers={'Authorization': f'Bearer {self._auth()}', 'Nex-Api-Version': self.VERSION,
                                                                      'Accept': 'application/vnd.Nexhealth+json;version=2'})

    def _norm(self, a):
        status = 'cancelled' if a.get('cancelled') else ('noshow' if a.get('patient_missed') else ('booked' if a.get('confirmed') is not False else 'pending'))
        return self.appt(a.get('id'), str(a['patient_id']) if a.get('patient_id') is not None else None,
                         a.get('operatory_id') or a.get('location_id') or 'nexhealth', a.get('start_time'), status, a.get('note'), a.get('created_at'))

    def appointment(self, appt_id):
        j = self._get(f'/appointments/{int(appt_id)}')
        d = (j or {}).get('data')
        return self._norm(d) if isinstance(d, dict) else None

    def contact_appointments(self, contact_id):
        j = self._get('/appointments', {'location_id': self.cfg.get('location_id'), 'patient_ids[]': int(contact_id), 'per_page': 1000,
                                        'start': (now() - timedelta(days=90)).strftime('%Y-%m-%dT%H:%M:%S+0000'),
                                        'end': (now() + timedelta(days=365)).strftime('%Y-%m-%dT%H:%M:%S+0000')}) or {}
        rows = j.get('data') or []
        if len(rows) >= 1000:
            raise CRMError('NexHealth returned a full page of appointments', 'incomplete')
        return [self._norm(a) for a in rows]

    def contacts_by_phone(self, phone):
        want = digits(phone)
        if not want:
            return []
        j = self._get('/patients', {'location_id': self.cfg.get('location_id'), 'phone_number': want.lstrip('+')[-10:], 'per_page': 50}) or {}
        d = j.get('data')
        rows = d.get('patients') if isinstance(d, dict) else (d or [])
        return [str(p['id']) for p in rows
                if want in {digits((p.get('bio') or {}).get(k)) for k in ('phone_number', 'cell_phone_number', 'home_phone_number', 'work_phone_number')}]

    def contact(self, contact_id):
        j = self._get(f'/patients/{int(contact_id)}', {'location_id': self.cfg.get('location_id')})
        p = (j or {}).get('data')
        if not isinstance(p, dict):
            return None
        b = p.get('bio') or {}
        return {'id': str(p.get('id')), 'email': p.get('email'), 'phone': b.get('cell_phone_number') or b.get('phone_number')}

    def ping(self):
        self._auth()
        return 'connected'


CLASSES = {'google_calendar': GoogleCalendar, 'calendly': Calendly, 'calcom': CalCom, 'hubspot': HubSpot,
           'salesforce': Salesforce, 'open_dental': OpenDental, 'nexhealth': NexHealth}


def record_config(client: dict) -> dict:
    raw = client.get('record_config') if hasattr(client, 'get') else None
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def source_key(client: dict) -> str:
    return 'sandbox' if client.get('is_sandbox') else record_config(client).get('system') or 'highlevel'


def system_for(client: dict):
    """The adapter for a non-HighLevel client, or None when the client uses HighLevel."""
    cfg = record_config(client)
    sysname = cfg.get('system') or 'highlevel'
    if sysname == 'highlevel':
        return None
    cls = CLASSES.get(sysname)
    if not cls:
        raise CRMError(f'Unknown record system {sysname!r}', 'error')
    return cls(cfg, crypto.decrypt(cfg.get('token_enc')) or '', client['timezone'])
