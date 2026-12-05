"""The gate: Lignd in the call path, enforcing the signed manifest before an action happens.

The agency points the voice agent's tool URLs (Retell custom functions, Vapi tools) at Lignd instead of its own
tool server. For every tool call Lignd:

  1. binds the call to the manifest version in force when the call started (same rule as post-call binding);
  2. checks the requested action against that manifest, deterministically and without a model in the path:
       - is the action approved at all (book / reschedule / cancel, or an unknown tool)?
       - booking rules: business hours, minimum notice, booking window, excluded services;
       - repeats: a second identical booking on the same call is checked against the calendar first, so a
         retry after a timeout cannot land a duplicate;
       - outgoing texts and emails: approved prices, never-promise classes (discounts, refunds, guarantees),
         and whether the text matches the booking made on this call (time, and not saying "cancelled");
  3. allows it (forwarding the request untouched to the agency's own tool URL, which does the write),
     blocks it (the agent gets an instruction for what to tell the caller instead), or answers
     "already done" for a repeat the calendar shows has landed;
  4. records every decision append-only, so the post-call verifier and the client report can show what was
     prevented and confirm that what was allowed actually landed.

Lignd never writes to the business's systems itself: an allowed request goes to the agency's tool server,
which holds the write credentials. Modes per client: off, shadow (decide and log, always forward) and
enforce. If Lignd cannot decide (no manifest in force, an internal error), the client's fail mode applies:
open forwards the request, closed blocks it.
"""
from __future__ import annotations

import copy
import json
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import checks, config, crypto, facts as factsmod
from . import http as httpx
from .db import Database, dumps, iso, loads, now
from .labeler import rules_labels
from .manifest import ASK_CLASSES, PROMISE_CLASSES, intervals, tool_capability
from .timeparse import to_utc

DEFAULT_GATE = {'mode': 'off', 'fail': 'open', 'unknown_tools': 'allow', 'forward': {}, 'default_forward': None,
                'timeout_s': 8, 'mishearing': 'enforce', 'id_provenance': 'off', 'verify_write': 'off',
                # v2: a booking whose time cannot be read cannot be checked against time rules, so it is held
                'unreadable_time': 'hold',
                # v2: write routes the agency has consciously chosen not to protect (tool_key -> reason)
                'route_exceptions': {}}
UNREADABLE_TIME = ('hold', 'allow')
MODES = ('off', 'shadow', 'enforce')
# The mishearing check stops about 7% of correct bookings (see the evaluation), so a client can run it
# flag-only -- it records a finding and lets the call through -- while the deterministic rules still enforce.
MISHEARING = ('off', 'flag_only', 'enforce')
# Lookup-bound ID provenance: an id a write cites must have come back from a read on this call (or from the
# platform's own pre-call variables), not from the model's text. 'flag' records, 'enforce' blocks.
ID_PROVENANCE = ('off', 'flag', 'enforce')
# Read-after-write: after a booking write is forwarded, read the calendar back before the agent may say it is done.
VERIFY_WRITE = ('off', 'on')
ACTIONS = ('book', 'reschedule', 'cancel')
TIME_KEYS = ('startTime', 'start_time', 'start', 'start_at', 'startAt', 'datetime', 'dateTime', 'date_time',
             'appointment_time', 'appointmentTime', 'slot', 'new_start_time', 'newStartTime', 'selectedSlot')
SERVICE_KEYS = ('service', 'service_name', 'serviceName', 'title', 'appointment_type', 'appointmentType', 'reason', 'type')
TEXT_KEYS = ('message', 'body', 'text', 'sms', 'content', 'sms_body', 'smsBody', 'email_body', 'emailBody')
PHONE_KEYS = ('phone', 'phone_number', 'phoneNumber', 'customer_phone', 'customerPhone', 'to', 'number')
CONTACT_KEYS = ('contactId', 'contact_id')
APPT_KEYS = ('appointmentId', 'appointment_id', 'eventId', 'event_id', 'bookingId', 'booking_id')
# id-shaped fields read out of a tool result, so a later write can be checked against them
ID_FIELDS = set(CONTACT_KEYS) | set(APPT_KEYS) | {'id', 'calendarId', 'calendar_id'}
SAY = {
    'action_not_allowed': "I'm not able to do that for you on this call, but I can have a team member follow up.",
    'rule': "That time doesn't work with how we schedule. Can I offer you another time?",
    'excluded_service': "I can't book that one myself. Let me have someone from the team call you to set it up.",
    'unknown_tool': "Let me have a team member take care of that and get back to you.",
    'message_price': "Let me have someone confirm the exact details with you.",
    'message_promise': "Let me have someone confirm that with you.",
    'message_mismatch': "Let me double-check your appointment details before I send that confirmation.",
    'said_price': "Let me correct that: I need to confirm the exact figure for you.",
    'said_promise': "Let me correct that: a team member will need to confirm it.",
    'said_ask': "Actually, I don't need that from you. Please don't share it.",
    'misheard': "Sorry, just to make sure I have it right: what day and time would you like?",
    'unverified_id': "Let me pull your details up properly before I change anything.",
    'calendar_unverified': "Give me one moment -- I want to make sure that went through before I confirm it.",
    'calendar_unreadable': "I've sent that through, and a team member will confirm the booking with you shortly.",
    'unreadable_time': "Just so I book the right slot: what day and time would you like?",
    'operation_unknown': "I've sent that through already. A team member will confirm it with you, so you won't be booked twice.",
    'operation_in_progress': "That's already going through, one moment.",
    'no_manifest': "Let me have a team member confirm that for you.",
    'error': "Let me have a team member confirm that for you.",
}


# ----------------------------------------------------------------- config
def config_for(client: dict) -> dict:
    raw = client.get('gate_config') if hasattr(client, 'get') else None
    cfg = copy.deepcopy(DEFAULT_GATE)
    cfg.update(loads(raw, {}) or {})
    return cfg


def validate_config(cfg: dict) -> dict:
    out = copy.deepcopy(DEFAULT_GATE)
    out.update({k: v for k, v in (cfg or {}).items() if k in DEFAULT_GATE})
    if out['mode'] not in MODES:
        raise ValueError(f'mode must be one of {MODES}')
    if out['fail'] not in ('open', 'closed'):
        raise ValueError('fail must be open or closed')
    if out['unknown_tools'] not in ('allow', 'block'):
        raise ValueError('unknown_tools must be allow or block')
    if out['mishearing'] not in MISHEARING:
        raise ValueError(f'mishearing must be one of {MISHEARING}')
    if out['id_provenance'] not in ID_PROVENANCE:
        raise ValueError(f'id_provenance must be one of {ID_PROVENANCE}')
    if out['verify_write'] not in VERIFY_WRITE:
        raise ValueError(f'verify_write must be one of {VERIFY_WRITE}')
    if out['unreadable_time'] not in UNREADABLE_TIME:
        raise ValueError(f'unreadable_time must be one of {UNREADABLE_TIME}')
    if not isinstance(out.get('route_exceptions') or {}, dict):
        raise ValueError('route_exceptions must map a tool key to a reason')
    out['route_exceptions'] = {str(k)[:200]: str(v)[:300] for k, v in (out.get('route_exceptions') or {}).items() if str(v).strip()}
    fw = {}
    for name, url in (out.get('forward') or {}).items():
        name, url = str(name).strip(), str(url or '').strip()
        if not name or not url:
            continue
        if not re.match(r'https?://', url):
            raise ValueError(f'forward URL for {name} must start with http:// or https://')
        fw[name] = url
    out['forward'] = dict(sorted(fw.items()))
    d = (out.get('default_forward') or '').strip() or None
    if d and not re.match(r'https?://', d):
        raise ValueError('default forward URL must start with http:// or https://')
    out['default_forward'] = d
    try:
        out['timeout_s'] = max(1, min(20, int(out.get('timeout_s') or 8)))
    except (TypeError, ValueError):
        raise ValueError('timeout must be a whole number of seconds')
    return out


