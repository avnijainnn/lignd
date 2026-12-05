"""Cases and the fix-and-verify loop.

Booking findings that are contradicted or unknown become cases. A case closes
as verified only when a fresh calendar read matches. Customer communication is
tracked separately: a fixed record whose caller was told the wrong thing stays
open until the operator marks the customer contacted. Every action is an
append-only case event; evidence is never edited.

Two things are kept apart on purpose:
  - the incident: what happened to *this* customer (their booking, their callback, the refund they were promised);
  - the regression: whether the agent now behaves correctly on a retest.
A passing retest proves future behaviour improved. It does not resolve the original customer's incident, so a
customer-affecting case stays open (fixed_awaiting_contact) until someone records how that customer was made whole.
"""
from __future__ import annotations

from datetime import timedelta

from .db import Database, dumps, iso, loads, now, parse_iso


def _priority(appt_at, state):
    if appt_at is None:
        return ('P2' if state == 'contradicted' else 'P3'), now() + timedelta(hours=24)
    left = appt_at - now()
    if left < timedelta(0):  # appointment already passed: customer follow-up, not a race
        return 'P3', now() + timedelta(hours=24)
    if left < timedelta(hours=24):
        return 'P1', max(now() + timedelta(minutes=30), min(appt_at - timedelta(hours=2), now() + timedelta(hours=4)))
    if left < timedelta(hours=72):
        return 'P2', min(appt_at - timedelta(hours=24), now() + timedelta(hours=24))
    return 'P3', now() + timedelta(hours=72)


def event(db: Database, case_id: int, actor: str, action: str, **detail):
    agency = db.val('SELECT agency_id FROM cases WHERE id=?', case_id)
    db.insert('case_events', agency_id=agency, case_id=case_id, actor=actor, action=action, detail=dumps(detail), at=iso(now()))


# --------------------------------------------------------------- incidents (v2)
# A finding is evidence; an incident is the customer problem it points at; a case is the work to fix it.
# Several findings about one commitment (a wrong booking, the text that confirmed the wrong time, the duplicate
# it caused) are one incident and one case, not three.
RECORD_TYPES = ('booking', 'message_promised', 'callback_promised', 'contact_update')


def incident_key(f: dict) -> tuple[str, str, str]:
    """(key, type, identity_confidence) for the incident a finding belongs to."""
    if f.get('commitment_id'):
        return f"commitment:{f['commitment_id']}", 'commitment', 'commitment'
    if f.get('call_id'):
        return f"call:{f['call_id']}:{f['type']}", f['type'], 'call_and_type'
    return f"finding:{f['id']}", f['type'], 'finding'


def ensure_incident(db: Database, f: dict) -> int:
    key, typ, conf = incident_key(f)
    inc = db.one('SELECT id FROM incidents WHERE agency_id=? AND incident_key=?', f['agency_id'], key)
    t = iso(now())
    iid = inc['id'] if inc else db.insert('incidents', agency_id=f['agency_id'], client_id=f['client_id'], call_id=f.get('call_id'),
                                          commitment_id=f.get('commitment_id'), incident_key=key, incident_type=typ,
                                          identity_confidence=conf, status='open', estimated_value_cents=f.get('value_cents'),
                                          opened_at=t)
    if not db.one('SELECT 1 FROM incident_findings WHERE incident_id=? AND finding_id=?', iid, f['id']):
        db.insert('incident_findings', agency_id=f['agency_id'], incident_id=iid, finding_id=f['id'], linked_at=t)
    if f.get('incident_id') != iid:
        db.update('findings', {'id': f['id']}, incident_id=iid)
    return iid


CLOSED_STATUSES = ('closed_verified', 'waived', 'dismissed')


def sync_incident(db: Database, case_id: int):
    """Keep an incident's status in step with the case working it, however the case was closed or reopened."""
    c = db.one('SELECT status, incident_id, closed_at FROM cases WHERE id=?', case_id)
    if not c or not c['incident_id']:
        return
    want = {'closed_verified': 'resolved', 'waived': 'waived', 'dismissed': 'dismissed', 'superseded': 'superseded'}.get(c['status'], 'open')
    inc = db.one('SELECT status FROM incidents WHERE id=?', c['incident_id'])
    if inc and inc['status'] != want:
        db.update('incidents', {'id': c['incident_id']}, status=want,
                  resolved_at=(c['closed_at'] or iso(now())) if want != 'open' else None)


