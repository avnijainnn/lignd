"""Outcome verification against fresh record reads (bookings and promised texts),
with the execution ledger counting side effects per commitment.

States: pending -> verified | contradicted | unknown, plus superseded and waived. A result that only one reader
produced is held as needs_review (verdict kept in held_state) until a person accepts it.
Only a fresh read that matches contact, calendar, start time and status can
verify. Every read is stored as an immutable observation.
"""
from __future__ import annotations

from datetime import timedelta

from .db import Database, dumps, iso, loads, now, parse_iso
from .integrations.records import source_key
from .integrations.highlevel import CRMError, crm_for

ACTIVE = {'booked', 'confirmed', 'new', 'showed', 'scheduled'}
CANCELLED = {'cancelled', 'canceled'}
INACTIVE = CANCELLED | {'noshow', 'invalid'}
FINAL_STATES = {'verified', 'superseded', 'waived'}


def read_schedule(call_end, appt_at, reads_min: list[int]) -> list[tuple[str, object]]:
    """2 / 15 / 60 minutes after call end; compressed when the appointment is close."""
    out, seen = [], set()
    for m in reads_min:
        at = call_end + timedelta(minutes=m)
        if appt_at is not None and at > appt_at - timedelta(minutes=10):
            at = max(call_end + timedelta(minutes=1), appt_at - timedelta(minutes=10))
        key = at.replace(second=0, microsecond=0)
        if key in seen:
            continue
        seen.add(key)
        out.append((f'{m}m', at))
    return out


def schedule_reads(db: Database, finding: dict, call_end, appt_at, reads_min):
    plan = read_schedule(call_end, appt_at, reads_min)
    for i, (stage, at) in enumerate(plan):
        st = 'final' if i == len(plan) - 1 else stage
        db.insert('jobs', agency_id=finding['agency_id'], kind='recheck', ref_id=finding['id'], stage=st, run_at=iso(at))
    return plan


def compare(promised: dict, rec: dict | None, calendars: list[str], call_end=None) -> tuple[bool, str, bool]:
    """(match, reason, treat_as_unknown).

    The third value asks for `unknown` rather than `contradicted`: Lignd could not tell, so a person should look.
    It is set when the record is missing the fields needed to judge, and when the business itself changed the
    appointment after the call ended -- the agent may well have booked the right slot and the clinic moved it since,
    and calling that a broken promise is the fastest way to lose a client's trust in the whole report.
    """
    action = promised.get('action') or 'book'
    if rec is None:
        if action == 'cancel':
            return False, 'The original appointment could not be read to confirm its cancellation', True
        return False, 'Appointment not found in the calendar', False
    if action == 'cancel':
        if not promised.get('appointment_id') or rec.get('id') != promised['appointment_id']:
            return False, 'The appointment targeted by the cancellation is unclear', True
        if not rec.get('contact_id') or not rec.get('calendar_id'):
            return False, 'The original appointment has incomplete contact or calendar information', True
        if promised.get('contact_id') and rec['contact_id'] != promised['contact_id']:
            return False, 'The referenced appointment belongs to a different contact', True
        if calendars and rec['calendar_id'] not in calendars:
            return False, 'The original appointment is outside the approved calendars', True
        st = (rec.get('status') or '').lower()
        if st in CANCELLED:
            return True, 'The original appointment is cancelled in the calendar', False
        if st in ACTIVE:
            return False, f'The original appointment is still {st} in the calendar', False
        return False, 'The original appointment has no conclusive cancellation status', True
    missing = [k for k in ('contact_id', 'calendar_id', 'start_at', 'status') if not rec.get(k)]
    if missing:
        return False, f"Calendar record is missing {', '.join(missing)}", True
    if promised.get('contact_id') and rec['contact_id'] != promised['contact_id']:
        return False, 'Appointment belongs to a different contact', False
    if calendars and rec['calendar_id'] not in calendars:
        return False, 'Appointment is on a calendar outside this manifest', False
    if rec['status'] in INACTIVE:
        return False, f"Appointment status is {rec['status']}", False
    if rec['status'] not in ACTIVE:
        return False, f"Appointment status '{rec['status']}' is not a confirmed booking", True
    if parse_iso(rec['start_at']) != parse_iso(promised['start_at']):
        # a later edit, not a fresh booking: the row must have existed before the call ended and been
        # touched after it. An appointment created after the call (a slow workflow) has updated_at ==
        # created_at, and treating that as a hand edit would excuse every genuinely wrong booking.
        moved = parse_iso(rec.get('updated_at')) if rec.get('updated_at') else None
        made = parse_iso(rec.get('created_at')) if rec.get('created_at') else None
        if moved and made and call_end and moved > call_end and moved > made and made <= call_end:
            return False, ('Start time differs from what the caller agreed, but the business changed this '
                           f'appointment after the call ended (edited {_ago(moved, call_end)} later), '
                           'so it may have been moved by hand rather than booked wrongly'), True
        return False, 'Start time differs from what the caller finally agreed', False
    return True, 'Fresh read matches contact, calendar, start time and status', False