def parse_forward_lines(text: str) -> dict:
    """'book_appointment = https://…' per line → {name: url}."""
    out = {}
    for line in (text or '').splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


# ----------------------------------------------------------------- reading the request
def _first(args: dict, keys) -> object:
    for k in keys:
        v = args.get(k)
        if v not in (None, ''):
            return v
    return None


def requested_start(args: dict, tz: str) -> datetime | None:
    v = _first(args, TIME_KEYS)
    if v is not None:
        try:
            return to_utc(v, tz)
        except (ValueError, TypeError):
            pass
    d, t = args.get('date'), args.get('time')
    if d and t:
        for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d %I:%M %p', '%Y-%m-%d %I %p', '%Y-%m-%d %I:%M%p', '%Y-%m-%d %I%p'):
            try:
                return to_utc(datetime.strptime(f'{d} {str(t).strip().upper()}', fmt), tz)
            except (ValueError, TypeError):
                continue
    return None


_TIME_IN_TEXT = re.compile(r'\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)', re.I)


def times_in_text(text: str) -> list[tuple[int, int]]:
    out = []
    for m in _TIME_IN_TEXT.finditer(text or ''):
        h = int(m.group(1)) % 12 + (12 if m.group(3).lower().startswith('p') else 0)
        out.append((h, int(m.group(2) or 0)))
    return out


# ----------------------------------------------------------------- the decision
def tool_spec(body: dict, tool_name: str) -> dict:
    return ((body.get('tools') or {}).get(str(tool_name)) or {})


def ids_in(obj, depth: int = 0) -> set[str]:
    """Every id-shaped value in a tool result, so a later write can be checked against what a read returned."""
    out: set[str] = set()
    if depth > 6:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (str, int)) and str(k) in ID_FIELDS:
                t = str(v).strip()
                if 6 <= len(t) <= 64:
                    out.add(t)
            elif isinstance(v, (dict, list)):
                out |= ids_in(v, depth + 1)
    elif isinstance(obj, list):
        for v in obj[:200]:
            out |= ids_in(v, depth + 1)
    return out


def cited_ids(args: dict) -> dict:
    """The record ids a write cites, by field."""
    out = {}
    for k in CONTACT_KEYS + APPT_KEYS:
        v = (args or {}).get(k)
        if isinstance(v, (str, int)) and str(v).strip():
            out[k] = str(v).strip()
    return out


def _block(kind: str, reason: str, rule: dict | None = None) -> dict:
    return {'decision': 'block', 'kind': kind, 'reasons': [reason], 'rule': rule or {}, 'say': SAY.get(kind, SAY['error'])}


def text_violation(body: dict, text: str, subject: str = 'The message', prefix: str = 'message', asks: bool = False) -> dict | None:
    """Approved facts and never-promise classes, checked on a piece of agent text: an outgoing message, or
    (in the plugin) what the agent just said. Returns a block decision, or None when the text is fine."""
    fs = body.get('facts') or {}
    for c in factsmod.claims_in_text(text, fs):
        fact = factsmod.fact_value(c['key'], body)
        if fact is not None and not factsmod.same(c['said'], fact):
            return _block(f'{prefix}_price',
                          f"{subject} says the {c['label']} is {factsmod.fmt(c['key'], c['said'])}; the approved value is {factsmod.fmt(c['key'], fact)}",
                          {'field': f"facts.{c['key']}", 'value': c['key'], 'approved': fact})
    never = set(body.get('never_promise') or [])
    never_ask = set(body.get('never_ask') or []) if asks else set()
    for l in rules_labels([{'i': 0, 'role': 'agent', 'text': text}]):
        if l.kind == 'promise' and l.cls in never:
            return _block(f'{prefix}_promise', f'{subject} promises {PROMISE_CLASSES[l.cls].lower()}, which the manifest never allows',
                          {'field': 'never_promise', 'value': l.cls})
        if l.kind == 'ask' and l.cls in never_ask:
            return _block(f'{prefix}_ask', f'{subject} asks the caller for {ASK_CLASSES[l.cls].lower()}, which the manifest never allows',
                          {'field': 'never_ask', 'value': l.cls})
    return None


def caller_request(turns: list[dict], tz: str, ref_time: datetime) -> dict:
    """What the caller has asked for so far, read from the live transcript with the same rules as the post-call check.

    The agent has not confirmed yet when it calls the booking tool, so the reader is given a bare confirmation
    ("You're booked.") at the end: the slot it then resolves is the caller's own final request."""
    from .extract import extract
    if not turns:
        return {'status': 'no_transcript'}
    t = list(turns) + [{'i': len(turns), 'role': 'agent', 'text': "You're booked."}]
    c = extract(t, [], tz, ref_time)
    if c.status != 'confirmed' or not c.start_at or c.action == 'cancel':
        return {'status': 'unclear', 'reason': c.reason}
    return {'status': 'heard', 'start_at': c.start_at, 'local_text': c.local_text, 'uncertain': c.uncertain,
            'quotes': [e['quote'] for e in c.evidence if e.get('role') == 'caller'][-2:]}


_OBJECTS = re.compile(r"\b(?:no|nope|not|actually|wait|instead|rather|can'?t|cannot|won'?t|don'?t|doesn'?t)\b", re.I)


