"""The owner's view of a finding: what happened, in plain words, what it is worth, and where to fix it.

A finding's `type` and `rule` are Lignd's own vocabulary; an agency owner does not think in
`verify.reschedule_leftovers`. This module maps each finding onto one of a handful of categories an
owner already has a mental model for, writes the one-line summary deterministically from what was
actually recorded, and puts a money figure on the categories that cost a booking.

Nothing here reads the network or invents a fact: every sentence is built from the finding's own
stored payload, so the same finding always reads the same way.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from .db import Database, iso, loads, now

# Owner-facing buckets, in the order they are shown.
CATEGORIES = {
    'double_booking': 'Double-booked slots',
    'unconfirmed_booking': 'Bookings we could not confirm',
    'missed_sms': 'Missed texts and emails',
    'missed_callback': 'Missed callbacks',
    'stale_contact': 'Contact details not updated',
    'dropped_request': 'Callers who got nothing',
    'wrong_info': 'Wrong or unapproved things said',
    'agent_changed': 'Agent changed since approval',
    'needs_correction': 'Callers to ring back about a change',
}
# Which categories cost the business a booking. The rest are risk, not lost revenue, and are
# deliberately worth nothing, so the money figure on a report cannot be inflated by rule noise.
COSTS_A_BOOKING = ('double_booking', 'unconfirmed_booking', 'missed_sms', 'missed_callback', 'dropped_request')
# ...and only while it is actually at risk. A promise that was kept, or one still being checked, is worth
# nothing, so "dollars at risk" can never be inflated by counting bookings that landed.
AT_RISK_STATES = ('contradicted', 'confirmed', 'open')
DEFAULT_JOB_VALUE_CENTS = 35000      # $350, the placeholder until the agency sets the location's own figure

_BY_TYPE = {
    'booking': 'unconfirmed_booking',
    'duplicate_effect': 'double_booking',
    'retry_risk': 'double_booking',
    'message_promised': 'missed_sms',
    'callback_promised': 'missed_callback',
    'contact_update': 'stale_contact',
    'incomplete_request': 'dropped_request',
    'missed_handoff': 'dropped_request',
    'missed_escalation': 'dropped_request',
    'false_success': 'dropped_request',
    'agent_drift': 'agent_changed',
    'config_drift': 'agent_changed',
    'fact_superseded': 'needs_correction',
}


def categorize(f: dict) -> str:
    """The owner-facing bucket for one finding."""
    t = f['type']
    if t == 'booking':
        # a reschedule that left the old appointment active is the double-booking case, not a missing one
        if 'holds both' in (f.get('reason') or '') or 'still active' in (f.get('reason') or ''):
            return 'double_booking'
        return 'unconfirmed_booking'
    return _BY_TYPE.get(t, 'wrong_info')


def _local(ts: str | None, tz: str) -> str:
    if not ts:
        return 'an unknown time'
    try:
        return datetime.fromisoformat(ts).astimezone(ZoneInfo(tz)).strftime('%a %-d %b, %-I:%M %p')
    except (TypeError, ValueError):
        return 'an unknown time'


def _fact(key, value) -> str:
    from .facts import fmt
    try:
        return fmt(key or '', value)
    except (TypeError, ValueError, KeyError):
        return str(value)


def _cap(sentence: str) -> str:
    return (sentence[:1].upper() + sentence[1:]) if sentence else sentence


def _caller(p: dict) -> str:
    phone = str(p.get('caller_phone') or '')
    if len(phone) >= 4:
        return f'the caller on …{phone[-4:]}'
    cid = str(p.get('contact_id') or '')
    return f'contact {cid[:10]}' if cid else 'the caller'


def summary(f: dict, tz: str) -> str:
    """One plain sentence an agency owner can act on, built only from what was recorded."""
    p = loads(f['promised'], {}) or {}
    who, when = _caller(p), _local(f.get('appointment_at') or p.get('start_at'), tz)
    cat, state = categorize(f), f['state']
    if cat == 'double_booking':
        return _cap(f'{who} holds two appointments after a reschedule — one of them is {when}')
    if cat == 'unconfirmed_booking':
        if state == 'contradicted':
            return _cap(f'the agent told {who} they were booked for {when}, but the calendar does not show it')
        if state == 'verified':
            return _cap(f'booking for {who} at {when} is in the calendar')
        if state == 'unknown':
            return _cap(f'could not check the booking for {who} at {when}: '
                        f'{(f.get("reason") or "").lower() or "not enough evidence"}')
        return _cap(f'booking for {who} at {when} is still being checked')
    if cat == 'missed_sms':
        ch = str(p.get('channel') or 'sms').replace('sms', 'text')
        if state == 'contradicted':
            return _cap(f'the agent promised {who} a {ch} and none was sent')
        if state == 'verified':
            return _cap(f'the {ch} promised to {who} was sent')
        if state == 'unknown':
            return _cap(f'could not tell whether the {ch} promised to {who} was sent')
        return _cap(f'checking whether the {ch} promised to {who} was sent')
    if cat == 'missed_callback':
        due = _local(p.get('due_at'), tz)
        if state == 'contradicted':
            return _cap(f'the agent promised {who} a callback by {due} and no task was created')
        if state == 'verified':
            return _cap(f'the callback promised to {who} was logged, due {due}')
        if state == 'unknown':
            return _cap(f'could not tell whether the callback promised to {who} was logged, due {due}')
        return _cap(f'checking the callback promised to {who}, due {due}')
    if cat == 'stale_contact':
        field = p.get('field') or 'contact details'
        if state == 'contradicted':
            return _cap(f'the agent said it would update {field} for {who} and the record is unchanged')
        if state == 'verified':
            return _cap(f'{field} was updated for {who} as promised')
        if state == 'unknown':
            return _cap(f'could not tell whether {field} was updated for {who}')
        return _cap(f'checking the {field} update promised for {who}')
    if cat == 'dropped_request':
        return _cap(f'{who} asked for something and the call ended with no booking, transfer or callback')
    if cat == 'needs_correction':
        return _cap(f"{who} was told the {p.get('label') or 'details'} is "
                    f"{_fact(p.get('fact'), p.get('old'))}, which changed to {_fact(p.get('fact'), p.get('new'))} "
                    f"in v{p.get('changed_in_version')} — the agent was right at the time")
    if cat == 'agent_changed':
        return _cap(f['reason'] or 'the live agent no longer matches the approved manifest')
    return _cap(f['reason'] or 'the agent did something the manifest does not allow')


def confidence(f: dict) -> str:
    """How sure Lignd is. Only `high` belongs in a headline number on a client's report."""
    if f.get('review_status') == 'required' or f.get('held_state'):
        return 'medium'                      # one reader produced it; a person has not accepted it yet
    if f['state'] in ('confirmed', 'contradicted', 'verified'):
        return 'high'
    if f['state'] in ('unknown', 'needs_review'):
        return 'low'
    return 'medium'


