"""Which record answers *this* promise, how sure we are, and which completion stages have their own evidence.

A promise is matched to a record in this order:
  1. by ID: the agent's workflow returned a task / message ID for this call (tool result), or an approved
     recovery action created it;
  2. by content, only when exactly one candidate fits: a callback task about calling this customer back; a text
     that is an appointment confirmation naming the booked date and time (compared as instants, AM/PM and zone
     included, never as substrings);
  3. nothing else counts. Two plausible candidates are *ambiguous*, not a match. Records another promise already
     claimed are not reused. Unrelated tasks and marketing texts are listed as "seen, not counted" with the reason.

Stages are separate on purpose: a task ticked "done" is not evidence that anyone called the customer, and a logged
call attempt is not evidence that the customer was reached, let alone that their request was resolved.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .db import parse_iso
from .timeparse import AmbiguousTime, combine, find_dates, find_times

CB_TITLE = re.compile(r'\b(call\s?-?\s?back|return(?:ing)?\s+(?:the\s+|their\s+)?call|call\s+(?:the\s+)?(?:customer|patient|caller|client)|'
                      r'follow[- ]?up\s+call)\b', re.I)
# promotional *content*; an opt-out footer on its own is not marketing
PROMO = re.compile(r'(%\s*off|\bspecials?\b|\bpromo|\bsale\b|\bdeals?\b|newsletter|\bdiscount|\bcoupon|\boffer\s+ends|book\s+online\s+(?:now|today)|limited\s+time)', re.I)
FOOTER = re.compile(r'(?:\s*[.!]?\s*(?:reply|text|txt)\s+(?:stop|end|quit|cancel)\b[^.!?\n]*[.!]?'
                    r'|\s*[.!]?\s*(?:reply|text|txt)\s+help\b[^.!?\n]*[.!]?'
                    r'|\s*[.!]?\s*msg\s*(?:&|and)\s*data\s+rates\s+may\s+apply[^.!?\n]*[.!]?'
                    r'|\s*[.!]?\s*(?:to\s+)?unsubscribe\b[^.!?\n]*[.!]?)+\s*$', re.I)
WD_SHORT = re.compile(r'\b(mon|tues?|wed|thu(?:rs?)?|fri|sat|sun)\b\.?(?=,?\s+(?:[a-z]{3,9}\.?\s+\d|\d))', re.I)
WD_ABBR = {'mon': 0, 'tue': 1, 'wed': 2, 'thu': 3, 'fri': 4, 'sat': 5, 'sun': 6}
# what a message *says* about the appointment; a matching timestamp alone proves nothing
INSTRUCTION = re.compile(r'(?:reply|text|txt|call\s+us|click)\b[^.!?\n]{0,40}?\bto\s+(?:cancel|reschedule|change|confirm|opt\s+out|unsubscribe)\b[^.!?\n]*[.!?]?', re.I)
NEGATED = re.compile(r"\b(?:un(?:confirmed|booked|scheduled|reserved)|not\s+yet)\b", re.I)
# a negator shortly before an affirmative word in the same sentence turns it negative: "could not be booked",
# "has not been confirmed", "isn't scheduled", "we were unable to book"
NEG_BEFORE = re.compile(r"(?:\b(?:not|never|no\s+longer|unable\s+to|failed\s+to|cannot|without)\b|n't\b|n’t\b)[^.!?;]{0,30}$", re.I)
NEG_VERB = re.compile(r"\b(?:unable\s+to|failed\s+to|could\s*n[o’']t|can[’']?t|cannot|were\s+not\s+able\s+to|was\s*n[o’']t\s+able\s+to)\s+(?:book|confirm|schedule|reserve)\b|"
                      r"\b(?:booking|appointment|request)\s+(?:failed|was\s+declined|was\s+rejected)\b", re.I)
CANCELLED = re.compile(r'\b(?:cancell?ed|cancell?ation\s+(?:confirmed|is\s+confirmed|complete)|has\s+been\s+removed|was\s+removed)\b', re.I)
TENTATIVE = re.compile(r"\b(?:tentative(?:ly)?|pending|requested|request\s+(?:received|has\s+been\s+received)|awaiting\s+confirmation|"
                       r"(?:we'?ll|we\s+will|will)\s+(?:confirm|let\s+you\s+know|get\s+back)|will\s+be\s+confirmed|received\s+your\s+(?:request|booking\s+request)|subject\s+to\s+availability|if\s+(?:available|it'?s\s+available)|"
                       r"on\s+hold|penciled|pencilled|waitlist(?:ed)?|please\s+confirm|(?:reply|text)\s+\w+\s+to\s+confirm)\b", re.I)
RESCHEDULED = re.compile(r'\b(?:reschedul\w*|moved\s+to|changed\s+to|new\s+time\s+is|has\s+been\s+moved|now\s+(?:at|on|for))\b', re.I)
# affirmative booking assertions; "your appointment on ..." alone asserts nothing
AFFIRM = re.compile(r"\b(?:confirmed|booked|scheduled|reserved|all\s+set|set\s+for|see\s+you|we\s+have\s+you\s+down|reminder)\b", re.I)


def message_meaning(body: str) -> str:
    """confirmed | rescheduled | cancelled | tentative | negated | unclear. Footers and "reply X to cancel" instructions
    are removed first, so they can't turn a confirmation into a cancellation. Only an affirmative booking assertion
    ("is confirmed", "you're booked", "scheduled for", "see you", a reminder) can be 'confirmed'; cancellation and any
    negated booking word ("could not be booked", "unconfirmed", "not yet scheduled") win over it."""
    text = INSTRUCTION.sub(' ', strip_footer(body))
    if CANCELLED.search(text):
        return 'cancelled'
    if NEGATED.search(text) or NEG_VERB.search(text):
        return 'negated'
    affirm = list(AFFIRM.finditer(text))
    if any(NEG_BEFORE.search(text[max(0, m.start() - 40):m.start()]) for m in affirm):
        return 'negated'          # any negated booking word: the message can't be read as a confirmation
    if TENTATIVE.search(text):
        return 'tentative'
    if RESCHEDULED.search(text):
        return 'rescheduled'
    if affirm:
        return 'confirmed'
    return 'unclear'


CONFIRMISH = re.compile(r'\b(confirm|appointment|booked|scheduled|reminder|see\s+you)', re.I)
MSG_TZ = [
    (re.compile(r'\b(?:(?i:eastern)|E[SD]?T)\b'), 'America/New_York'),
    (re.compile(r'\b(?:(?i:central)|C[SD]T)\b'), 'America/Chicago'),
    (re.compile(r'\b(?:(?i:mountain)|M[SD]T)\b'), 'America/Denver'),
    (re.compile(r'\b(?:(?i:pacific)|P[SD]?T)\b'), 'America/Los_Angeles'),
    (re.compile(r'\b(?:UTC|GMT)\b'), 'UTC'),
]

# ----------------------------------------------------------------------------- identity
DEFAULT_COUNTRY = '1'   # NANP; numbers without a country code are read as +1 only when they have exactly 10 digits


def normalize_phone(phone: str | None, default_country: str = DEFAULT_COUNTRY) -> str | None:
    """E.164-style identity. Keeps the country code, so +44 20 7946 0958 and +1 (207) 946-0958 never collide.
    Returns None when the number cannot be placed with certainty (then nothing is matched by phone)."""
    if not phone:
        return None
    s = str(phone).strip()
    d = ''.join(ch for ch in s if ch.isdigit())
    if not d:
        return None
    if s.startswith('+'):
        return '+' + d if 8 <= len(d) <= 15 else None
    if d.startswith('00') and 10 <= len(d) <= 17:
        return '+' + d[2:]
    if default_country == '1':
        if len(d) == 10:
            return '+1' + d
        if len(d) == 11 and d.startswith('1'):
            return '+' + d
    return None


def same_phone(a: str | None, b: str | None) -> bool:
    na, nb = normalize_phone(a), normalize_phone(b)
    return bool(na and nb and na == nb)


# ----------------------------------------------------------------------------- tool IDs
def tool_ids(tool_calls: list[dict], pattern: str) -> set[str]:
    rx = re.compile(pattern, re.I)
    out = set()
    for t in tool_calls or []:
        r = t.get('result')
        if rx.search(t.get('name') or '') and isinstance(r, dict) and r.get('id') and t.get('successful') is not False and not r.get('error'):
            out.add(str(r['id']))
    return out


# ----------------------------------------------------------------------------- callbacks
def match_callback(tasks: list[dict], ids: set[str], claimed: set[str] = frozenset(),
                   window: tuple | None = None) -> tuple[dict | None, str | None, list[dict]]:
    """(task, link, ignored). link is 'id', 'title', 'ambiguous' or None.
    window = (earliest, latest) creation time a task may have to answer this request."""
    def in_window(t):
        if not window or not t.get('created_at'):
            return True
        c = parse_iso(t['created_at'])
        return (window[0] is None or c >= window[0]) and (window[1] is None or c <= window[1])

    by_id = [t for t in tasks if str(t.get('id')) in ids]
    rest = [t for t in tasks if t not in by_id]
    plausible = [t for t in rest if CB_TITLE.search(f"{t.get('title') or ''} {t.get('body') or ''}")]
    by_title = [t for t in plausible if in_window(t) and str(t.get('id')) not in claimed]
    if by_id:
        task, link = by_id[0], 'id'
    elif len(by_title) == 1:
        task, link = by_title[0], 'title'
    elif len(by_title) > 1:
        task, link = None, 'ambiguous'
    else:
        task, link = None, None

    def why(t):
        if t in by_id:
            return 'a second task the workflow returned for this promise'
        if str(t.get('id')) in claimed and t in plausible:
            return 'already counted for another promise'
        if t in plausible and not in_window(t):
            return 'created outside the window for this request'
        if t in by_title:
            return 'one of several callback tasks; none is linked to this call by ID' if link == 'ambiguous' else 'a second callback task'
        return 'not a callback task for this request'
    ignored = [{'id': t.get('id'), 'label': t.get('title') or '', 'why': why(t)} for t in tasks if t is not task]
    return task, link, ignored


# structured call outcomes; text in the call body is never read as an outcome
REACHED_OUTCOMES = {'reached', 'answered', 'connected', 'completed'}
UNREACHED_OUTCOMES = {'no_answer', 'no-answer', 'busy', 'voicemail', 'failed', 'canceled', 'cancelled', 'missed', 'rejected'}


def call_outcome(m: dict) -> str:
    """'reached' | 'not_reached' | 'unknown' from the call record's structured outcome field."""
    o = str(m.get('outcome') or '').strip().lower().replace(' ', '_')
    if o in REACHED_OUTCOMES:
        return 'reached'
    if o in UNREACHED_OUTCOMES:
        return 'not_reached'
    return 'unknown'