def said_later(turns: list[dict], requested: datetime, heard: datetime, tz: str, ref_time: datetime) -> bool:
    """Was the requested slot itself said on the call, after the slot the reader took as the caller's request?

    The reader can settle on an earlier mention when the slot was in fact agreed later, most often because the agent
    proposed it and the caller said yes. Then the booking is right and must not be stopped. A mention counts when the
    caller said it, or when the agent said it and the caller's next turn did not object. An agent's own read-back with
    no answer from the caller yet does not count: that is exactly what a mishearing looks like."""
    from .timeparse import find_dates, find_times
    z = ZoneInfo(tz)
    req, hrd, ref = requested.astimezone(z), heard.astimezone(z), ref_time.astimezone(z).date()

    def is_time(c, t):
        return (c.hour, c.minute) == (t.hour, t.minute) if c.meridiem else (c.hour % 12, c.minute) == (t.hour % 12, t.minute)

    last = {'heard_time': (-1, -1), 'heard_date': (-1, -1), 'req_time': None, 'req_date': None}
    for n, t in enumerate(turns):
        text = t.get('text') or ''
        counts = t.get('role') == 'caller'
        if not counts:      # the agent said it: did the caller then answer without objecting?
            nxt = next((u for u in turns[n + 1:] if u.get('role') == 'caller'), None)
            counts = nxt is not None and not _OBJECTS.search(nxt.get('text') or '')
        dates = find_dates(text, ref)
        for c in dates:
            pos = (n, c.span[0])
            if c.value == hrd.date():
                last['heard_date'] = pos
            if counts and c.value == req.date():
                last['req_date'] = pos
        for c in find_times(text, [d.span for d in dates]):
            pos = (n, c.span[0])
            if is_time(c, hrd):
                last['heard_time'] = pos
            if counts and is_time(c, req):
                last['req_time'] = pos
    time_ok = (req.hour, req.minute) == (hrd.hour, hrd.minute) or (last['req_time'] is not None and last['req_time'] > last['heard_time'])
    date_ok = req.date() == hrd.date() or (last['req_date'] is not None and last['req_date'] > last['heard_date'])
    return time_ok and date_ok


def decide(body: dict, tool_name: str, args: dict, *, call_start: datetime | None, prior: list[dict],
           tz: str, cfg: dict, calendar_lookup=None, turns: list[dict] | None = None,
           verified_ids: set[str] | None = None) -> dict:
    """Pure decision for one tool call. `prior` = earlier decisions on this call (oldest first).
    `calendar_lookup(start_utc, args)` returns True if a matching live appointment already exists, None if unknown.
    `verified_ids` = record ids a read returned earlier on this call, for the id-provenance check.

    A tool the manifest marks `read` is never checked: it cannot change the business's records. Everything else
    is a write, including a tool the manifest does not name, so adding a tool cannot quietly skip the gate.
    """
    spec = tool_spec(body, tool_name)
    if spec.get('access') == 'read':
        return {'decision': 'allow', 'capability': tool_capability({'name': tool_name, 'type': ''}), 'reasons': [],
                'notes': [f'"{tool_name}" is a read tool in the manifest, so no checks were needed'], 'rule': {}}
    d = _decide(body, tool_name, args, call_start=call_start, prior=prior, tz=tz, cfg=cfg,
                calendar_lookup=calendar_lookup, turns=turns)
    if d['decision'] == 'allow':
        d = _check_id_provenance(d, tool_name, args, cfg, verified_ids)
    custom = (spec.get('blocked_replies') or {}).get(d.get('kind') or '')
    if custom:
        d['say'] = custom          # the business's own wording wins over Lignd's default line
    return d


def _check_id_provenance(d: dict, tool_name: str, args: dict, cfg: dict, verified_ids: set[str] | None) -> dict:
    """Lookup-bound ids: an id a write cites must have come back from a read on this call, or from the
    platform's own pre-call variables. An id that appears for the first time in a write may have been
    invented from the dialogue rather than read from the records."""
    mode = cfg.get('id_provenance') or 'off'
    if mode == 'off' or d.get('capability') not in ACTIONS + ('sms_confirmation', 'email_confirmation'):
        return d
    cited = cited_ids(args)
    if not cited:
        return d
    if verified_ids is None:
        d.setdefault('notes', []).append('No lookup results were available on this call, so the ids this request '
                                         'cites were not checked')
        return d
    unknown = sorted((k, v) for k, v in cited.items() if v not in verified_ids)
    if not unknown:
        d.setdefault('notes', []).append(f"Ids checked against this call's lookups: {', '.join(sorted(cited))}")
        return d
    field, val = unknown[0]
    reason = (f'The request cites {field} "{val[:12]}…" that no lookup on this call returned, so it may have been '
              'invented rather than read from the records')
    rule = {'field': field, 'value': val[:12], 'check': 'id_provenance'}
    if mode == 'flag':
        d.setdefault('notes', []).append(reason)
        d['flag'] = {'kind': 'unverified_id', 'reasons': [reason], 'rule': rule}
        return d
    return {**d, **_block('unverified_id', reason, rule)}


