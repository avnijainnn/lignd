"""HighLevel record access. Read-only by construction: this module has no
POST/PUT/PATCH/DELETE. The sandbox CRM is a local stand-in for demos and trials."""
from __future__ import annotations

import json

from .. import http as httpx

from .. import config, crypto
from ..db import Database, iso, loads, now, parse_iso
from ..timeparse import to_utc


class CRMError(Exception):
    def __init__(self, msg, kind='error'):
        super().__init__(msg)
        self.kind = kind  # auth | scope | network | not_found | incomplete | error


def norm_appt(a: dict, tz: str, contact_hint: str | None = None) -> dict:
    st = a.get('startTime') or a.get('start_time') or a.get('start_at')
    try:
        start = iso(to_utc(st, tz)) if st else None
    except ValueError:
        start = None
    return {'id': a.get('id') or a.get('appointment_id'), 'contact_id': a.get('contactId') or a.get('contact_id') or contact_hint,
            'calendar_id': a.get('calendarId') or a.get('calendar_id'),
            'start_at': start, 'status': str(a.get('appointmentStatus') or a.get('status') or '').lower() or None,
            'title': a.get('title'), 'created_at': _iso_or_none(a.get('dateAdded') or a.get('created_at'), tz),
            # when the business last touched it: an appointment changed after the call was not the agent's mistake
            'updated_at': _iso_or_none(a.get('dateUpdated') or a.get('updatedAt') or a.get('updated_at'), tz)}


def _iso_or_none(v, tz):
    try:
        return iso(to_utc(v, tz)) if v else None
    except ValueError:
        return None


def digits(phone: str | None) -> str:
    """Full E.164 identity (country code kept), or '' when the number can't be placed with certainty.
    Never the last ten digits: +44 20 7946 0958 and +1 207 946 0958 are different people."""
    from ..evidence import normalize_phone
    return normalize_phone(phone) or ''


MAX_PAGES = 10          # conversation message pages read per conversation before we call the read incomplete
CONTACT_SEARCH_LIMIT = 20
CONVERSATION_LIMIT = 5

CALL_OUTCOMES = {'completed': 'reached', 'answered': 'reached', 'connected': 'reached', 'no-answer': 'no_answer', 'no_answer': 'no_answer',
                 'busy': 'busy', 'voicemail': 'voicemail', 'failed': 'failed', 'canceled': 'canceled', 'cancelled': 'canceled',
                 'missed': 'no_answer'}


def call_outcome_from(m: dict) -> str | None:
    """Structured outcome of a HighLevel call message (meta.call.status / callStatus). Text in the body is ignored.
    A 'completed' call with a known zero duration did not reach anyone."""
    call = ((m.get('meta') or {}).get('call') or {}) if isinstance(m.get('meta'), dict) else {}
    st = str(call.get('status') or m.get('callStatus') or '').lower()
    out = CALL_OUTCOMES.get(st)
    dur = call.get('duration', m.get('callDuration'))
    if out == 'reached' and dur is not None:
        try:
            if float(dur) <= 0:
                return 'no_answer'
        except (TypeError, ValueError):
            return None
    return out