# ----------------------------------------------------------------------------- messages
def message_status(m: dict) -> str:
    """queued | sent | delivered | failed | unknown. An absent or unrecognised status is unknown, never sent."""
    s = str(m.get('status') or '').strip().lower()
    if s in ('delivered', 'read', 'opened'):
        return 'delivered'
    if s in ('sent', 'connected'):
        return 'sent'
    if s in ('queued', 'pending', 'scheduled', 'accepted', 'sending'):
        return 'queued'
    if s in ('failed', 'undelivered', 'error', 'rejected', 'bounced'):
        return 'failed'
    return 'unknown'


STATUS_RANK = {'unknown': 0, 'queued': 1, 'sent': 2, 'delivered': 3}


def fulfils(status: str, required: str = 'sent') -> bool:
    """Does a message in this status fulfil a promise that requires `required` (sent or delivered)?"""
    return status != 'failed' and STATUS_RANK.get(status, 0) >= STATUS_RANK[required]


def strip_footer(body: str) -> str:
    return FOOTER.sub('', body or '').strip()


def appt_tokens(start_iso: str | None, tz: str) -> dict | None:
    """The appointment a confirmation must name, as an instant plus a human label."""
    if not start_iso:
        return None
    d = parse_iso(start_iso).astimezone(ZoneInfo(tz))
    h12 = d.hour % 12 or 12
    ampm = 'AM' if d.hour < 12 else 'PM'
    return {'at': parse_iso(start_iso), 'tz': tz, 'label': f"{d:%a %b} {d.day}, {h12}:{d.minute:02d} {ampm}"}