def potential_cents(f: dict, client: dict) -> int:
    """What this finding would cost the business if it stands, whatever state it is in now.

    This is the figure stored on the row, so it does not have to be rewritten every time a finding
    moves. Whether it counts today is a question about the state, and that is `value_cents` below.
    """
    if categorize(f) not in COSTS_A_BOOKING:
        return 0
    v = client.get('avg_job_value_cents') if hasattr(client, 'get') else None
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return DEFAULT_JOB_VALUE_CENTS


def value_cents(f: dict, client: dict) -> int:
    """What this finding is costing right now: nothing once it is verified, waived or superseded."""
    return potential_cents(f, client) if f['state'] in AT_RISK_STATES else 0


def crm_url(f: dict, client: dict) -> str | None:
    """Deep link to the record in the agency's CRM, so a fix is one click from the finding."""
    loc, p = client.get('hl_location_id'), loads(f['promised'], {}) or {}
    cid = p.get('contact_id')
    if not loc or not cid:
        return None
    return f'https://app.gohighlevel.com/v2/location/{loc}/contacts/detail/{cid}'


def pattern_signature(f: dict) -> str:
    """A stable key for "this kind of finding on this client", so dismissing one can suppress the rest."""
    r = loads(f['rule'], {}) or {}
    p = loads(f['promised'], {}) or {}
    parts = [categorize(f), f['type'], str(r.get('field') or ''), str(r.get('value') or ''), str(p.get('action') or '')]
    return ':'.join(x for x in parts if x)