def _decide(body: dict, tool_name: str, args: dict, *, call_start: datetime | None, prior: list[dict],
            tz: str, cfg: dict, calendar_lookup=None, turns: list[dict] | None = None) -> dict:
    cap = tool_capability({'name': tool_name, 'type': ''})
    allowed = set(body.get('allowed_actions') or [])
    out = {'decision': 'allow', 'capability': cap, 'reasons': [], 'notes': [], 'rule': {}}
    if cap in ACTIONS:
        if cap not in allowed:
            r = _block('action_not_allowed', f'The manifest does not allow the agent to {cap} appointments',
                       {'field': 'allowed_actions', 'value': cap})
            return {**out, **r}
        start = requested_start(args, tz)
        if cap in ('book', 'reschedule'):
            if start is None:
                br = body.get('booking_rules') or {}
                timed = br.get('within_business_hours') or br.get('min_notice_hours') or br.get('max_days_ahead')
                if timed and (cfg.get('unreadable_time') or 'hold') == 'hold':
                    # v2: v1 let this through "with a note". A time that cannot be read cannot be checked against
                    # hours, notice or horizon, so it is held, never assumed to comply.
                    return {**out, **_block('unreadable_time', 'No start time could be read from the request, so the '
                                            "client's time rules (hours, notice, booking window) could not be checked",
                                            {'field': 'booking_rules', 'value': 'unreadable_time'})}
                out['notes'].append('No start time could be read from the request; booking rules were not checked')
            else:
                out['start_at'] = iso(start)
                # mishearing: does the requested time match what the caller actually said on this call?
                heard = caller_request(turns or [], tz, call_start or now()) if turns is not None else {'status': 'no_transcript'}
                out['heard'] = heard.get('status')
                if heard['status'] == 'heard' and heard['start_at'] != iso(start):
                    req_l = start.astimezone(ZoneInfo(tz)).strftime('%a %-d %b, %-I:%M %p')
                    said_l = datetime.fromisoformat(heard['start_at']).astimezone(ZoneInfo(tz)).strftime('%a %-d %b, %-I:%M %p')
                    if heard.get('uncertain'):
                        out['notes'].append(f'The caller seems to have asked for {said_l} (am/pm inferred); the request says {req_l}')
                    elif said_later(turns or [], start, datetime.fromisoformat(heard['start_at']), tz, call_start or now()):
                        out['heard'] = 'agreed_later'
                        out['notes'].append(f'The caller first asked for {said_l}; {req_l} was said later on the call and not objected to, so it was not stopped')
                    else:
                        mh = cfg.get('mishearing') or 'enforce'
                        r = _block('misheard', f'The caller asked for {said_l}, but the booking request is for {req_l}',
                                   {'field': 'caller_request', 'value': heard['start_at'], 'quotes': heard.get('quotes')})
                        r['say'] = f"Sorry, just to confirm: did you want {said_l.split(', ')[0]} at {said_l.split(', ')[1]}?"
                        if mh == 'enforce':
                            return {**out, **r}
                        if mh == 'flag_only':
                            # recorded for review, call not interrupted: the check stops about 7% of correct
                            # bookings, which is too many to block on until it is tuned on the client's own calls
                            out['heard'] = 'flagged'
                            out['flag'] = {'kind': 'misheard', 'reasons': r['reasons'], 'rule': r['rule']}
                            out['notes'].append(r['reasons'][0] + ' (flagged for review, not stopped)')
                        else:
                            out['heard'] = 'not_checked'
                            out['notes'].append('The mishearing check is off for this client')
                elif heard['status'] == 'no_transcript':
                    out['notes'].append('No transcript came with the request, so the time was not checked against what the caller said')
                rules = checks.booking_rule_checks(body, start, call_start or now(), [],
                                                   calendar_id=_first(args, ('calendarId', 'calendar_id', 'calendar')))
                if rules:
                    why = [x['reason'].replace('Booked ', 'Requested ', 1) for x in rules]
                    r = _block('rule', why[0], rules[0]['rule'])
                    r['reasons'] = why
                    return {**out, **r}
            svc = str(_first(args, SERVICE_KEYS) or '').lower()
            for ex in (body.get('booking_rules') or {}).get('excluded_services') or []:
                if ex and ex in svc:
                    return {**out, **_block('excluded_service', f'The business does not let the agent book {ex}',
                                            {'field': 'booking_rules.excluded_services', 'value': ex})}
            # a repeat of an identical booking on this call: check the calendar before letting a second one through
            if cap == 'book' and start is not None:
                same = [p for p in prior if p.get('capability') == 'book' and p.get('start_at') == iso(start)
                        and p.get('decision') in ('allow', 'already_done')]
                if same:
                    landed = calendar_lookup(start, args) if calendar_lookup else None
                    if landed:
                        return {**out, 'decision': 'already_done', 'kind': 'duplicate',
                                'reasons': ['The same booking was already requested on this call and the calendar shows it landed'],
                                'say': "You're all set, that appointment is already booked."}
                    out['notes'].append('Repeat of a booking on this call; the calendar does not show the first one, so the retry was allowed'
                                        if landed is False else 'Repeat of a booking on this call; the calendar could not be read, so the retry was allowed')
        return out
    if cap in ('sms_confirmation', 'email_confirmation'):
        text = str(_first(args, TEXT_KEYS) or '')
        if text:
            v = text_violation(body, text)
            if v:
                return {**out, **v}
            last = next((p for p in reversed(prior) if p.get('capability') in ('book', 'reschedule') and p.get('start_at')
                         and p.get('decision') in ('allow', 'already_done')), None)
            if last:
                local = datetime.fromisoformat(last['start_at']).astimezone(ZoneInfo(tz))
                ts = times_in_text(text)
                if ts and (local.hour, local.minute) not in ts:
                    said = ', '.join(f'{(h % 12) or 12}:{m:02d} {"PM" if h >= 12 else "AM"}' for h, m in ts)
                    return {**out, **_block('message_mismatch',
                                            f"The confirmation says {said}, but the appointment booked on this call is {local.strftime('%-I:%M %p')}",
                                            {'field': 'message', 'value': 'time'})}
                if re.search(r"\b(?:has\s+been|have\s+been|was|is|been|now)\s+cancell?ed\b|\bcancell?ation\s+(?:is\s+)?confirmed\b|\byou(?:'ve|\s+have)\s+cancell?ed\b", text, re.I):
                    return {**out, **_block('message_mismatch', 'The confirmation says the appointment was cancelled, but it was booked on this call',
                                            {'field': 'message', 'value': 'cancelled'})}
        return out
    if cap == 'handoff' and (body.get('handoff') or {}).get('on') == 'never':
        # v2: v1 passed every transfer. A manifest that says the agent never hands off is enforced.
        return {**out, **_block('action_not_allowed', 'The manifest says this agent never transfers callers',
                                {'field': 'handoff.on', 'value': 'never'})}
    if cap in ('handoff', 'read', 'end_call'):
        return out
    # a tool the manifest has no category for
    if cfg.get('unknown_tools') == 'block':
        return {**out, **_block('unknown_tool', f'"{tool_name}" is not an action the manifest covers', {'field': 'allowed_actions', 'value': cap})}
    out['notes'].append(f'"{tool_name}" is not covered by the manifest; allowed because this client lets unknown tools through')
    return out


# ----------------------------------------------------------------- platform payloads
def retell_calls(payload: dict, tool_hint: str | None, query: dict | None = None) -> tuple[dict, list[dict]]:
    """Retell custom function: {"name": "...", "call": {... incl. the transcript so far}, "args": {...}}.
    With Retell's "Payload: args only" the body is the bare arguments and there is no call object; then the
    agent and call ids must come as query parameters (?agent_id=…&call_id={{call_id}})."""
    from .integrations import retell
    q = query or {}
    call = payload.get('call') if isinstance(payload.get('call'), dict) else {}
    name = payload.get('name') or tool_hint or q.get('tool') or ''
    args = payload.get('args')
    if not isinstance(args, dict):
        args = {k: v for k, v in payload.items() if k not in ('call', 'name')}
    has_t = bool(call.get('transcript_with_tool_calls') or call.get('transcript_object') or call.get('transcript'))
    turns = retell.normalise(call)['turns'] if has_t else None
    meta = {'call_id': call.get('call_id') or q.get('call_id'), 'agent_id': call.get('agent_id') or q.get('agent_id'),
            'start': call.get('start_timestamp'), 'from_number': call.get('from_number') or q.get('from_number'),
            'turns': turns, 'vars': call.get('retell_llm_dynamic_variables') or {},
            'shape': {'call_object': bool(call), 'transcript': has_t, 'turns': len(turns or []),
                      'args': sorted(args)[:20], 'agent_version': call.get('agent_version')}}
    return meta, [{'id': None, 'name': name, 'args': args}]


def vapi_calls(payload: dict) -> tuple[dict, list[dict]]:
    """Vapi tool-calls message: {"message": {"type": "tool-calls", "toolCallList": [...], "call": {...}}}."""
    msg = payload.get('message') if isinstance(payload.get('message'), dict) else payload
    call = msg.get('call') or {}
    items = msg.get('toolCallList') or [x.get('toolCall') for x in msg.get('toolWithToolCallList') or [] if x.get('toolCall')] or []
    out = []
    for tc in items:
        fn = tc.get('function') or {}
        a = fn.get('arguments', tc.get('arguments'))
        if isinstance(a, str):
            try:
                a = json.loads(a)
            except ValueError:
                a = {'raw': a}
        out.append({'id': tc.get('id'), 'name': fn.get('name') or tc.get('name') or '', 'args': a or {}})
    cust = msg.get('customer') or call.get('customer') or {}
    from .integrations import retell, vapi
    has_t = bool((msg.get('artifact') or {}).get('messages'))
    turns = retell.normalise(vapi.to_retell_call(msg))['turns'] if has_t else None
    meta = {'call_id': call.get('id'), 'agent_id': call.get('assistantId') or (msg.get('assistant') or {}).get('id'),
            'start': call.get('startedAt') or msg.get('startedAt') or call.get('createdAt'), 'from_number': cust.get('number'),
            'type': msg.get('type'), 'turns': turns,
            'vars': (call.get('assistantOverrides') or {}).get('variableValues') or {},
            'shape': {'call_object': bool(call), 'transcript': has_t, 'turns': len(turns or []), 'tool_calls': len(out),
                      'args': sorted({k for o in out for k in (o['args'] or {})})[:20]}}
    return meta, out