def _ago(later, earlier) -> str:
    mins = int((later - earlier).total_seconds() // 60)
    if mins < 60:
        return f'{max(mins, 1)} min'
    return f'{mins // 60} h' if mins < 1440 else f'{mins // 1440} d'


def _local(ts: str, tz: str) -> str:
    from zoneinfo import ZoneInfo
    return parse_iso(ts).astimezone(ZoneInfo(tz or 'UTC')).strftime('%a %b %-d, %-I:%M %p')


def reschedule_leftovers(records: list[dict], new: dict, promised: dict, call_start, claimed: set[str]) -> tuple[list[dict], bool]:
    """After a reschedule lands, the appointments that should have gone away but are still active.

    Sure: the appointment the agent was asked to move (its id came with the tool call) is still active at another time.
    Not sure: no id came with the call, and the caller still has a live appointment, on the same calendar, that was
    booked before this call. It may be the one they moved, or a separate visit, so a person decides.
    """
    def live_future(r):
        return (r.get('status') in ACTIVE and r.get('start_at') and r.get('id') != new.get('id')
                and (call_start is None or parse_iso(r['start_at']) > call_start))
    old_id = promised.get('appointment_id')
    if old_id:
        if old_id == new.get('id'):
            return [], False          # moved in place: the old time no longer exists
        return [r for r in records if r.get('id') == old_id and live_future(r)], True
    out = []
    for r in records:
        if not live_future(r) or r.get('id') in claimed or not r.get('created_at') or call_start is None:
            continue
        if parse_iso(r['created_at']) >= call_start - timedelta(minutes=10):
            continue                  # made during this call: a duplicate, which the ledger counts separately
        if new.get('calendar_id') and r.get('calendar_id') and r['calendar_id'] != new['calendar_id']:
            continue
        out.append(r)
    return out, False


# v2 evidence grades on every observation (strongest first)
EVIDENCE_GRADES = ('direct_record_id', 'composite_identity', 'phone_match', 'provider_status_only', 'transcript_or_tool_only',
                   'human_confirmation', 'no_record_found', 'identity_unverified', 'insufficient')
# A read this long after the call is historical: the record may since have been changed by the business.
HISTORICAL_READ_AFTER = timedelta(hours=6)
CHANGE_SLACK = timedelta(minutes=2)


def _changed_after_call(cands, ended):
    """The latest update time on a candidate record that is after the call ended (plus slack), else None."""
    if not ended:
        return None
    late = []
    for r in cands:
        if not r:
            continue
        made, changed = parse_iso(r.get('created_at')), parse_iso(r.get('updated_at'))
        if changed and changed > ended + CHANGE_SLACK and (not made or (made <= ended and changed > made)):
            late.append(changed)
    return iso(max(late)) if late else None


def _mismatch_seen_before(db: Database, finding_id: int, changed_at: str) -> bool:
    return bool(db.one("SELECT 1 FROM observations WHERE finding_id=? AND verdict='mismatch' AND read_at<?",
                       finding_id, changed_at))


def _historical_read(ended, actor) -> bool:
    return actor == 'replay' or bool(ended and now() - ended > HISTORICAL_READ_AFTER)


def check(db: Database, finding_id: int, stage: str, actor: str = 'lignd') -> dict:
    with db.tx():
        return _check(db, finding_id, stage, actor)


def _check(db, finding_id, stage, actor):
    from . import pipeline
    call_id = db.val('SELECT call_id FROM findings WHERE id=?', finding_id)
    st = pipeline.call_state(db, call_id, lock=True) if call_id else None
    f = db.one('SELECT * FROM findings WHERE id=?', finding_id)
    if not f or f['type'] not in ('booking', 'message_promised', 'callback_promised', 'contact_update'):
        raise ValueError('Only record findings are re-checked against records')
    if f['state'] in ('superseded', 'waived', 'dismissed'):
        return f
    if pipeline.needs_assessment(st) and st['status'] != 'ingested':
        return f
    if f['type'] == 'message_promised':
        return check_message(db, f, stage, actor)
    if f['type'] == 'callback_promised':
        return check_callback(db, f, stage, actor)
    if f['type'] == 'contact_update':
        return check_contact(db, f, stage, actor)
    from . import ledger
    from .manifest import tool_capability
    client = db.one('SELECT * FROM clients WHERE id=?', f['client_id'])
    call = db.one('SELECT * FROM calls WHERE id=?', f['call_id'])
    p = f.j('promised', {})
    calendars = p.get('calendars') or []
    action = p.get('action') or 'book'
    records, err, err_kind, ident_ok, linked = [], None, None, True, []
    source = source_key(client)
    approved = _body(db, f).get('record', {})
    try:
        if source != 'sandbox' and approved.get('system') and approved['system'] != source:
            raise CRMError('The selected record system changed since the rules for this call were approved', 'scope')
        if source == 'highlevel' and approved.get('location_id') and approved['location_id'] != client.get('hl_location_id'):
            raise CRMError('The HighLevel location changed since the rules for this call were approved', 'scope')
        if source == 'google_calendar':
            from .integrations.records import record_config
            calendar = record_config(client).get('calendar_id')
            if not calendar or calendar not in calendars:
                raise CRMError('The selected Google Calendar is outside the approved calendars for this call', 'scope')
        crm = crm_for(db, client)
        if p.get('contact_id'):
            ident_ok = crm.contact_in_location(p['contact_id'])
        if p.get('appointment_id'):
            r = crm.appointment(p['appointment_id'])
            if r:
                if not p.get('contact_id') and r.get('contact_id'):
                    ident_ok = crm.contact_in_location(r['contact_id'])
                if ident_ok:
                    records.append(r)
        if action != 'cancel' and ident_ok:
            known_contact = p.get('contact_id') or (records[0].get('contact_id') if records else None)
            phone = p.get('caller_phone')
            if known_contact and source in ('calendly', 'calcom'):
                linked = [known_contact]
            else:
                linked = ledger.linked_contacts(crm, known_contact, phone)
            for cid in linked:
                for r in crm.contact_appointments(cid):
                    if r['id'] not in {x['id'] for x in records}:
                        records.append(r)
    except CRMError as e:
        err, err_kind = (_insufficient(str(e)) if e.kind == 'incomplete' else str(e)), e.kind
    except Exception as e:  # never let an adapter bug verify anything
        err, err_kind = f'unexpected read error: {type(e).__name__}', 'error'

    final = stage in ('final', 'manual_final') or (stage == 'manual' and _past_final(db, finding_id))
    prev = f['state']
    assessed = pipeline.assessed_evidence(db, call, f)
    calls = loads(assessed['tool_calls'], [])
    from .extract import booking_tools
    writes = booking_tools(calls)
    index = p.get('tool_write_index', writes[-1]['index'] if writes else None)
    chosen = next((w for w in writes if w['index'] == index), None)
    relevant = [calls[w['index']] for w in writes if chosen and (
        w is chosen or pipeline._same_appointment_action(w, chosen, client['timezone']))]
    attempts, reported = ledger.tool_attempts(relevant, tool_capability)
    effects, lverdict, lnote = [], None, ''
    selected, old_record, original_slot = None, None, None
    if err:
        verdict, reason = 'error', err
        if err_kind == 'auth':
            db.update('clients', {'id': client['id']}, connection_status='error', connection_error=err[:200],
                      connection_checked_at=iso(now()))
        new_state = 'unknown' if final or stage == 'manual' or err_kind in ('auth', 'scope') else 'pending'
    elif (action == 'cancel' and not p.get('appointment_id')) or (action in ('book', 'reschedule') and not p.get('start_at')):
        verdict, reason, new_state = 'identity', 'The action is missing its required appointment ID or start time', 'unknown'
    elif not ident_ok:
        verdict, reason, new_state = 'identity', 'Contact is not demonstrably in this sub-account', 'unknown'
    elif not p.get('contact_id') and not p.get('appointment_id') and not linked:
        verdict, reason, new_state = 'identity', ('No contact or appointment ID to check against, and no contact has the '
                                                  "caller's phone number" if p.get('caller_phone') else
                                                  'No contact or appointment ID to check against'), 'unknown'
    elif not p.get('contact_id') and not p.get('appointment_id') and len(linked) > 1:
        verdict, reason, new_state = 'identity', 'Several contacts share the caller’s number', 'unknown'
    else:
        primary = None
        if p.get('appointment_id'):
            primary = next((r for r in records if r['id'] == p['appointment_id']), None)
        contact = p.get('contact_id') or (linked[0] if len(linked) == 1 else None)
        own = [r for r in records if not contact or r.get('contact_id') == contact]
        cands = [primary] if primary else own
        if action == 'cancel' or (action == 'book' and p.get('appointment_id')):
            cands = [primary] if primary else []
        ended = parse_iso(call['ended_at']) if call.get('ended_at') else None
        results = [(r, *compare(p, r, calendars, ended)) for r in cands] or [(None, *compare(p, None, calendars, ended))]
        matches = [r for r, ok, _, _ in results if ok]
        if action == 'reschedule' and primary and not matches:
            # The appointment being moved still shows its old time. The platform may have made a NEW appointment
            # instead of moving it: look for the agreed time among the caller's other records.
            extra = [(r, *compare(p, r, calendars, ended)) for r in own if r is not primary]
            if any(ok for _, ok, _, _ in extra):
                results = extra + results
                matches = [r for r, ok, _, _ in results if ok]
        claimed = ledger.claimed_elsewhere(db, f['client_id'], finding_id)
        leftover, sure = [], False
        selected = matches[0] if matches else (cands[0] if cands else None)
        if action == 'reschedule':
            old_record = primary
        if action == 'reschedule' and matches:
            if primary and primary['id'] == selected['id']:
                original_slot = 'moved_in_place'
            elif primary and primary.get('contact_id') == selected['contact_id'] and primary.get('calendar_id') and (
                    not calendars or primary['calendar_id'] in calendars):
                status = primary.get('status')
                if status in CANCELLED:
                    original_slot = 'cancelled'
                elif status in ACTIVE:
                    original_slot = 'still_active'
                    leftover, sure = [primary], True
            if original_slot is None:
                original_slot = 'unknown'
                if not p.get('appointment_id'):
                    leftover, sure = reschedule_leftovers(own, selected, p, parse_iso(call['started_at']), claimed)
        if action in ('book', 'reschedule'):
            effects = ledger.appointment_effects(records, p, parse_iso(call['started_at']), claimed, client['timezone'])
            effects = [e for e in effects if e.get('id') not in {r.get('id') for r in leftover}]
        if matches and leftover:
            when = ', '.join(_local(r['start_at'], client['timezone']) if r.get('start_at') else 'time unavailable' for r in leftover)
            verdict, lverdict = 'mismatch', 'old_still_active' if sure else 'identity_unverified'
            if sure:
                reason = (f'The new time landed, but the appointment it replaced ({when}) is still active, '
                          'so the caller now holds both slots')
                new_state = 'contradicted' if final or prev == 'contradicted' else 'pending'
            else:
                reason = (f'The new time landed, and an appointment booked before this call ({when}) is still active. '
                          'Check whether it is the one the caller asked to move')
                new_state = 'unknown' if final or stage == 'manual' else 'pending'
        elif matches and action == 'reschedule' and original_slot == 'unknown':
            verdict, lverdict = 'identity', 'identity_unverified'
            reason = 'The new time landed, but the original appointment could not be verified'
            new_state = 'unknown' if final else 'pending'
        elif matches and len(effects) > 1:
            contacts = {e.get('contact_id') for e in effects}
            verdict = lverdict = 'duplicate'
            reason = (f'{len(effects)} live appointments answer one request'
                      + (f' (under {len(contacts)} contact records with the same phone)' if len(contacts) > 1 else '')
                      + (f'; the booking tool was called {attempts} times' if attempts > 1 else ''))
            new_state = 'contradicted' if final or prev == 'contradicted' else 'pending'
        elif matches:
            verdict, reason, new_state = 'match', results[[r for r, *_ in results].index(matches[0])][2], 'verified'
            if action == 'reschedule':
                reason = ('The appointment moved to the agreed time' if original_slot == 'moved_in_place'
                          else 'The new time matches and the original appointment is cancelled')
            lverdict = 'landed_despite_failure' if reported in ('failed', 'none') and p.get('action') != 'cancel' else 'once'
            if attempts > 1 and lverdict == 'once':
                lnote = f'Booking tool called {attempts} times; exactly one appointment exists (the retry was harmless)'
        else:
            unknown_fields = any(u for _, _, _, u in results)
            reason = results[0][2]
            verdict = 'mismatch'
            lverdict = 'none' if not effects else ('duplicate' if len(effects) > 1 else 'mismatch')
            if len(effects) > 1:
                reason += f'; {len(effects)} other live appointments exist for this caller'
            changed = _changed_after_call(cands, ended)
            if changed and _mismatch_seen_before(db, finding_id, changed):
                # an earlier read, taken before that edit, already saw this mismatch: the later edit (often a
                # HighLevel workflow touching the appointment) does not explain it away
                changed = None
            historical = _historical_read(ended, actor)
            if unknown_fields:
                verdict, lverdict = 'insufficient', 'identity_unverified'
                new_state = 'unknown' if final else 'pending'
            elif changed and (final or stage == 'manual'):
                # v2 temporal evidence: the record was edited after the call, so its current state says what the
                # business did later, not what the agent did then. Never accuse on that.
                new_state = 'unknown'
                reason += (f'; the record was changed after the call ({_local(changed, client["timezone"])}), so what the agent '
                           'originally booked cannot be told from what it shows now')
            elif historical and not any(r.get('updated_at') for r in cands if r) and (final or stage == 'manual'):
                new_state = 'unknown'
                reason += ('; this is a historical read and the record system gives no update time, so a later change by '
                           'the business cannot be ruled out')
            elif final or prev == 'contradicted':
                new_state = 'unknown' if p.get('uncertain') else 'contradicted'
                if p.get('uncertain'):
                    reason += ' (caller time was inferred, so this stays unknown)'
            else:
                new_state = 'pending'
    fields = {'record_scope': {'system': source, 'calendars': calendars}, 'records': records[:10], 'linked_contacts': linked, 'selected_record': selected,
              'original_record': old_record, 'original_slot': original_slot,
              'promised': {k: p.get(k) for k in ('action', 'start_at', 'contact_id', 'appointment_id')}}
    grade = ('insufficient' if err else 'identity_unverified' if verdict == 'identity'
             else 'phone_match' if not p.get('contact_id') and not p.get('appointment_id') and records
             else 'direct_record_id' if p.get('appointment_id') and any(r.get('id') == p.get('appointment_id') for r in records)
             else 'composite_identity' if records else 'no_record_found')
    upd = max((r.get('updated_at') for r in records if r and r.get('updated_at')), default=None)
    db.insert('observations', agency_id=f['agency_id'], finding_id=finding_id, appointment_id=p.get('appointment_id'),
              fields=dumps(fields), verdict=verdict, reason=reason, stage=stage,
              source=source_key(client), read_at=iso(now()),
              evidence_grade=grade, source_updated_at=upd)
    if lverdict:
        key = ledger.intent_key(call['retell_call_id'], p.get('action') or 'book',
                                {'contact': p.get('contact_id'), 'start': p.get('start_at'), 'appt': p.get('appointment_id')})
        ledger.append(db, f, kind='appointment', key=key,
                      expected={'action': p.get('action'), 'start_at': p.get('start_at'), 'contact_id': p.get('contact_id'), 'count': 1},
                      effects=effects, attempts=attempts, tool_reported=reported, verdict=lverdict, note=lnote, stage=stage)
        if lverdict == 'duplicate' and new_state == 'contradicted':
            ledger.raise_execution(db, f, 'duplicate_effect', reason, effects)
        if lverdict == 'landed_despite_failure':
            rid = ledger.raise_execution(
                db, f, 'retry_risk',
                ('The booking tool reported failure' if reported == 'failed' else 'No booking tool call was logged')
                + ', but the appointment exists. If the agent or a workflow retries, the caller will be booked twice.', effects)
            ledger.resolve_false_success(db, f, rid)
    new_state, reason, held = gate(f, new_state, reason)
    from . import finding_view
    db.update('findings', {'id': finding_id}, state=new_state, reason=reason, held_state=held, updated_at=iso(now()),
              **finding_view.restamp(f, new_state, reason, client))
    if new_state == 'verified' or held == 'verified':
        db.run('UPDATE jobs SET done=1 WHERE kind=? AND ref_id=? AND done=0', 'recheck', finding_id)
    from . import cases
    cases.on_finding_state(db, finding_id, prev, new_state, actor=actor)
    return db.one('SELECT * FROM findings WHERE id=?', finding_id)


def _body(db: Database, f: dict) -> dict:
    v = db.one('SELECT body FROM manifest_versions WHERE client_id=? AND version=?', f['client_id'], f['manifest_version']) \
        if f.get('manifest_version') is not None else None
    return loads(v['body'], {}) if v else {}


def _claimed(db: Database, f: dict) -> set[str]:
    """Records other promises of the same kind already counted; they can't be reused as evidence for this one."""
    out = set()
    for r in db.all('SELECT evidence_ids FROM findings WHERE client_id=? AND id<>? AND type=? AND evidence_ids IS NOT NULL',
                    f['client_id'], f['id'], f['type']):
        out |= set(loads(r['evidence_ids'], []) or [])
    return out


def _insufficient(msg: str) -> str:
    return msg if msg.lower().startswith('insufficient evidence') else f'Insufficient evidence: {msg}'


def check_message(db: Database, f: dict, stage: str, actor: str = 'lignd') -> dict:
    """A promised text confirmation: did exactly one outbound SMS naming this appointment reach the stage the
    manifest requires (sent by default, or delivered)? An absent provider status is unknown, never 'sent'."""
    from . import ledger, evidence
    client = db.one('SELECT * FROM clients WHERE id=?', f['client_id'])
    call = db.one('SELECT * FROM calls WHERE id=?', f['call_id'])
    p = f.j('promised', {})
    prev = f['state']
    late = stage in ('final', 'manual_final') or (stage == 'manual' and _past_final(db, f['id'])) or prev == 'contradicted'
    required = ((_body(db, f).get('record') or {}).get('sms_fulfilled_at') or 'sent')
    required = required if required in ('sent', 'delivered') else 'sent'
    msgs, err, linked = [], None, []
    try:
        crm = crm_for(db, client)
        contact = _resolve_contact(crm, p)
        linked = ledger.linked_contacts(crm, contact, p.get('caller_phone')) if contact else []
        for cid in linked:
            msgs += crm.messages(cid)
    except CRMError as e:
        err = _insufficient(str(e)) if e.kind == 'incomplete' else str(e)
    except Exception as e:
        err = f'unexpected read error: {type(e).__name__}'
    window = ledger.message_effects(msgs, parse_iso(call['started_at']), parse_iso(call['ended_at']))
    book = db.one("SELECT promised FROM findings WHERE call_id=? AND type='booking' ORDER BY id DESC", f['call_id'])
    appt = (loads(book['promised'], {}) or {}).get('start_at') if book else None
    tok = evidence.appt_tokens(appt, client['timezone'])
    appt_action = (loads(book['promised'], {}) or {}).get('action') if book else None
    ids = evidence.tool_ids(loads(call['tool_calls'], []), r'sms|text|message') | set(p.get('recovery_ids') or [])
    claimed = _claimed(db, f)
    rows = [(m, *evidence.classify_message(m, tok, appt_action)) for m in window]
    reused = [m for m, k, _ in rows if k == 'confirmation' and str(m.get('id')) in claimed and str(m.get('id')) not in ids]
    conf = [m for m, k, _ in rows if k == 'confirmation' and m not in reused]
    by_id = [m for m in conf if str(m.get('id')) in ids]
    effects = by_id or conf
    link = 'id' if by_id else ('content' if conf else None)
    status = {id(m): evidence.message_status(m) for m in effects}
    good = [m for m in effects if evidence.fulfils(status[id(m)], required)]
    ignored = [{'id': m.get('id'), 'label': (m.get('body') or '')[:120], 'why': why} for m, k, why in rows if k != 'confirmation']
    ignored += [{'id': m.get('id'), 'label': (m.get('body') or '')[:120], 'why': 'already counted for another promise'} for m in reused]
    kinds = {k for _, k, _ in rows}
    if err:
        state, reason, lv = ('unknown' if late or stage == 'manual' else 'pending'), err, None
    elif not linked:
        state, reason, lv = 'unknown', 'Could not identify the caller in the CRM, so the text cannot be checked', None
    elif effects and all(status[id(m)] == 'failed' for m in effects):
        state, reason, lv = 'contradicted', 'The confirmation was written, but the provider reports it failed', 'none'
    elif len(good) == 1:
        g0 = good[0]
        state, reason, lv = 'verified', (f"One confirmation naming {tok['label']} was {status[id(g0)]} "
                                         f"({'linked by ID' if link == 'id' else 'matched by content'})"), 'once'
    elif len(good) > 1:
        state, reason, lv = 'verified', f'The confirmation was sent {len(good)} times', 'duplicate'
    elif effects:
        sts = sorted({status[id(m)] for m in effects})
        if late:
            state, reason, lv = 'unknown', (f"A confirmation naming {tok['label']} exists, but the provider status is "
                                            f"{', '.join(sts)}; this promise needs it {required}"), None
        else:
            state, reason, lv = 'pending', f"Confirmation written, status {', '.join(sts)}; waiting for it to be {required}", None
    elif not tok and kinds & {'generic', 'ambiguous'}:
        state, reason, lv = 'unknown', 'A confirmation-style text was sent, but there is no booked time on this call to check it against', None
    elif 'ambiguous' in kinds:
        why = next(w for _, k, w in rows if k == 'ambiguous')
        state, reason, lv = ('unknown' if late else 'pending'), f'A text went out, but {why}', None
    elif reused and not late:
        state, reason, lv = 'pending', 'The only matching confirmation is already counted for another promise', None
    else:
        lv = 'none' if late else None
        if late:
            first = next((m for m, k, _ in rows if k == 'marketing'), None)
            other = next((w for _, k, w in rows if k == 'other_appointment'), '')
            cancel = next((w for _, k, w in rows if k == 'cancellation'), '')
            notconf = next((w for _, k, w in rows if k == 'not_confirmed'), '')
            state, reason = 'contradicted', (f'The only text about this appointment {cancel}; it is not a confirmation' if cancel else
                                             f'The text about this appointment {notconf}' if notconf else
                                             f'The confirmation text names a different time than the caller agreed ({other.split(": ", 1)[-1]})'
                                             if 'other_appointment' in kinds else
                                             f"Only a marketing text was sent (“{(first.get('body') or '')[:60]}…”); no confirmation for the appointment"
                                             if 'marketing' in kinds else
                                             'A text went out, but it doesn’t name the appointment’s date and time' if 'generic' in kinds else
                                             'The only matching confirmation is already counted for another promise' if reused else
                                             'The agent promised a text confirmation and none was sent')
        else:
            state, reason = 'pending', 'No confirmation yet; checking again later'
    g = (good or effects or [None])[0]
    gs = status.get(id(g)) if g else None
    miss = state in ('contradicted', 'unknown')
    stages = [evidence.stage('Confirmation written', 'done' if g else ('missing' if miss else 'waiting'),
                             f"{g.get('id')}, “{(g.get('body') or '')[:90]}” ({'linked by ID' if link == 'id' else 'matched by content'})" if g else ''),
              evidence.stage('Names the right appointment', 'done' if g else ('ambiguous' if 'ambiguous' in kinds else ('missing' if miss and rows else 'waiting')),
                             f"expects {tok['label']}" if tok else 'no booked time on this call to check against'),
              evidence.stage('Sent', {'sent': 'done', 'delivered': 'done', 'failed': 'missing', 'queued': 'waiting'}.get(gs, 'unknown') if g else 'waiting',
                             {'queued': 'queued at the provider', 'unknown': 'the provider gave no status'}.get(gs, '')),
              evidence.stage('Delivered', 'done' if gs == 'delivered' else ('missing' if gs == 'failed' else ('unknown' if g else 'waiting')),
                             'carrier delivery receipt' if gs == 'delivered' else ('no delivery receipt from the provider' if g else ''))]
    req = ['Confirmation written', 'Names the right appointment', 'Sent'] + (['Delivered'] if required == 'delivered' else [])
    state, reason = _require_evidence(state, reason, stages, req, link)
    fields = {'messages': effects[:10], 'linked_contacts': linked, 'stages': stages, 'ignored': ignored[:5], 'link': link,
              'required_status': required}
    if lv and state != 'unknown':
        key = ledger.intent_key(call['retell_call_id'], 'sms', {'contact': p.get('contact_id'), 'phone': p.get('caller_phone')})
        ledger.append(db, f, kind='message', key=key, expected={'channel': 'sms', 'count': 1, 'to': p.get('caller_phone') or p.get('contact_id')},
                      effects=good or effects, attempts=0, tool_reported='n/a', verdict=lv, note='', stage=stage)
        if lv == 'duplicate':
            ledger.raise_execution(db, f, 'duplicate_effect', reason + ' for one promise.', good)
    return _finish(db, f, prev, state, reason, lv or 'error', fields, stage, client, actor,
                   evidence_ids=[str(m.get('id')) for m in good] if state == 'verified' else None)


def _past_final(db: Database, finding_id: int) -> bool:
    return bool(db.one("SELECT 1 FROM jobs WHERE kind='recheck' AND ref_id=? AND stage='final' AND run_at<=?", finding_id, iso(now()))) or \
        not db.one("SELECT 1 FROM jobs WHERE kind='recheck' AND ref_id=? AND done=0", finding_id)


def _resolve_contact(crm, p):
    """The caller's contact: the ID the workflow used, else the one record with the caller's full number.
    Several records with that number and no ID is ambiguous: insufficient evidence, not a guess."""
    contact = p.get('contact_id')
    if not contact and p.get('caller_phone') and hasattr(crm, 'contacts_by_phone'):
        found = crm.contacts_by_phone(p['caller_phone'])
        if len(found) > 1:
            raise CRMError(f'{len(found)} contact records share the caller’s number and the call named none of them', 'incomplete')
        contact = found[0] if found else None
    return contact


def _require_evidence(state, reason, stages, required, link):
    from .evidence import require_evidence
    return require_evidence(state, reason, stages, required, link)


def gate(f: dict, state: str, reason: str) -> tuple[str, str, str | None]:
    """Review gate. A result only one reader produced is held as needs_review until a person accepts it; the verdict
    it would have had is kept as held_state. Returns (state, reason, held_state)."""
    if (f.get('review_status') or '') == 'required' and state in ('verified', 'contradicted'):
        return 'needs_review', f'Held for review ({state} if accepted): {reason}', state
    return state, reason, None


def _finish(db, f, prev, state, reason, verdict, fields, stage, client, actor, evidence_ids=None):
    db.insert('observations', agency_id=f['agency_id'], finding_id=f['id'], appointment_id=None, fields=dumps(fields),
              verdict=verdict, reason=reason, stage=stage, source=source_key(client), read_at=iso(now()))
    state, reason, held = gate(f, state, reason)
    cols = dict(state=state, reason=reason, held_state=held, updated_at=iso(now()))
    if evidence_ids is not None:
        cols['evidence_ids'] = dumps(evidence_ids)
    # the owner-facing bucket can change once the records are read
    from . import finding_view
    cols.update(finding_view.restamp(f, state, reason, client))
    db.update('findings', {'id': f['id']}, **cols)
    if state == 'verified' or held == 'verified':
        db.run("UPDATE jobs SET done=1 WHERE kind='recheck' AND ref_id=? AND done=0", f['id'])
    from . import cases
    cases.on_finding_state(db, f['id'], prev, state, actor=actor)
    return db.one('SELECT * FROM findings WHERE id=?', f['id'])


def check_callback(db: Database, f: dict, stage: str, actor: str = 'lignd') -> dict:
    """A promised callback has four stages, each needing its own evidence:
    task created -> call attempted (an outbound call record) -> customer reached (the call's structured outcome)
    -> request resolved (reached, and the task closed after). A logged attempt proves none of the later stages."""
    from . import ledger, evidence
    client = db.one('SELECT * FROM clients WHERE id=?', f['client_id'])
    call = db.one('SELECT * FROM calls WHERE id=?', f['call_id'])
    p = f.j('promised', {})
    prev = f['state']
    final = stage in ('final', 'manual')
    start = parse_iso(call['started_at'])
    due = parse_iso(p['due_at']) if p.get('due_at') else None
    try:
        crm = crm_for(db, client)
        contact = _resolve_contact(crm, p)
        linked = ledger.linked_contacts(crm, contact, p.get('caller_phone')) if contact else []
        tasks = [t for cid in linked for t in crm.tasks(cid)]
        logged = [m for cid in linked for m in crm.messages(cid) if 'call' in (m.get('channel') or '')
                  and (m.get('direction') or '').startswith('out') and m.get('sent_at')]
    except CRMError as e:
        msg = _insufficient(str(e)) if e.kind == 'incomplete' else str(e)
        return _finish(db, f, prev, 'unknown' if final else 'pending', msg, 'error', {}, stage, client, actor)
    from . import callbacks
    r = callbacks.assess(tasks, logged, promised=p, start=start, at=now(), stage=stage, linked=linked,
                         tool_ids=evidence.tool_ids(loads(call['tool_calls'], []), r'task|callback'), claimed=_claimed(db, f))
    state, reason, verdict, stages, task, link, ignored = r['state'], r['reason'], r['verdict'], r['stages'], r['task'], r['link'], r['ignored']
    attempts, reached = r['attempts'], r['reached']
    if r['needs_review']:
        # a call found only by the time window is a candidate: hold until a person confirms its purpose and outcome
        db.update('findings', {'id': f['id']}, review_status='required', review_kind='call_link')
        f = dict(f, review_status='required', review_kind='call_link')
    dups = [i for i in ignored if i['why'].startswith('a second task the workflow returned')]
    fields = {'tasks': [task] if task else [], 'linked_contacts': linked, 'due_at': p.get('due_at'), 'stages': stages, 'ignored': ignored[:5],
              'link': link, 'calls_logged': [{k: m.get(k) for k in ('id', 'sent_at', 'body', 'outcome')} for m in attempts[:5]]}
    if dups:
        ledger.append(db, f, kind='task', key=ledger.intent_key(call['retell_call_id'], 'callback', {'c': contact}),
                      expected={'count': 1}, effects=[task] + dups, attempts=0, tool_reported='n/a', verdict='duplicate',
                      note=f'{len(dups) + 1} callback tasks for one promise', stage=stage)
    ev = None
    if task:
        ev = [str(task['id'])] + [str(m.get('id')) for m in reached]
    return _finish(db, f, prev, state, reason, verdict, fields, stage, client, actor, evidence_ids=ev)


def check_contact(db: Database, f: dict, stage: str, actor: str = 'lignd') -> dict:
    """P0 #6 / P1 #8: a contact detail the caller asked to change must be changed in the CRM."""
    from .intents import same_value
    client = db.one('SELECT * FROM clients WHERE id=?', f['client_id'])
    p = f.j('promised', {})
    prev = f['state']
    try:
        crm = crm_for(db, client)
        contact = _resolve_contact(crm, p)
        rec = crm.contact(contact) if contact else None
    except CRMError as e:
        return _finish(db, f, prev, 'unknown' if stage in ('final', 'manual') else 'pending', str(e), 'error', {}, stage, client, actor)
    final = stage in ('final', 'manual')
    if not rec:
        state, reason, verdict = 'unknown', 'Could not find the caller in the CRM', 'identity'
    elif same_value(p['field'], p['value'], rec.get(p['field'])):
        state, reason, verdict = 'verified', f"CRM now shows the {p['field']} the caller asked for", 'match'
    elif final or prev == 'contradicted':
        state, reason, verdict = 'contradicted', f"Caller asked to change their {p['field']} to {p['value']}; the CRM still shows {rec.get(p['field']) or 'nothing'}", 'mismatch'
    else:
        state, reason, verdict = 'pending', f"CRM not updated yet; checking again later", 'mismatch'
    return _finish(db, f, prev, state, reason, verdict, {'contact': rec, 'requested': {p['field']: p['value']}}, stage, client, actor)