def _msg_zone(body: str, default: str) -> str:
    for rx, zone in MSG_TZ:
        if rx.search(body):
            return zone
    return default


def match_time(body: str, tok: dict | None, sent_at: str | None) -> tuple[str, str]:
    """Compare the date and time a message names with the appointment, as instants.
    Returns (verdict, why); verdict is match | different | ambiguous | none.
      - a time needs AM/PM or an unambiguous 24-hour form; '3:00' alone is ambiguous
      - a date needs a month and day, or 'today'/'tomorrow' (resolved from the send date); a weekday alone is ambiguous
      - a weekday that disagrees with the date, or two different dates or times, is ambiguous
      - a zone named in the text ('3 PM ET') is honoured, so date boundaries across zones compare correctly"""
    if not tok:
        return 'none', 'no booked time on this call to check against'
    tz = tok['tz']
    text = strip_footer(body)
    ref = (parse_iso(sent_at) if sent_at else tok['at']).astimezone(ZoneInfo(tz)).date()
    dates = find_dates(text, ref)
    times = [t for t in find_times(text, [d.span for d in dates])]
    if not dates and not times:
        return 'none', 'names no date or time'
    explicit = [d for d in dates if d.kind in ('explicit', 'relative')]
    weekdays = [d for d in dates if d.kind in ('weekday', 'weekday_next')]
    if not explicit or not times:
        if weekdays and times and not explicit:
            return 'ambiguous', 'names a weekday but no date'
        return 'ambiguous', 'names a date or a time, not both'
    if len({d.value for d in explicit}) > 1:
        return 'ambiguous', 'names more than one date'
    day = explicit[0].value
    abbrev = {WD_ABBR[m.group(1).lower()[:3]] for m in WD_SHORT.finditer(text)}
    if any(w.value.weekday() != day.weekday() for w in weekdays) or any(a != day.weekday() for a in abbrev):
        return 'ambiguous', 'the weekday and the date disagree'
    resolved = set()
    for t in times:
        if not t.meridiem:
            return 'ambiguous', f'“{t.text.strip()}” has no AM/PM'
        resolved.add((t.hour, t.minute))
    if len(resolved) > 1:
        return 'ambiguous', 'names more than one time'
    h, m = resolved.pop()
    zone = _msg_zone(text, tz)
    try:
        at = combine(day, h, m, zone)
    except AmbiguousTime as e:
        return 'ambiguous', f'local time is not unique ({e})'
    if at == tok['at']:
        return 'match', f"names {tok['label']}"
    return 'different', f"names {at.astimezone(ZoneInfo(tz)):%a %b} {at.astimezone(ZoneInfo(tz)).day}, " \
                        f"{at.astimezone(ZoneInfo(tz)):%I:%M %p}".replace(' 0', ' ') + f" (expected {tok['label']})"