def case_for_finding(db: Database, finding_id: int):
    """The case working this finding: its own, or the case of the incident it is linked to."""
    c = db.one('SELECT * FROM cases WHERE finding_id=?', finding_id)
    if c:
        return c
    return db.one("""SELECT k.* FROM cases k JOIN incident_findings x ON x.incident_id=k.incident_id
                     WHERE x.finding_id=? ORDER BY k.id LIMIT 1""", finding_id)


def incident_open_findings(db: Database, case: dict) -> list:
    """Linked record findings that still lack evidence of a good outcome."""
    if not case.get('incident_id'):
        return []
    return db.all("""SELECT f.* FROM findings f JOIN incident_findings x ON x.finding_id=f.id
                     WHERE x.incident_id=? AND f.id<>? AND f.state IN ('pending','contradicted','unknown','needs_review')""",
                  case['incident_id'], case['finding_id'])


def ensure_case(db: Database, finding_id: int, actor='lignd') -> int:
    c = case_for_finding(db, finding_id)
    if c:
        return c['id']
    f = db.one('SELECT * FROM findings WHERE id=?', finding_id)
    iid = ensure_incident(db, f)
    existing = db.one('SELECT * FROM cases WHERE incident_id=? ORDER BY id LIMIT 1', iid)
    if existing:   # another finding about the same customer problem: join that case, don't open a second one
        if existing['status'] in CLOSED_STATUSES and f['state'] in ('contradicted', 'unknown', 'needs_review'):
            # v2: a new problem about an incident that was already closed must be seen, not filed on a closed case
            db.update('cases', {'id': existing['id']}, status='open', closed_at=None, updated_at=iso(now()))
            db.update('incidents', {'id': iid}, status='open', resolved_at=None)
            event(db, existing['id'], actor, 'reopened', why='a new finding about the same commitment', finding_id=finding_id,
                  previous_status=existing['status'])
            existing = dict(existing, status='open')
        if f['state'] == 'contradicted':
            db.run("UPDATE cases SET customer_contact='needed', updated_at=? WHERE id=? AND customer_contact IN ('unknown','not_needed')",
                   iso(now()), existing['id'])
        event(db, existing['id'], actor, 'finding_linked', finding_id=finding_id, type=f['type'], state=f['state'], reason=f['reason'])
        return existing['id']
    pr, due = _priority(parse_iso(f['appointment_at']), f['state'])
    t = iso(now())
    cid = db.insert('cases', agency_id=f['agency_id'], client_id=f['client_id'], finding_id=finding_id, status='open',
                    priority=pr, due_at=iso(due), customer_contact='needed' if f['state'] == 'contradicted' else 'unknown',
                    created_at=t, updated_at=t, incident_id=iid)
    event(db, cid, actor, 'opened', state=f['state'], reason=f['reason'])
    return cid


def on_finding_state(db: Database, finding_id: int, prev: str, new: str, actor='lignd'):
    if new == 'needs_review' and prev != new:
        cid = ensure_case(db, finding_id, actor)
        f = db.one('SELECT held_state, reason FROM findings WHERE id=?', finding_id)
        event(db, cid, actor, 'review_required', held_state=f['held_state'], reason=f['reason'])
        return
    if prev == new and new != 'verified':
        c = case_for_finding(db, finding_id)
        if c:
            event(db, c['id'], actor, 'rechecked', state=new)
        return
    if new in ('contradicted', 'unknown'):
        cid = ensure_case(db, finding_id, actor)
        c = db.one('SELECT * FROM cases WHERE id=?', cid)
        if c['status'] in ('closed_verified', 'fixed_awaiting_contact'):
            db.update('cases', {'id': cid}, status='open', closed_at=None, fixed_at=None, updated_at=iso(now()))
            event(db, cid, actor, 'correction_reopened', previous_status=c['status'], state=new)
            sync_incident(db, cid)
        if new == 'contradicted':
            db.run("UPDATE cases SET customer_contact='needed', updated_at=? WHERE id=? AND customer_contact IN ('unknown','not_needed')", iso(now()), cid)
        event(db, cid, actor, 'state_changed', from_state=prev, to_state=new)
    elif new == 'verified':
        c = case_for_finding(db, finding_id)
        if c and c['status'] in ('open',):
            # v2: a case works an incident. It closes only when every linked record finding has its own evidence.
            own = db.one('SELECT state FROM findings WHERE id=?', c['finding_id'])
            waiting = [r['id'] for r in incident_open_findings(db, c) if r['id'] != finding_id]
            if c['finding_id'] != finding_id and own and own['state'] not in ('verified', 'resolved', 'superseded'):
                waiting.append(c['finding_id'])
            if waiting:
                event(db, c['id'], actor, 'verified_by_fresh_read_other_findings_open', finding_id=finding_id,
                      from_state=prev, still_open=sorted(set(waiting)))
            else:
                t = iso(now())
                status = 'closed_verified' if c['customer_contact'] in ('contacted', 'not_needed', 'unknown') else 'fixed_awaiting_contact'
                db.update('cases', {'id': c['id']}, status=status, fixed_at=t, closed_at=t if status == 'closed_verified' else None, updated_at=t)
                event(db, c['id'], actor, 'verified_by_fresh_read', from_state=prev)
                sync_incident(db, c['id'])