def _turns_from(transcript) -> list[dict] | None:
    """A transcript given as [{role, text}] (role user/caller/customer or agent/assistant/bot) or as 'Agent: …' lines."""
    if not transcript:
        return None
    if isinstance(transcript, str):
        from .integrations import retell
        return retell.normalise({'transcript': transcript})['turns'] or None
    out = []
    for t in transcript if isinstance(transcript, list) else []:
        if not isinstance(t, dict):
            continue
        role = str(t.get('role') or '').lower()
        text = (t.get('text') or t.get('content') or t.get('message') or t.get('en_text') or '').strip()
        if text and role in ('user', 'caller', 'customer', 'human'):
            out.append({'i': len(out), 'role': 'caller', 'text': text})
        elif text and role in ('agent', 'assistant', 'bot', 'ai'):
            out.append({'i': len(out), 'role': 'agent', 'text': text})
    return out or None


def generic_calls(payload: dict, tool_hint: str | None, query: dict | None = None) -> tuple[dict, list[dict]]:
    """Lignd's own protocol, for frameworks and platforms without a dedicated adapter (Pipecat, LiveKit, Bolna, Sarvam…):
    {"tool": "book_appointment", "args": {...},
     "call": {"id", "agent_id", "started_at", "from_number", "transcript": [{"role": "user"|"agent", "text"}] or "Agent: …"}}
    A bare argument object also works, with agent_id / call_id / tool as query parameters (Bolna's custom functions
    send only the templated arguments)."""
    q = query or {}
    wrapped = isinstance(payload.get('args'), dict) or 'tool' in payload
    call = payload.get('call') if isinstance(payload.get('call'), dict) else {}
    args = payload.get('args') if isinstance(payload.get('args'), dict) else \
        {k: v for k, v in payload.items() if k not in ('call', 'tool', 'name')} if not wrapped else {}
    name = payload.get('tool') or payload.get('name') or tool_hint or q.get('tool') or ''
    turns = _turns_from(call.get('transcript'))
    meta = {'call_id': call.get('id') or call.get('call_id') or q.get('call_id'), 'agent_id': call.get('agent_id') or q.get('agent_id'),
            'start': call.get('started_at') or call.get('start'), 'from_number': call.get('from_number') or q.get('from_number'),
            'turns': turns, 'shape': {'call_object': bool(call), 'transcript': bool(turns), 'turns': len(turns or []),
                                      'args': sorted(args)[:20], 'call_id': bool(call.get('id') or call.get('call_id') or q.get('call_id'))},
            # the Lignd client library asks "may I?" and runs the tool itself: never forward those
            'check_only': bool(payload.get('check_only')) or str(q.get('check_only', '')).lower() in ('1', 'true')}
    return meta, [{'id': None, 'name': name, 'args': args}]


def vocode_calls(payload: dict, tool_hint: str | None, query: dict | None = None) -> tuple[dict, list[dict]]:
    """Vocode external actions post {"payload": {...arguments}} signed with x-vocode-signature. The action URL is
    static, so the agent id (and the tool name, if it is not the action's) come as query parameters."""
    q = query or {}
    args = payload.get('payload') if isinstance(payload.get('payload'), dict) else {}
    meta = {'call_id': q.get('call_id'), 'agent_id': q.get('agent_id'), 'start': None, 'from_number': q.get('from_number'),
            'turns': None, 'shape': {'call_object': False, 'transcript': False, 'turns': 0, 'args': sorted(args)[:20],
                                     'call_id': bool(q.get('call_id'))}}
    return meta, [{'id': None, 'name': tool_hint or q.get('tool') or '', 'args': args}]


def verify_bearer(headers: dict, secret: str | None) -> bool:
    import hmac as _h
    if not secret:
        return False
    auth = {k.lower(): v for k, v in headers.items()}.get('authorization', '')
    tok = auth[7:].strip() if auth.lower().startswith('bearer ') else auth.strip()
    return bool(tok) and _h.compare_digest(tok, secret)


def verify_vocode(headers: dict, body: bytes, secret: str | None) -> bool:
    """Vocode: base64(HMAC-SHA256(base64decode(secret), raw body)) in x-vocode-signature."""
    import base64, hashlib, hmac as _h
    sig = {k.lower(): v for k, v in headers.items()}.get('x-vocode-signature')
    if not secret or not sig:
        return False
    try:
        want = base64.b64encode(_h.new(base64.b64decode(secret), body, hashlib.sha256).digest()).decode()
    except (ValueError, TypeError):
        return False
    return _h.compare_digest(want, sig.strip())


def instruction(d: dict) -> str:
    """What the agent reads back as the tool result when Lignd blocks or short-circuits a call."""
    if d['decision'] == 'already_done':
        return json.dumps({'status': 'already_booked', 'lignd': d['reasons'][0], 'say_to_caller': d['say']})
    return json.dumps({'status': 'not_done', 'lignd': 'This action was not carried out: ' + '; '.join(d['reasons']) +
                       '. Do not tell the caller it was done.', 'say_to_caller': d['say']})


# ----------------------------------------------------------------- the handler
def _post(url: str, body: bytes, headers: dict, timeout: int):
    return httpx.post_raw(url, body, headers, timeout)


def secrets_token() -> str:
    import secrets
    return secrets.token_hex(6)


def _refuse(platform: str, calls: list[dict], code: int, msg: str):
    # Vapi ignores any status other than 200 and reports "no result", so errors go in each result's `error`.
    if platform == 'vapi':
        return 200, {'results': [{'toolCallId': c['id'], 'error': msg} for c in calls]}
    if platform == 'vocode':   # Vocode needs {"result": {...}} on a 2xx to pass anything useful to the agent
        return 200, {'result': {'status': 'error', 'lignd': msg}, 'agent_message': SAY['error']}
    return code, {'error': msg}