def classify_message(m: dict, tok: dict | None, action: str | None = None) -> tuple[str, str]:
    """(kind, why). kind: confirmation | cancellation | not_confirmed | marketing | other_appointment | ambiguous | generic | other.
    A confirmation needs the right instant AND a message that says the appointment is confirmed (or, for a promised
    reschedule, that it was moved to that time). Cancelled, negated and tentative texts never confirm."""
    body = m.get('body') or ''
    verdict, why = match_time(body, tok, m.get('sent_at'))
    content = strip_footer(body)
    meaning = message_meaning(body)
    if verdict == 'match':
        if meaning == 'confirmed' or (meaning == 'rescheduled' and action == 'reschedule'):
            return 'confirmation', why
        if meaning == 'cancelled':
            return 'cancellation', f'says the appointment was cancelled ({why})'
        if meaning == 'negated':
            return 'not_confirmed', f'says the appointment is not booked ({why})'
        if meaning == 'tentative':
            return 'not_confirmed', f'only tentative or a request, not a confirmation ({why})'
        if meaning == 'rescheduled':
            return 'not_confirmed', f'describes a reschedule, but this call promised a new booking ({why})'
    if PROMO.search(content):
        return 'marketing', 'marketing text, not a confirmation'
    if verdict == 'different':
        return 'other_appointment', f'confirms a different date or time: {why}'
    if verdict == 'ambiguous' and CONFIRMISH.search(content):
        return 'ambiguous', f'can’t tell which appointment it confirms: {why}'
    if CONFIRMISH.search(content) or verdict == 'match':
        return 'generic', ('names the time but doesn’t say the appointment is confirmed' if verdict == 'match'
                           else 'doesn’t name the appointment’s date and time')
    return 'other', 'not about this appointment'