class CaseError(ValueError):
    pass


def act(db: Database, case_id: int, action: str, actor: str, *, owner: str = '', note: str = '') -> dict:
    from . import verify
    c = db.one('SELECT * FROM cases WHERE id=?', case_id)
    if not c:
        raise CaseError('Case not found')
    if c['status'] == 'superseded':
        raise CaseError('Open the current finding to act on its case.')
    t = iso(now())
    if action == 'assign':
        if not owner.strip():
            raise CaseError('Pick an owner')
        db.update('cases', {'id': case_id}, owner=owner.strip()[:80], updated_at=t)
        event(db, case_id, actor, 'assigned', owner=owner.strip())
    elif action == 'note':
        if not note.strip():
            raise CaseError('Note is empty')
        event(db, case_id, actor, 'note', note=note.strip()[:2000])
    elif action in ('recheck', 'verify'):
        if c['status'] not in ('open', 'fixed_awaiting_contact', 'retesting'):
            raise CaseError('Case is closed')
        verify_fix(db, case_id, actor)
    elif action == 'contacted':
        if c['status'] == 'fixed_awaiting_contact' and not note.strip():
            raise CaseError('Say how the customer was followed up; it is the record that the incident was resolved')
        db.update('cases', {'id': case_id}, customer_contact='contacted', updated_at=t)
        event(db, case_id, actor, 'customer_contacted', note=note.strip()[:500])
        c2 = db.one('SELECT * FROM cases WHERE id=?', case_id)
        if c2['status'] == 'fixed_awaiting_contact':
            db.update('cases', {'id': case_id}, status='closed_verified', closed_at=t, updated_at=t)
            f2 = db.one('SELECT type FROM findings WHERE id=?', c2['finding_id'])
            if f2 and f2['type'] not in RECORD:
                db.update('findings', {'id': c2['finding_id']}, state='resolved', updated_at=t)
            event(db, case_id, actor, 'closed', why='fixed and customer contacted')
    elif action == 'waive':
        if not note.strip():
            raise CaseError('Waiving needs a reason')
        db.update('cases', {'id': case_id}, status='waived', closed_at=t, updated_at=t)
        db.update('findings', {'id': c['finding_id']}, state='waived', dismissed_reason=note.strip()[:500], updated_at=t)
        event(db, case_id, actor, 'waived', reason=note.strip())
    elif action == 'dispute':
        if not note.strip():
            raise CaseError('Say why you disagree; the evidence stays on record')
        event(db, case_id, actor, 'disputed', reason=note.strip())
    else:
        raise CaseError('Unknown action')
    sync_incident(db, case_id)
    return db.one('SELECT * FROM cases WHERE id=?', case_id)


RECORD = ('booking', 'message_promised', 'callback_promised', 'contact_update')
# findings where a real customer was affected on the call: a retest can't make that customer whole
CUSTOMER_IMPACT = {'unauthorized_promise', 'wrong_information', 'ungrounded_answer', 'forbidden_ask', 'empty_promise',
                   'missed_handoff', 'missed_escalation', 'incomplete_request', 'false_success', 'unrequested_booking',
                   'rule_violation', 'action_not_allowed'}