# --------------------------------------------------------------- suppression
def suppress(db: Database, f: dict, *, by: str, reason: str = '') -> str:
    """Record that this client treats this pattern as normal. Later findings matching it open dismissed."""
    sig = pattern_signature(f)
    if not db.one('SELECT 1 FROM finding_suppressions WHERE client_id=? AND pattern_sig=?', f['client_id'], sig):
        db.insert('finding_suppressions', agency_id=f['agency_id'], client_id=f['client_id'],
                  category=categorize(f), pattern_sig=sig, reason=reason[:300], created_by=by, created_at=iso(now()))
    return sig


def unsuppress(db: Database, client_id: int, sig: str):
    db.run('DELETE FROM finding_suppressions WHERE client_id=? AND pattern_sig=?', client_id, sig)


def suppressions(db: Database, client_id: int) -> list[dict]:
    return db.all('SELECT * FROM finding_suppressions WHERE client_id=? ORDER BY created_at DESC', client_id)


def is_suppressed(db: Database, client_id: int, sig: str) -> bool:
    return bool(sig and db.one('SELECT 1 FROM finding_suppressions WHERE client_id=? AND pattern_sig=?', client_id, sig))


def stamp_for(db: Database, client: dict, *, ftype: str, state: str, reason: str,
              rule: dict | None = None, promised: dict | None = None) -> dict:
    """The owner-facing columns for a finding about to be created.

    A client that has muted this pattern gets the finding dismissed on arrival -- but only when it would
    have opened in `open`, which is the rule and transcript findings. A record finding starts in `pending`
    and drives the verification workflow, so muting must never touch its state.
    """
    from .db import dumps
    f = {'type': ftype, 'state': state, 'reason': reason or '', 'rule': dumps(rule or {}),
         'promised': dumps(promised or {}), 'client_id': client['id'], 'agency_id': client['agency_id']}
    sig = pattern_signature(f)
    out = {'category': categorize(f), 'value_cents': potential_cents(f, client), 'pattern_sig': sig}
    if state == 'open' and is_suppressed(db, client['id'], sig):
        out['state'] = 'dismissed'
        out['dismissed_reason'] = 'not_a_problem'
    return out


def restamp(f: dict, state: str, reason: str, client: dict) -> dict:
    """The owner-facing columns after a verification moved the finding on. Reading the records can change
    what a finding *is*: a reschedule whose old appointment is still active becomes a double booking."""
    after = dict(f, state=state, reason=reason)
    return {'category': categorize(after), 'value_cents': potential_cents(after, client),
            'pattern_sig': pattern_signature(after)}


# --------------------------------------------------------------- the view
def enrich(f: dict, client: dict) -> dict:
    """The finding as an owner reads it. `f` is a findings row, `client` its client row."""
    tz = client.get('timezone') or 'UTC'
    cat = categorize(f)
    return {'id': f['id'], 'category': cat, 'category_label': CATEGORIES[cat], 'summary': summary(f, tz),
            'confidence': confidence(f), 'value_cents': value_cents(f, client), 'crm_url': crm_url(f, client),
            'pattern_sig': pattern_signature(f), 'state': f['state'], 'type': f['type'],
            'severity': f['severity'], 'call_id': f['call_id'], 'created_at': f['created_at'],
            'appointment_at': f.get('appointment_at')}


def money(cents: int) -> str:
    return f'${cents // 100:,}' if cents % 100 == 0 else f'${cents / 100:,.2f}'