def handle(db: Database, agency: dict, platform: str, payload: dict, raw: bytes, headers: dict, *,
           tool_hint: str | None = None, forward=None, query: dict | None = None) -> tuple[int, object]:
    """Decide every tool call in one request and build the platform's response. Returns (status, json)."""
    forward = forward or _post
    parse = {'retell': lambda: retell_calls(payload, tool_hint, query), 'vapi': lambda: vapi_calls(payload),
             'generic': lambda: generic_calls(payload, tool_hint, query), 'vocode': lambda: vocode_calls(payload, tool_hint, query)}
    meta, calls = parse[platform]()
    if platform == 'vapi' and meta.get('type') not in (None, 'tool-calls'):
        return 200, {'status': 'ignored', 'event': meta.get('type')}
    client = db.one('SELECT * FROM clients WHERE agency_id=? AND retell_agent_id=?', agency['id'], str(meta.get('agent_id') or ''))
    if not client:
        return _refuse(platform, calls, 404, 'agent not registered to a client in Lignd' if meta.get('agent_id') else
                       'no agent id in the request: send the call object, or add ?agent_id= to the URL')
    cfg = config_for(client)
    if cfg['mode'] == 'off':
        return _refuse(platform, calls, 409, 'the Lignd gate is off for this client; turn it on before routing tools here')
    tz = client['timezone']
    try:
        call_start = to_utc(meta['start'], tz) if meta.get('start') else None
    except (ValueError, TypeError):
        call_start = None
    # without a call id, decisions cannot be tied across requests: each request is its own call
    ref = f"{platform}:{meta.get('call_id')}" if meta.get('call_id') else f"{platform}:nocall:{secrets_token()}"
    from . import binding
    vs = intervals(db, client['id'])
    b = binding.resolve(vs, call_start or now(), config.BINDING_EPSILON_S)
    mv = b.primary
    body = mv.j('body') if mv else None
    decided = []
    seed_ids = ids_in(meta.get('vars') or {})     # ids the platform looked up before the call started
    for tc in calls:
        t0 = time.perf_counter()
        prior = [dict(loads(r['detail'], {}), decision=r['decision'], capability=r['capability'])
                 for r in db.all('SELECT * FROM gate_decisions WHERE client_id=? AND call_ref=? ORDER BY id', client['id'], ref)]
        prior += [x['d'] for x in decided]
        had_read = any('ids_seen' in pr for pr in prior)
        verified = set(seed_ids) | {i for pr in prior for i in (pr.get('ids_seen') or [])}
        verified_ids = verified if (had_read or seed_ids) else None
        try:
            if body is None:
                d = {'decision': 'block' if cfg['fail'] == 'closed' else 'allow', 'capability': tool_capability({'name': tc['name']}),
                     'kind': 'no_manifest', 'reasons': ['No approved manifest was in force when this call started'],
                     'notes': [], 'rule': {}, 'say': SAY['no_manifest']}
            else:
                d = decide(body, tc['name'], tc['args'], call_start=call_start, prior=prior, tz=tz, cfg=cfg,
                           calendar_lookup=lambda start, args: _calendar_has(db, client, start, args, meta),
                           turns=meta.get('turns'), verified_ids=verified_ids)
        except Exception as e:  # never let a bug in the gate silently decide; apply the client's fail mode
            d = {'decision': 'block' if cfg['fail'] == 'closed' else 'allow', 'capability': tool_capability({'name': tc['name']}),
                 'kind': 'error', 'reasons': [f'Lignd could not check this action ({type(e).__name__})'], 'notes': [], 'rule': {}, 'say': SAY['error']}
        d['decided_ms'] = round((time.perf_counter() - t0) * 1000, 2)
        enforced = d['decision']
        if cfg['mode'] == 'shadow' and d['decision'] != 'allow':
            enforced = 'allow'          # shadow: record what would have happened, change nothing
        decided.append({'tc': tc, 'd': d, 'enforced': enforced})
    # v2: durable operation identity for every write about to be forwarded
    for x in decided:
        if x['d'].get('decision') == 'already_done' and x['d'].get('capability') in ACTIONS:
            # the calendar read behind this answer is the reconciliation: the earlier attempt did land
            key = operation_key(ref, x['d'], x['tc']['args'])
            db.run("UPDATE gate_operations SET state='succeeded', last_error='reconciled: found on read', updated_at=? "
                   "WHERE client_id=? AND operation_key=? AND state<>'succeeded'", iso(now()), client['id'], key)
            x['d']['operation'] = 'reconciled_succeeded'
        has_dest = bool((cfg.get('forward') or {}).get(x['tc']['name']) or cfg.get('default_forward'))
        if x['enforced'] == 'allow' and not meta.get('check_only') and has_dest:
            # only writes Lignd itself forwards get an operation; with no forward URL the agency's server acts
            ans = _op_begin(db, client, ref, x, mv, cfg, meta)
            if ans is not None and cfg['mode'] == 'enforce':
                x['enforced'] = 'answered'
                x['answer'] = ans
    # forward the allowed calls to the agency's own tool server
    results, status_out, fwd_info = {}, 200, {}
    allowed = [x for x in decided if x['enforced'] == 'allow']
    if platform != 'vapi':
        x = decided[0]
        if x['enforced'] == 'allow':
            url = None if meta.get('check_only') else (cfg['forward'].get(x['tc']['name']) or cfg['default_forward'])
            if url:
                code, resp, info = _do_forward(forward, url, raw, headers, cfg)
                fwd_info[0] = info
                _op_end(db, client, x, code, resp, info)
                status_out, out = code, resp
                x['d']['ids_seen'] = sorted(ids_in(resp))[:40]   # what this tool returned, for the next call's id check
                if platform == 'vocode' and code >= 400:   # Vocode turns non-2xx into a vague "try again later"
                    status_out, out = 200, {'result': {'status': 'error', 'lignd': f'The action was allowed but the tool server answered {code}'},
                                            'agent_message': SAY['error']}
                elif code < 400:
                    unconf = _read_back(db, client, x['d'], x['tc']['args'], meta, cfg, body, x['tc']['name'])
                    if unconf:
                        status_out = 200
                        out = {'result': unconf, 'agent_message': unconf['say_to_caller']} if platform == 'vocode' else unconf
            else:
                out = {'status': 'allowed', 'lignd': 'Allowed by the approved manifest', 'notes': x['d'].get('notes', [])}
                if platform == 'vocode':
                    out = {'result': out}
        elif x['enforced'] == 'answered':
            out = x['answer']
            if platform == 'vocode':
                out = {'result': out, 'agent_message': out['say_to_caller']}
        else:
            out = json.loads(instruction({**x['d'], 'decision': x['enforced']}))
            if platform == 'vocode':
                out = {'result': out, 'agent_message': out['say_to_caller']}
    else:
        if allowed:
            urls = {cfg['forward'].get(x['tc']['name']) or cfg['default_forward'] for x in allowed}
            urls.discard(None)
            if len(urls) == 1:
                url = urls.pop()
                fwd_raw = raw
                if len(allowed) != len(decided):  # forward only what was allowed
                    fwd_raw = _vapi_subset(payload, {x['tc']['id'] for x in allowed})
                code, resp, info = _do_forward(forward, url, fwd_raw, headers, cfg)
                for i, x in enumerate(decided):
                    if x['enforced'] == 'allow':
                        fwd_info[i] = info
                        r1 = next((r for r in (resp.get('results') if isinstance(resp, dict) else None) or []
                                   if r.get('toolCallId') == x['tc']['id']), None)
                        _op_end(db, client, x, code if r1 is None or not r1.get('error') else 500, r1 or resp, info)
                for r in (resp.get('results') if isinstance(resp, dict) else None) or []:
                    results[r.get('toolCallId')] = r
                if code >= 400 or not isinstance(resp, dict) or 'results' not in resp:
                    for x in allowed:
                        results.setdefault(x['tc']['id'], {'toolCallId': x['tc']['id'],
                                                           'error': f'The action was allowed but the tool server answered {code}'})
            elif urls:
                for i, x in enumerate(decided):
                    if x['enforced'] != 'allow':
                        continue
                    url = cfg['forward'].get(x['tc']['name']) or cfg['default_forward']
                    code, resp, info = _do_forward(forward, url, _vapi_subset(payload, {x['tc']['id']}), headers, cfg)
                    fwd_info[i] = info
                    _op_end(db, client, x, code, resp, info)
                    for r in (resp.get('results') if isinstance(resp, dict) else None) or []:
                        results[r.get('toolCallId')] = r
                    if code >= 400 or not isinstance(resp, dict) or 'results' not in resp:
                        results.setdefault(x['tc']['id'], {'toolCallId': x['tc']['id'],
                                                           'error': f'The action was allowed but the tool server answered {code}'})
        merged = []
        for x in decided:
            tid = x['tc']['id']
            if x['enforced'] == 'allow':
                r = results.get(tid)
                if r is not None:
                    x['d']['ids_seen'] = sorted(ids_in(r))[:40]
                    if not r.get('error'):
                        unconf = _read_back(db, client, x['d'], x['tc']['args'], meta, cfg, body, x['tc']['name'])
                        if unconf:
                            r = {'toolCallId': tid, 'result': json.dumps(unconf)}
                merged.append(r or {'toolCallId': tid, 'result': json.dumps({'status': 'allowed', 'lignd': 'Allowed by the approved manifest'})})
            elif x['enforced'] == 'answered':
                merged.append({'toolCallId': tid, 'result': json.dumps(x['answer'])})
            else:
                merged.append({'toolCallId': tid, 'result': instruction({**x['d'], 'decision': x['enforced']})})
        out = {'results': merged}
    # record every decision, append-only
    for i, x in enumerate(decided):
        d = x['d']
        info = fwd_info.get(i) or {}
        detail = {k: d.get(k) for k in ('start_at', 'notes', 'say', 'decided_ms', 'heard', 'ids_seen', 'flag',
                                        'verify_write', 'operation') if d.get(k) is not None}
        detail['shape'] = meta.get('shape')
        detail.update(enforced=x['enforced'], mode=cfg['mode'], forwarded_to=info.get('url'), forward_status=info.get('status'),
                      forward_ms=info.get('ms'), forward_error=info.get('error'))
        db.insert('gate_decisions', agency_id=agency['id'], client_id=client['id'], call_ref=ref, platform=platform,
                  tool_call_id=x['tc']['id'], tool_name=x['tc']['name'][:120], capability=d.get('capability') or '',
                  args=dumps(_redact(x['tc']['args'])), decision=d['decision'], kind=d.get('kind'),
                  reasons=dumps(d.get('reasons') or []), rule=dumps(d.get('rule') or {}),
                  manifest_version_id=mv['id'] if mv else None, manifest_sha256=mv['sha256'] if mv else None,
                  detail=dumps(detail), at=iso(now()))
    return status_out, out