WHY = {'cancellation': 'says the appointment was cancelled', 'not_confirmed': 'doesn’t say the appointment is confirmed',
       'marketing': 'marketing text, not a confirmation', 'other_appointment': 'confirms a different date or time than the caller agreed',
       'ambiguous': 'can’t tell which appointment it confirms', 'generic': 'doesn’t name the appointment’s date and time',
       'other': 'not about this appointment'}


def stage(name: str, state: str, note: str = '') -> dict:
    return {'name': name, 'state': state, 'note': note}


def booking_stages(f: dict, rec: dict | None, read: bool, case: dict | None, sms_state: str | None) -> list[dict]:
    told = ('done' if case and case.get('customer_contact') == 'contacted' else
            'missing' if case and case.get('status') == 'fixed_awaiting_contact' else
            'done' if sms_state == 'verified' and f['state'] == 'verified' else
            'missing' if sms_state == 'contradicted' else
            'unknown' if f['state'] == 'verified' else 'waiting')
    return [stage('Record exists', 'done' if rec else ('missing' if read else 'waiting'), f"{rec.get('id')}, {rec.get('status')}" if rec else ''),
            stage('Details match', 'done' if f['state'] == 'verified' else ('missing' if f['state'] == 'contradicted' and rec else 'waiting')),
            stage('Customer told', told, {'done': 'confirmation verified or customer marked contacted',
                                          'missing': 'the customer hasn’t been told the correct details'}.get(told, ''))]


LABEL = {'done': 'done', 'missing': 'missing', 'waiting': 'not yet', 'unproven': 'not proven', 'unknown': 'no evidence',
         'ambiguous': 'ambiguous'}


def required_stages_done(stages: list[dict], required: list[str]) -> bool:
    """Release criterion helper: every required completion stage has its own evidence."""
    by = {s['name']: s['state'] for s in stages}
    return all(by.get(n) == 'done' for n in required)


def require_evidence(state: str, reason: str, stages: list[dict], required: list[str], link: str | None) -> tuple[str, str]:
    """Release criterion, enforced in one place: Lignd never marks a promise fulfilled without evidence for that
    specific promise (an ID link or a single unambiguous content match) and every required completion stage."""
    if state != 'verified':
        return state, reason
    if link not in ('id', 'title', 'content') or not required_stages_done(stages, required):
        missing = [s['name'] for s in stages if s['name'] in required and s['state'] != 'done']
        return 'unknown', f"Not verified: no evidence for {', '.join(missing) or 'this specific promise'}"
    return state, reason