class HighLevelCRM:
    VERSIONS = {'calendars': config.HIGHLEVEL_VERSION, 'contacts': '2021-07-28', 'locations': '2021-07-28',
                'conversations': '2021-04-15'}

    def __init__(self, token: str, location_id: str, tz: str):
        if not token:
            raise CRMError('HighLevel token not configured for this client', 'auth')
        self.token, self.location_id, self.tz = token, location_id, tz

    def _get(self, path: str, family: str, params=None):
        h = {'Authorization': f'Bearer {self.token}', 'Version': self.VERSIONS[family], 'Accept': 'application/json'}
        try:
            r = httpx.get(config.HIGHLEVEL_BASE + path, headers=h, params=params, timeout=12)
        except httpx.HTTPError as e:
            raise CRMError(f'network: {type(e).__name__}', 'network')
        if r.status_code == 404:
            return None
        if r.status_code in (401, 403):
            raise CRMError(f'HighLevel HTTP {r.status_code}: token revoked or missing read scope', 'auth')
        if r.status_code == 429:
            raise CRMError('HighLevel rate limit', 'network')
        if r.status_code != 200:
            raise CRMError(f'HighLevel HTTP {r.status_code}', 'error')
        try:
            return r.json()
        except ValueError:
            raise CRMError('invalid JSON from HighLevel')

    def appointment(self, appt_id: str) -> dict | None:
        j = self._get(f'/calendars/events/appointments/{appt_id}', 'calendars')
        if j is None:
            return None
        a = j.get('appointment') or j.get('event') or (j if j.get('id') else None)
        if not isinstance(a, dict) or (a.get('id') or a.get('appointment_id')) != appt_id:
            raise CRMError('Appointment response cannot be linked to the requested record', 'incomplete')
        if a.get('locationId') and a['locationId'] != self.location_id:
            raise CRMError('Appointment belongs to a different HighLevel location', 'scope')
        return norm_appt(a, self.tz)

    def contact_appointments(self, contact_id: str) -> list[dict]:
        j = self._get(f'/contacts/{contact_id}/appointments', 'contacts')
        return [norm_appt(e, self.tz, contact_id)
                for e in self._complete_list(j, 'events', 'Appointment search')]

    def contact_in_location(self, contact_id: str) -> bool:
        j = self._get(f'/contacts/{contact_id}', 'contacts')
        return bool(j and (j.get('contact') or {}).get('locationId') == self.location_id)

    def contact_phone(self, contact_id: str) -> str | None:
        j = self._get(f'/contacts/{contact_id}', 'contacts') or {}
        return (j.get('contact') or {}).get('phone')

    def contacts_by_phone(self, phone: str) -> list[str]:
        """Identity linking: other contact records in this sub-account with the same phone (full number, country code
        included). A result page that may be cut off raises an 'incomplete' error instead of a partial answer."""
        want = digits(phone)
        if not want:
            return []
        j = self._get('/contacts/', 'contacts', {'locationId': self.location_id, 'query': want.lstrip('+'),
                                                 'limit': CONTACT_SEARCH_LIMIT})
        rows = self._complete_list(j, 'contacts', 'Contact search')
        if len(rows) >= CONTACT_SEARCH_LIMIT:
            raise CRMError('Contact search reached the page limit', 'incomplete')
        return [c['id'] for c in rows if digits(c.get('phone')) == want
                and c.get('locationId', self.location_id) == self.location_id]

    @staticmethod
    def _complete_list(data, key, label):
        rows = data.get(key) if isinstance(data, dict) else None
        if not isinstance(rows, list) or any(not isinstance(r, dict) or not r.get('id') for r in rows):
            raise CRMError(f'{label} did not return a complete record list', 'incomplete')
        for page in (data, data.get('meta'), data.get('pagination')):
            if not isinstance(page, dict):
                continue
            total = page.get('total')
            if (any(page.get(k) for k in ('nextPage', 'nextPageUrl', 'hasMore', 'hasNextPage', 'nextCursor'))
                    or (str(total).isdigit() and int(total) > len(rows))):
                raise CRMError(f'{label} returned only part of the results', 'incomplete')
        return rows

    def contact(self, contact_id: str) -> dict | None:
        c = (self._get(f'/contacts/{contact_id}', 'contacts') or {}).get('contact')
        return {'id': c.get('id'), 'email': c.get('email'), 'phone': c.get('phone')} if c else None

    def tasks(self, contact_id: str) -> list[dict]:
        j = self._get(f'/contacts/{contact_id}/tasks', 'contacts') or {}
        return [{'id': t.get('id'), 'title': t.get('title'), 'body': t.get('body'), 'created_at': _iso_or_none(t.get('dateAdded'), self.tz),
                 'due_at': _iso_or_none(t.get('dueDate'), self.tz), 'completed': bool(t.get('completed')),
                 'completed_at': _iso_or_none(t.get('dateUpdated') if t.get('completed') else None, self.tz)} for t in j.get('tasks', [])]

    def messages(self, contact_id: str) -> list[dict]:
        """Outbound/inbound messages and calls for a contact (read-only conversations API), every page.
        More conversations than we read, or pages left after MAX_PAGES, raise an 'incomplete' error: a missing
        message must never be concluded from a partial read."""
        out = []
        cj = self._get('/conversations/search', 'conversations', {'locationId': self.location_id, 'contactId': contact_id,
                                                                    'limit': CONVERSATION_LIMIT}) or {}
        convs = cj.get('conversations') or []
        total = cj.get('total')
        if len(convs) > CONVERSATION_LIMIT or (isinstance(total, int) and total > min(len(convs), CONVERSATION_LIMIT)):
            raise CRMError(f'Contact has {total or len(convs)} conversations; read only {CONVERSATION_LIMIT}', 'incomplete')
        for c in convs:
            last, pages = None, 0
            while True:
                params = {'lastMessageId': last} if last else None
                j = self._get(f"/conversations/{c['id']}/messages", 'conversations', params) or {}
                box = j.get('messages', {})
                msgs = box.get('messages', []) if isinstance(box, dict) else box
                for m in msgs:
                    typ = str(m.get('messageType') or m.get('type') or '').upper()
                    channel = 'sms' if 'SMS' in typ else ('email' if 'EMAIL' in typ else ('call' if 'CALL' in typ else typ.lower()))
                    out.append({'id': m.get('id'), 'contact_id': contact_id, 'direction': (m.get('direction') or '').lower(),
                                'channel': channel, 'body': (m.get('body') or '')[:300],
                                'status': (m.get('status') or '').lower() or None,
                                'outcome': call_outcome_from(m) if channel == 'call' else None,
                                # HighLevel has no standard call-to-task link; a workflow can record one in meta (taskId)
                                'task_id': ((m.get('meta') or {}).get('taskId') if isinstance(m.get('meta'), dict) else None) or m.get('taskId'),
                                'sent_at': _iso_or_none(m.get('dateAdded'), self.tz)})
                pages += 1
                more = isinstance(box, dict) and box.get('nextPage') and box.get('lastMessageId')
                if not more:
                    break
                if pages >= MAX_PAGES:
                    raise CRMError(f'Conversation {c["id"]} has more than {MAX_PAGES} pages of messages', 'incomplete')
                last = box['lastMessageId']
        return out

    def _location(self):
        if not self.location_id:
            raise CRMError('No HighLevel location is configured for this client', 'not_found')
        data = self._get(f'/locations/{self.location_id}', 'locations')
        loc = (data or {}).get('location') or {}
        if loc.get('id') != self.location_id:
            raise CRMError(f'HighLevel location {self.location_id} could not be read', 'not_found')
        return loc

    def location_settings(self) -> dict:
        loc = self._location()
        data = self._get('/calendars/', 'calendars', {'locationId': self.location_id})
        cals = self._complete_list(data, 'calendars', 'Calendar list')
        cals = [c for c in cals if c.get('locationId', self.location_id) == self.location_id]
        return {'name': loc.get('name'), 'timezone': loc.get('timezone'),
                'calendars': [{'id': c.get('id'), 'name': c.get('name'), 'slot_minutes': c.get('slotDuration')} for c in cals]}

    DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']

    def calendar_rules(self, calendar_ids: list[str] | None = None) -> dict:
        """The business's own opening hours and service names, read from its calendars.

        v2: hours are kept per calendar (calendar_hours). v1 merged every calendar into the widest window any
        of them was open, which let a booking on a 9-4 calendar pass because another calendar opened 7-6.
        business_hours is filled only when every calendar that has hours agrees; otherwise it is None and
        each booking is judged against its own calendar.
        """
        ids, services, slot = list(calendar_ids or []), [], None
        per_cal: dict[str, dict] = {}
        if not ids:
            cals = (self._get('/calendars/', 'calendars', {'locationId': self.location_id}) or {}).get('calendars') or []
            ids = [c.get('id') for c in cals if c.get('id')]
        for cid in ids[:10]:
            j = self._get(f'/calendars/{cid}', 'calendars') or {}
            cal = j.get('calendar') or j
            if cal.get('name'):
                services.append(str(cal['name']))
            slot = slot or cal.get('slotDuration')
            hours: dict[str, list] = {}
            for oh in cal.get('openHours') or []:
                for d in oh.get('daysOfTheWeek') or []:
                    try:                       # HighLevel numbers the days 0=Sunday
                        day = self.DAYS[(int(d) + 6) % 7]
                    except (TypeError, ValueError):
                        continue
                    for h in oh.get('hours') or []:
                        try:
                            o = f"{int(h['openHour']):02d}:{int(h.get('openMinute') or 0):02d}"
                            c2 = f"{int(h['closeHour']):02d}:{int(h.get('closeMinute') or 0):02d}"
                        except (KeyError, TypeError, ValueError):
                            continue
                        # within ONE calendar, split shifts on a day are joined (open from the first to the last)
                        cur = hours.get(day)
                        hours[day] = [min(o, cur[0]), max(c2, cur[1])] if cur else [o, c2]
            if hours:
                per_cal[str(cid)] = {d: hours.get(d) for d in self.DAYS}
        distinct = {json.dumps(h, sort_keys=True) for h in per_cal.values()}
        business = next(iter(per_cal.values())) if len(distinct) == 1 else None
        return {'business_hours': business, 'calendar_hours': per_cal, 'calendars_differ': len(distinct) > 1,
                'services': sorted(set(services)), 'slot_minutes': slot, 'calendars_read': len(ids[:10])}

    def ping(self) -> str:
        self._location()
        return 'connected'