def review_result(db: Database, finding_id: int, decision: str, actor: str, reason: str):
    """Accept or reject a result held for review (one reader produced it). Who and why are recorded on the
    finding and in the audit log. Accepting releases the held verdict; rejecting dismisses the reading."""
    f = db.one('SELECT * FROM findings WHERE id=?', finding_id)
    if not f:
        raise CaseError('Finding not found')
    if (f['review_status'] or '') != 'required':
        raise CaseError('This result is not waiting for review')
    if decision not in ('accept', 'reject'):
        raise CaseError('Unknown decision')
    if not reason.strip():
        raise CaseError('Say why: the reason is kept with the decision')
    t = iso(now())
    prev = f['state']
    if (f['review_kind'] or '') == 'call_link':
        return _review_call_link(db, f, decision, actor, reason.strip(), t)
    if decision == 'accept':
        new = f['held_state'] or prev
        new = 'pending' if new == 'needs_review' else new
        db.update('findings', {'id': finding_id}, review_status='accepted', review_reason=reason.strip()[:500], reviewed_by=actor,
                  reviewed_at=t, state=new, held_state=None, reviewed_verdict=f['held_state'], updated_at=t,
                  reason=(f['reason'] or '').replace(f"Held for review ({f['held_state']} if accepted): ", '') if f['held_state'] else f['reason'])
    else:
        new = 'dismissed'
        db.update('findings', {'id': finding_id}, review_status='rejected', review_reason=reason.strip()[:500], reviewed_by=actor,
                  reviewed_at=t, state=new, held_state=None, reviewed_verdict=f['held_state'], dismissed_reason=reason.strip()[:500], updated_at=t)
        db.run("UPDATE jobs SET done=1 WHERE kind='recheck' AND ref_id=? AND done=0", finding_id)
    db.insert('audit_log', agency_id=f['agency_id'], actor=actor, action=f'result.{decision}', entity='finding',
              entity_id=str(finding_id), detail=dumps({'reason': reason.strip(), 'held_state': f['held_state']}), at=t)
    c = case_for_finding(db, finding_id)
    if c:
        event(db, c['id'], actor, f'review_{decision}ed', reason=reason.strip(), held_state=f['held_state'])
        if decision == 'reject':
            db.update('cases', {'id': c['id']}, status='dismissed', closed_at=t, updated_at=t)
    if decision == 'accept' and new != prev:
        on_finding_state(db, finding_id, prev, new, actor=actor)
    return db.one('SELECT * FROM findings WHERE id=?', finding_id)


def _review_call_link(db: Database, f: dict, decision: str, actor: str, reason: str, t: str):
    """A person decides whether the candidate call really was this callback. Accept: those calls count as tied to the
    request and a fresh read runs. Reject: those calls are excluded for this promise and a fresh read runs without them
    (the promise is not dismissed: the callback may still be owed)."""
    from . import verify
    p = loads(f['promised'], {}) or {}
    ev = [x for x in (loads(f['evidence_ids'], []) or []) if x != str((loads(f['evidence_ids'], []) or [None])[0])]
    key = 'accepted_call_ids' if decision == 'accept' else 'rejected_call_ids'
    p[key] = sorted(set(p.get(key) or []) | set(ev))
    db.update('findings', {'id': f['id']}, promised=dumps(p), review_status='accepted' if decision == 'accept' else None,
              review_kind=None if decision == 'reject' else 'call_link', review_reason=reason[:500], reviewed_by=actor,
              reviewed_at=t, reviewed_verdict=f['held_state'], held_state=None, state='pending', updated_at=t)
    db.insert('audit_log', agency_id=f['agency_id'], actor=actor, action=f'call_link.{decision}', entity='finding',
              entity_id=str(f['id']), detail=dumps({'reason': reason, 'calls': ev}), at=t)
    c = case_for_finding(db, f['id'])
    if c:
        event(db, c['id'], actor, f'call_link_{decision}ed', reason=reason, calls=ev)
    return verify.check(db, f['id'], 'manual', actor=actor)