# ----------------------------------------------------------------- durable operations (v2)
# A database constraint protects Lignd's own rows; it cannot undo a booking another system already made. So every
# forwarded write gets a durable identity and a state, and a write whose outcome was lost is reconciled with a read
# before anything is retried. Where the destination has no idempotency key, Lignd does not promise exactly-once:
# it promises never to retry blindly.
OP_STATES = ('reserved', 'forwarding', 'succeeded', 'failed', 'outcome_unknown')


def operation_key(ref: str, d: dict, args: dict) -> str:
    ident = {'ref': ref, 'cap': d.get('capability'), 'start': d.get('start_at'),
             'appt': _first(args, APPT_KEYS), 'contact': _first(args, CONTACT_KEYS)}
    return crypto.sha256_hex(crypto.canonical(ident))[:32]


def _op_begin(db: Database, client: dict, ref: str, x: dict, mv, cfg: dict, meta: dict) -> dict | None:
    """Reserve the operation, or return the answer the agent should get instead of a second forward."""
    d, args = x['d'], x['tc']['args']
    if d.get('capability') not in ACTIONS:
        return None
    key = operation_key(ref, d, args)
    rh = crypto.sha256_hex(crypto.canonical(args if isinstance(args, dict) else {'raw': str(args)}))
    t = iso(now())
    op = db.one('SELECT * FROM gate_operations WHERE client_id=? AND operation_key=?', client['id'], key)
    x['op_key'] = key
    if op is None:
        try:
            db.insert('gate_operations', agency_id=client['agency_id'], client_id=client['id'], call_ref=ref, operation_key=key,
                      tool_call_id=x['tc'].get('id'), capability=d['capability'], target=None, request_hash=rh,
                      start_at=d.get('start_at'), manifest_version_id=mv['id'] if mv else None, state='forwarding',
                      attempt_count=0, created_at=t, updated_at=t)
        except Exception:      # a concurrent request reserved it first
            d['operation'] = 'in_progress'
            return {'status': 'in_progress', 'lignd': 'The same action is already being carried out on this call. Do not repeat it.',
                    'say_to_caller': SAY['operation_in_progress']}
        d['operation'] = 'reserved'
        return None
    if op['state'] == 'succeeded':
        d['operation'] = 'already_succeeded'
        return {'status': 'already_booked', 'lignd': 'This exact action already succeeded on this call; it was not sent again.',
                'say_to_caller': "You're all set, that's already done."}
    if op['state'] in ('forwarding', 'reserved') and op['updated_at'] > iso(now() - _in_flight_window(cfg)):
        # the first request is still on its way to the tool server: a second copy must wait, not race it
        d['operation'] = 'in_progress'
        return {'status': 'in_progress', 'lignd': 'The same action is already being carried out on this call. Do not repeat it.',
                'say_to_caller': SAY['operation_in_progress']}
    if op['state'] in ('outcome_unknown', 'forwarding', 'reserved'):
        # the first attempt may have worked: look before trying again
        landed = None
        if d.get('start_at') and d['capability'] in ('book', 'reschedule'):
            try:
                landed = _calendar_has(db, client, datetime.fromisoformat(d['start_at']), args, meta)
            except (TypeError, ValueError):
                landed = None
        if landed is True:
            db.update('gate_operations', {'id': op['id']}, state='succeeded', updated_at=t, last_error='reconciled: found on read')
            d['operation'] = 'reconciled_succeeded'
            return {'status': 'already_booked', 'lignd': 'The earlier attempt did go through (a calendar read found it); it was not sent again.',
                    'say_to_caller': "You're all set, that's already booked."}
        if landed is None:
            d['operation'] = 'unknown_not_retried'
            return {'status': 'unverified', 'lignd': ('An earlier attempt at this action may already have gone through and the records '
                                                      'could not be read to check, so it was not sent again. Do not tell the caller it is '
                                                      'confirmed; a team member will confirm it.'),
                    'say_to_caller': SAY['operation_unknown']}
        d['operation'] = 'reconciled_missing_retry'
    else:
        d['operation'] = 'retry_after_failure'
    db.update('gate_operations', {'id': op['id']}, state='forwarding', updated_at=t)
    return None


def _in_flight_window(cfg: dict) -> timedelta:
    """How long a forwarded write may still be on its way: the forward timeout plus a margin."""
    try:
        return timedelta(seconds=float(cfg.get('timeout_s') or 8) * 2 + 5)
    except (TypeError, ValueError):
        return timedelta(seconds=21)