class SandboxCRM:
    """Local stand-in for a HighLevel sub-account. Writes only come from the
    simulated agent or the operator's 'fix in sandbox' screen, never from Lignd's checker."""

    def __init__(self, db: Database, client: dict):
        self.db, self.client = db, client

    def _visible(self, r):
        return not r['written_at'] or parse_iso(r['written_at']) <= now()

    def appointment(self, appt_id: str):
        r = self.db.one('SELECT * FROM sandbox_appointments WHERE appointment_id=? AND client_id=?', appt_id, self.client['id'])
        if not r or not self._visible(r):
            return None
        return {'id': r['appointment_id'], 'contact_id': r['contact_id'], 'calendar_id': r['calendar_id'],
                'start_at': r['start_at'], 'status': r['status'], 'title': r['title'], 'created_at': r.get('created_at'),
                'updated_at': r.get('updated_at')}

    def contact_appointments(self, contact_id: str):
        rows = self.db.all('SELECT * FROM sandbox_appointments WHERE contact_id=? AND client_id=?', contact_id, self.client['id'])
        return [{'id': r['appointment_id'], 'contact_id': r['contact_id'], 'calendar_id': r['calendar_id'],
                 'start_at': r['start_at'], 'status': r['status'], 'title': r['title'], 'created_at': r.get('created_at'),
                 'updated_at': r.get('updated_at')}
                for r in rows if self._visible(r)]

    def contact_phone(self, contact_id: str):
        return self.db.val('SELECT phone FROM sandbox_contacts WHERE contact_id=? AND client_id=?', contact_id, self.client['id'])

    def contacts_by_phone(self, phone: str) -> list[str]:
        if not digits(phone):
            return []
        return [r['contact_id'] for r in self.db.all('SELECT contact_id, phone FROM sandbox_contacts WHERE client_id=?', self.client['id'])
                if digits(r['phone']) == digits(phone)]

    def contact(self, contact_id: str):
        r = self.db.one('SELECT contact_id, email, phone FROM sandbox_contacts WHERE contact_id=? AND client_id=?', contact_id, self.client['id'])
        return {'id': r['contact_id'], 'email': r['email'], 'phone': r['phone']} if r else None

    def tasks(self, contact_id: str):
        return [{'id': r['task_id'], 'title': r['title'], 'body': r.get('body'), 'created_at': r['created_at'], 'due_at': r['due_at'],
                 'completed': bool(r['completed']), 'completed_at': r.get('completed_at')}
                for r in self.db.all('SELECT * FROM sandbox_tasks WHERE contact_id=? AND client_id=?', contact_id, self.client['id'])]

    def messages(self, contact_id: str):
        return [dict(r) for r in self.db.all('SELECT message_id AS id, contact_id, direction, channel, body, sent_at, status, outcome, task_id '
                                             'FROM sandbox_messages WHERE contact_id=? AND client_id=?', contact_id, self.client['id'])]

    def contact_in_location(self, contact_id: str) -> bool:
        return bool(self.db.one('SELECT 1 FROM sandbox_contacts WHERE contact_id=? AND client_id=?', contact_id, self.client['id']))

    def location_settings(self) -> dict:
        calendars = loads(self.client['calendars'], []) or []
        return {'name': self.client['name'], 'timezone': self.client['timezone'],
                'calendars': [c if isinstance(c, dict) else {'id': c} for c in calendars]}

    def calendar_rules(self, calendar_ids: list[str] | None = None) -> dict:
        cals = loads(self.client['calendars'], []) or []
        return {'business_hours': None, 'calendar_hours': {}, 'calendars_differ': False,
                'services': sorted({c.get('name') for c in cals if c.get('name')}),
                'slot_minutes': None, 'calendars_read': len(cals)}

    def ping(self):
        return 'connected'


def crm_for(db: Database, client: dict):
    if client.get('is_sandbox'):
        return SandboxCRM(db, client)
    from ..oauth import OAuthError, ensure_fresh   # Connect-button tokens: refresh before they expire
    try:
        client = ensure_fresh(db, client)
    except OAuthError as e:
        raise CRMError(str(e), 'auth')
    from .records import system_for       # Google Calendar, Calendly, Cal.com, HubSpot, Salesforce, Open Dental, NexHealth
    other = system_for(client)
    if other is not None:
        return other
    token = crypto.decrypt(client.get('hl_token_enc'))
    if not token:
        token = crypto.decrypt(db.val('SELECT highlevel_token_enc FROM agencies WHERE id=?', client['agency_id']))
    return HighLevelCRM(token or '', client.get('hl_location_id') or '', client['timezone'])