def review_finding(db: Database, finding_id: int, decision: str, actor: str, reason: str = ''):
    """Confirm (opens a case that closes only when a fix is verified) or dismiss with a reason (a false positive;
    the evidence and reason stay on record and feed precision tracking)."""
    f = db.one('SELECT * FROM findings WHERE id=?', finding_id)
    if not f:
        raise CaseError('Finding not found')
    if decision in ('accept', 'reject'):
        return review_result(db, finding_id, decision, actor, reason)
    if decision == 'not_a_problem':
        return mute_pattern(db, f, actor, reason)
    if f['type'] in RECORD:
        raise CaseError('Record findings close only on a fresh read of the record')
    if decision == 'dismiss' and not reason.strip():
        raise CaseError('Dismissing needs a reason')
    if decision not in ('confirm', 'dismiss', 'reopen'):
        raise CaseError('Unknown decision')
    state = {'confirm': 'confirmed', 'dismiss': 'dismissed', 'reopen': 'open'}[decision]
    db.update('findings', {'id': finding_id}, state=state, dismissed_reason=reason.strip()[:500] or None,
              reviewed_by=actor, reviewed_at=iso(now()), updated_at=iso(now()))
    db.insert('audit_log', agency_id=f['agency_id'], actor=actor, action=f'finding.{decision}', entity='finding',
              entity_id=str(finding_id), detail=dumps({'reason': reason}), at=iso(now()))
    c = case_for_finding(db, finding_id)
    if decision == 'confirm':
        cid = ensure_case(db, finding_id, actor)
        impact = f['type'] in CUSTOMER_IMPACT
        db.update('cases', {'id': cid}, owner=c['owner'] if c and c['owner'] else actor,
                  customer_contact='needed' if impact else 'not_needed',
                  verification=VERIFY_HOW.get(f['type'], 'retest'), updated_at=iso(now()))
        event(db, cid, actor, 'confirmed', note='Fix the cause, then press Verify fix. Acknowledging does not close it.'
              + (' The customer on this call also needs following up; a passing retest does not do that.' if impact else ''))
    elif decision == 'dismiss' and c and c['status'] in ('open', 'retesting'):
        db.update('cases', {'id': c['id']}, status='dismissed', closed_at=iso(now()), updated_at=iso(now()))
        event(db, c['id'], actor, 'dismissed', reason=reason)
        sync_incident(db, c['id'])


def mute_pattern(db: Database, f: dict, actor: str, reason: str = '') -> dict:
    """"Not a problem": this client treats this pattern as normal, so later findings like it arrive dismissed.

    A record finding (a booking, a text, a callback, a contact update) still closes only on a fresh read of
    the record -- that rule exists so a real problem cannot be clicked away -- so for those this mutes the
    pattern for next time and leaves the finding itself to the evidence.
    """
    from . import finding_view
    sig = finding_view.suppress(db, f, by=actor, reason=reason)
    t = iso(now())
    note = reason.strip()[:500] or 'Not a problem for this client'
    db.insert('audit_log', agency_id=f['agency_id'], actor=actor, action='finding.not_a_problem', entity='finding',
              entity_id=str(f['id']), detail=dumps({'reason': note, 'pattern_sig': sig}), at=t)
    if f['type'] in RECORD:
        return {'muted': sig, 'dismissed': False,
                'note': 'Muted for next time. This one still needs a fresh read of the record to close.'}
    db.update('findings', {'id': f['id']}, state='dismissed', dismissed_reason=note, reviewed_by=actor,
              reviewed_at=t, updated_at=t)
    c = case_for_finding(db, f['id'])
    if c and c['status'] in ('open', 'retesting'):
        db.update('cases', {'id': c['id']}, status='dismissed', closed_at=t, updated_at=t)
        event(db, c['id'], actor, 'dismissed', reason=note)
    return {'muted': sig, 'dismissed': True, 'note': 'Dismissed, and findings like it will arrive dismissed for this client.'}


VERIFY_HOW = {'agent_drift': 'agent_version', 'config_drift': 'agent_config', 'duplicate_effect': 'fresh_read', 'retry_risk': 'fresh_read'}