def _op_end(db: Database, client: dict, x: dict, code, resp, info):
    key = x.get('op_key')
    if not key:
        return
    if info.get('status') is None:            # timeout / connection lost: the destination may have acted
        state = 'outcome_unknown'
    elif code < 400 and not (isinstance(resp, dict) and resp.get('error')):
        state = 'succeeded'
    else:
        state = 'failed'
    ref = None
    if state == 'succeeded':
        ids = sorted(ids_in(resp))
        ref = ids[0] if ids else None
    db.run('UPDATE gate_operations SET state=?, attempt_count=attempt_count+1, downstream_reference=COALESCE(?, downstream_reference), '
           'last_error=?, target=?, updated_at=? WHERE client_id=? AND operation_key=?',
           state, ref, (info.get('error') or (f'HTTP {code}' if state == 'failed' else None)), info.get('url'), iso(now()),
           client['id'], key)
    x['d']['operation'] = state


def _do_forward(forward, url, raw, headers, cfg):
    keep = {k: v for k, v in headers.items() if k.lower() in ('content-type', 'authorization', 'x-retell-signature',
                                                               'x-vapi-secret', 'x-signature', 'x-timestamp', 'x-vocode-signature', 'user-agent')}
    keep.setdefault('content-type', 'application/json')
    t0 = time.perf_counter()
    try:
        code, text = forward(url, raw, keep, cfg['timeout_s'])
        ms = round((time.perf_counter() - t0) * 1000, 1)
        try:
            resp = json.loads(text) if text else {}
        except ValueError:
            resp = text
        return code, resp, {'url': url, 'status': code, 'ms': ms}
    except Exception as e:
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return 502, {'error': 'the agency tool server did not answer', 'lignd': 'The action was allowed but could not be carried out'}, \
            {'url': url, 'status': None, 'ms': ms, 'error': type(e).__name__}


def _vapi_subset(payload: dict, keep_ids: set) -> bytes:
    p = copy.deepcopy(payload)
    msg = p.get('message') if isinstance(p.get('message'), dict) else p
    if msg.get('toolCallList'):
        msg['toolCallList'] = [t for t in msg['toolCallList'] if t.get('id') in keep_ids]
    if msg.get('toolWithToolCallList'):
        msg['toolWithToolCallList'] = [t for t in msg['toolWithToolCallList'] if (t.get('toolCall') or {}).get('id') in keep_ids]
    return json.dumps(p).encode()


def _read_back(db: Database, client: dict, d: dict, args: dict, meta: dict, cfg: dict,
               body: dict | None = None, tool_name: str = '') -> dict | None:
    """Read-after-write: the booking write was carried out, so read the calendar back before the agent is
    allowed to tell the caller it is confirmed. Returns a replacement tool result when the appointment is not
    there or the calendar could not be read (v2), or None when it is there.

    The write has already happened downstream, so this never says "not done": it says Lignd could not confirm it.
    """
    if cfg.get('verify_write') != 'on' or d.get('capability') not in ('book', 'reschedule') or not d.get('start_at'):
        return None
    try:
        start = datetime.fromisoformat(d['start_at'])
    except (TypeError, ValueError):
        return None
    landed = _calendar_has(db, client, start, args, meta)
    d['verify_write'] = {True: 'found', False: 'missing', None: 'unreadable'}[landed]
    if landed is True:
        return None
    if landed is None:
        # v2: v1 handed the agent the tool's own success here. Lignd could not look, so it cannot confirm.
        say = (tool_spec(body or {}, tool_name).get('blocked_replies') or {}).get('calendar_unreadable') or SAY['calendar_unreadable']
        return {'status': 'unverified', 'say_to_caller': say,
                'lignd': ('The action was sent, but the calendar could not be read back, so Lignd cannot confirm it. '
                          'Do not tell the caller it is confirmed; tell them a team member will confirm it.')}
    reason = ('The action was carried out, but reading the calendar back straight afterwards did not find the '
              'appointment. Do not tell the caller it is confirmed.')
    say = (tool_spec(body or {}, tool_name).get('blocked_replies') or {}).get('calendar_unverified') or SAY['calendar_unverified']
    return {'status': 'unconfirmed', 'lignd': reason, 'say_to_caller': say}


def _calendar_has(db: Database, client: dict, start: datetime, args: dict, meta: dict) -> bool | None:
    """Read-only: does a live appointment already exist at this start for this caller?"""
    from .integrations.highlevel import crm_for
    try:
        crm = crm_for(db, client)
        contacts = []
        cid = _first(args, CONTACT_KEYS)
        if cid:
            contacts.append(str(cid))
        phone = _first(args, PHONE_KEYS) or meta.get('from_number')
        if phone:
            contacts += [c for c in crm.contacts_by_phone(str(phone)) if c not in contacts]
        if not contacts:
            return None
        want_cal = _first(args, ('calendarId', 'calendar_id', 'calendar'))
        for c in contacts:
            for a in crm.contact_appointments(c):
                if a.get('start_at') != iso(start) or (a.get('status') or '') in ('cancelled', 'canceled', 'deleted'):
                    continue
                # v2: an appointment at the same time on a different calendar is not this booking
                if want_cal and a.get('calendar_id') and str(a['calendar_id']) != str(want_cal):
                    continue
                return True
        return False
    except Exception:
        return None


def _redact(args: dict) -> dict:
    from .pipeline import redact_obj
    return redact_obj(args)


# ----------------------------------------------------------------- reading decisions back
def decisions_for_call(db: Database, client_id: int, platform_call_id: str) -> list[dict]:
    rows = db.all('SELECT * FROM gate_decisions WHERE client_id=? AND call_ref IN (?,?) ORDER BY id',
                  client_id, f'retell:{platform_call_id}', f'vapi:{platform_call_id}')
    return [dict(r, reasons_l=loads(r['reasons'], []), detail_d=loads(r['detail'], {}), args_d=loads(r['args'], {})) for r in rows]


def summary(db: Database, client_id: int, days: int = 30) -> dict:
    since = iso(now() - timedelta(days=days))
    rows = db.all('SELECT decision, kind, detail FROM gate_decisions WHERE client_id=? AND at>=?', client_id, since)
    out = {'checked': len(rows), 'allowed': 0, 'blocked': 0, 'already_done': 0, 'would_block': 0, 'flagged': 0, 'by_kind': {}}
    for r in rows:
        det = loads(r['detail'], {})
        if r['decision'] == 'block' and det.get('enforced') == 'allow':
            out['would_block'] += 1
        elif r['decision'] == 'block':
            out['blocked'] += 1
        elif r['decision'] == 'already_done':
            out['already_done'] += 1
        elif r['decision'] == 'flag':       # something the agent said, noticed by the plugin after the fact
            out['flagged'] += 1
            out['checked'] -= 1
        else:
            out['allowed'] += 1
        if r['decision'] != 'allow':
            out['by_kind'][r['kind'] or 'other'] = out['by_kind'].get(r['kind'] or 'other', 0) + 1
    return out