def verify_fix(db: Database, case_id: int, actor: str) -> dict:
    """The only way a case closes as fixed: an independent check passes.
    record findings -> fresh read; duplicates -> re-read the commitment's effects; drift -> re-read the live agent;
    everything else -> re-run the trial scenarios compiled from the rule that was broken."""
    from . import verify, trials, pipeline, manifest, binding
    c = db.one('SELECT * FROM cases WHERE id=?', case_id)
    f = db.one('SELECT * FROM findings WHERE id=?', c['finding_id'])
    client = db.one('SELECT * FROM clients WHERE id=?', f['client_id'])
    t = iso(now())
    event(db, case_id, actor, 'verify_requested')
    if f['type'] in RECORD:
        verify.check(db, f['id'], 'manual', actor=actor)
        return db.one('SELECT * FROM cases WHERE id=?', case_id)
    ok, why = False, ''
    if f['type'] in ('duplicate_effect', 'retry_risk'):
        com = f.j('promised', {}).get('commitment_id')
        if com:
            verify.check(db, com, 'manual', actor=actor)
            last = db.one('SELECT verdict FROM ledger_entries WHERE finding_id=? ORDER BY id DESC LIMIT 1', com)
            ok = bool(last and last['verdict'] == 'once')
            why = 'Fresh read: exactly one effect remains' if ok else f"Fresh read still shows: {last['verdict'] if last else 'no read'}"
    elif f['type'] in ('agent_drift', 'config_drift'):
        mv = manifest.latest(db, client['id'])
        snap = loads(client['agent_snapshot'], {}) or {}
        running = str(snap.get('version') or f['agent_version'])
        body = mv.j('body') if mv else {}
        if f['type'] == 'agent_drift':
            ok = bool(mv) and str(body['agent']['approved_agent_version']) == running
            why = (f'Manifest v{mv["version"]} is now approved for the running agent v{running}' if ok
                   else f'Running agent v{running} is still not the approved v{body.get("agent", {}).get("approved_agent_version")}')
        else:
            issues = pipeline.config_issues(body, pipeline.snapshot_for(db, client, running) or snap)
            ok = not issues
            why = 'Live agent prompt now matches the manifest' if ok else 'Still out of sync: ' + '; '.join(i['text'] for i in issues[:2])
    else:
        mv = manifest.latest(db, client['id'])
        scen = trials.scenarios_for_finding(f, mv.j('body')) if mv else []
        if not scen:
            raise CaseError('No trial scenario covers this rule any more; dismiss it with a reason instead')
        tid = trials.create_trial(db, client['id'], runs=3, by=actor, only=scen)
        db.update('cases', {'id': case_id}, status='retesting', verification=f'trial:{tid}', updated_at=t)
        event(db, case_id, actor, 'retest_started', trial=tid, scenarios=scen)
        if client['is_sandbox']:
            trials.run_sandbox_trial(db, tid)
            db.run("UPDATE jobs SET done=1 WHERE kind='trial' AND ref_id=?", tid)
        return db.one('SELECT * FROM cases WHERE id=?', case_id)
    _close_or_keep(db, c, f, ok, why, actor)
    return db.one('SELECT * FROM cases WHERE id=?', case_id)


def _close_or_keep(db, c, f, ok, why, actor, regression=False):
    """regression=True: the check was a retest of future behaviour. It never closes the customer's incident."""
    t = iso(now())
    c = db.one('SELECT * FROM cases WHERE id=?', c['id'])
    if ok and regression and c['customer_contact'] == 'needed':
        db.update('cases', {'id': c['id']}, status='fixed_awaiting_contact', fixed_at=t, regression='passed', updated_at=t)
        event(db, c['id'], actor, 'regression_passed', why=why,
              note='The agent now behaves correctly. The original customer’s outcome is still open: record how they were followed up.')
    elif ok:
        db.update('cases', {'id': c['id']}, status='closed_verified', fixed_at=t, closed_at=t, updated_at=t,
                  regression='passed' if regression else c['regression'])
        db.update('findings', {'id': f['id']}, state='resolved', updated_at=t)
        event(db, c['id'], actor, 'regression_passed' if regression else 'verified_fixed', why=why)
    else:
        db.update('cases', {'id': c['id']}, status='open', updated_at=t, regression='failed' if regression else c['regression'])
        event(db, c['id'], actor, 'verify_failed', why=why)
    sync_incident(db, c['id'])


def resolve_retests(db: Database, trial_id: int):
    """Called when a trial finishes: close the cases whose retest it was, only if every run passed."""
    tr = db.one('SELECT * FROM trials WHERE id=?', trial_id)
    s = loads(tr['summary'], {})
    for c in db.all("SELECT * FROM cases WHERE verification=? AND status='retesting'", f'trial:{trial_id}'):
        f = db.one('SELECT * FROM findings WHERE id=?', c['finding_id'])
        st = s.get('status', {})
        ok = bool(st) and all(v == 'pass' for v in st.values())
        why = (f"Retest trial #{trial_id}: {s.get('passed')}/{s.get('scenarios')} scenarios passed every run" if ok
               else f"Retest trial #{trial_id} still fails: {', '.join(k for k, v in st.items() if v != 'pass')}")
        _close_or_keep(db, c, f, ok, why, 'lignd', regression=True)
