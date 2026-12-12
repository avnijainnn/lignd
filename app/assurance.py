"""Client-scoped appointment evidence and access for the operator app and private skill."""
from __future__ import annotations

from datetime import timedelta

from . import cases, crypto, pipeline, verify
from .db import dumps, iso, now
from .privacy import external_mode, redact_external

STATUSES = ('verified', 'pending', 'unknown', 'contradicted')
ACTIVE = (*STATUSES, 'needs_review')
TOKEN_LIFETIME = timedelta(days=7)


class AssuranceError(ValueError):
    pass


def issue_token(db, client, user):
    if user['agency_id'] != client['agency_id'] or user['role'] not in ('owner', 'operator'):
        raise AssuranceError('Only an authorized operator can create a token for this client.')
    secret = 'lga_' + crypto.token()
    expiry = iso(now() + TOKEN_LIFETIME)
    with db.tx():
        current = db.one('SELECT * FROM users WHERE id=? AND agency_id=?' + (' FOR UPDATE' if db.kind == 'postgres' else ''),
                         user['id'], client['agency_id'])
        if not current or current['role'] not in ('owner', 'operator') or current['session_version'] != user['session_version']:
            raise AssuranceError('Sign in again to create a private skill token.')
        db.run("""INSERT INTO assurance_tokens(agency_id,client_id,user_id,token_hash,expires_at) VALUES (?,?,?,?,?)
                  ON CONFLICT(client_id,user_id) DO UPDATE SET token_hash=excluded.token_hash, expires_at=excluded.expires_at""",
               client['agency_id'], client['id'], user['id'], crypto.token_hash(secret), expiry)
        _token_event(db, client, user, 'assurance_token.issued')
    return secret, expiry


def revoke_token(db, client, user):
    with db.tx():
        db.run('DELETE FROM assurance_tokens WHERE agency_id=? AND client_id=? AND user_id=?',
               user['agency_id'], client['id'], user['id'])
        _token_event(db, client, user, 'assurance_token.revoked')


def _token_event(db, client, user, action):
    db.insert('audit_log', agency_id=user['agency_id'], actor=user['email'], action=action,
              entity='client', entity_id=str(client['id']), detail=dumps({'user_id': user['id']}), at=iso(now()))


def token_scope(db, secret: str):
    if not secret.startswith('lga_') or len(secret) > 128:
        return None
    return db.one("""SELECT t.client_id, t.agency_id, u.id AS user_id, u.name
                     FROM assurance_tokens t JOIN users u ON u.id=t.user_id AND u.agency_id=t.agency_id
                     JOIN clients c ON c.id=t.client_id AND c.agency_id=t.agency_id
                     WHERE t.token_hash=? AND t.expires_at>? AND u.role IN ('owner','operator')""",
                  crypto.token_hash(secret), iso(now()))


def finding(db, client, finding_id):
    return db.one('SELECT * FROM findings WHERE id=? AND agency_id=? AND client_id=?',
                  finding_id, client['agency_id'], client['id'])


def _record(record):
    if not record:
        return None
    return {key: record.get(key) for key in ('id', 'calendar_id', 'start_at', 'status', 'updated_at')}


def observation_source(observation, approved_system):
    source = observation['source']
    if source == 'highlevel' and approved_system not in (None, 'highlevel') and not observation.j('fields', {}).get('record_scope'):
        # Older builds wrote "highlevel" for every non-sandbox read. Preserve the stored audit row.
        return None
    return source


def evidence(db, client, f, *, observation=None, case=None, state=None, external=False):
    if observation is None:
        observation = db.one('SELECT * FROM observations WHERE finding_id=? ORDER BY id DESC LIMIT 1', f['id'])
    if case is None:
        case = cases.case_for_finding(db, f['id'])
    if state is None:
        state = pipeline.call_state(db, f['call_id']) if f['call_id'] else None
    fields = observation.j('fields', {}) if observation else {}
    p = f.j('promised', {})
    record = fields.get('selected_record')
    if 'selected_record' not in fields:
        old = fields.get('records') or []
        record = next((r for r in old if r.get('id') == p.get('appointment_id')), old[0] if old else None)
    waiting = bool(f['state'] in ACTIVE + ('open',) and state and state['status'] != 'ingested'
                   and pipeline.needs_assessment(state) and f['type'] not in ('agent_drift', 'config_drift'))
    status = 'pending' if waiting else f['state']
    reason = 'A newer call snapshot is waiting for assessment.' if waiting else f['reason']
    if waiting and state['coverage'] == 'reassessment_failed':
        status, reason = 'unknown', 'The newer call snapshot could not be assessed.'
    excerpts = {role: [redact_external(e.get('quote'))[:300] for e in p.get('evidence', [])
                       if e.get('role') == role and e.get('quote')][-4:] for role in ('caller', 'agent')}
    span = f.j('span', {})
    if f['type'] != 'booking' and span.get('quote') and not excerpts['agent']:
        excerpts['agent'] = [redact_external(span['quote'])[:300]]
    excerpts_available = not external or external_mode(client) != 'off'
    review = status == 'needs_review'
    status = 'unknown' if review else status
    approved = verify._body(db, f).get('record', {}).get('system') if observation else None
    schedule = db.val("SELECT MIN(run_at) FROM jobs WHERE kind='recheck' AND ref_id=? AND done=0", f['id'])
    return {
        'finding_id': f['id'], 'client_id': client['id'], 'call_id': f['call_id'], 'type': f['type'],
        'status': status, 'reason': reason, 'timezone': client['timezone'],
        'appointment_intent_source': 'tool_call' if p.get('backend') == 'tool' else 'transcript',
        'action': p.get('action'), 'requested_at': p.get('start_at'), 'requested_time_text': p.get('local_text'),
        'caller_request': excerpts['caller'] if excerpts_available else [],
        'agent_promise': excerpts['agent'] if excerpts_available else [], 'excerpts_available': excerpts_available,
        'read_at': observation['read_at'] if observation else None,
        'read_source': observation_source(observation, approved) if observation else None,
        'read_stage': observation['stage'] if observation else None,
        'evidence_grade': observation['evidence_grade'] if observation else None,
        'record': _record(record), 'original_record': _record(fields.get('original_record')),
        'original_slot': fields.get('original_slot'), 'next_read_at': schedule if not waiting else None,
        'case': {k: case[k] for k in ('id', 'status', 'customer_contact', 'fixed_at')} if case else None,
        'review_required': review, 'prior_state': f['prior_state'], 'superseded_by': f['superseded_by'],
        'reassessment_pending': waiting and status == 'pending',
        'can_recheck': f['type'] in cases.RECORD_TYPES and status in STATUSES and not waiting,
        'analysis_run_id': f['analysis_run_id'],
    }


def recheck(db, client, finding_id, actor, *, external=False):
    with db.tx():
        f = finding(db, client, finding_id)
        if not f:
            return None
        if f['call_id']:
            pipeline.call_state(db, f['call_id'], lock=True)
        f = finding(db, client, finding_id)
        if not evidence(db, client, f)['can_recheck']:
            raise AssuranceError('The current finding is unavailable for recheck.')
        out = verify.check(db, finding_id, 'manual', actor=actor)
        return evidence(db, client, out, external=external)


_AUDIT_FROM = 'FROM findings f JOIN calls c ON c.id=f.call_id JOIN call_state s ON s.call_id=c.id'
_AUDIT_SCOPE = """ WHERE f.agency_id=? AND f.type='booking' AND c.source<>'trial'
                     AND COALESCE(c.started_at,c.received_at)>=?
                     AND f.state IN ('verified','pending','unknown','contradicted','needs_review') """
_REASSESSING = 'COALESCE(s.latest_revision,0)>COALESCE(s.processed_revision,0)'
_AUDIT_STATE = f"""CASE WHEN {_REASSESSING}
                       THEN CASE WHEN s.coverage='reassessment_failed' THEN 'unknown' ELSE 'pending' END
                       WHEN f.state='needs_review' THEN 'unknown' ELSE f.state END"""


def outcome_counts(db, agency_id, *, days=30, client_id=None):
    since = iso(now() - timedelta(days=days))
    scope = _AUDIT_SCOPE + (' AND f.client_id=?' if client_id is not None else '')
    params = (agency_id, since) if client_id is None else (agency_id, since, client_id)
    rows = db.all(f'SELECT {_AUDIT_STATE} AS verdict, COUNT(*) AS n {_AUDIT_FROM} {scope} GROUP BY 1', *params)
    return {**dict.fromkeys(STATUSES, 0), **{r['verdict']: r['n'] for r in rows}}


def audit(db, client, *, days=30, limit=25, before_id=None):
    if not 1 <= days <= 90 or not 1 <= limit <= 50:
        raise AssuranceError('Use a period of 1–90 days and a page size of 1–50.')
    since = iso(now() - timedelta(days=days))
    params = (client['agency_id'], since, client['id'])
    rows = db.all(f"""SELECT f.id AS finding_id, f.call_id, f.promised, {_AUDIT_STATE} AS status,
                               f.appointment_at, f.updated_at, k.status AS case_status, k.customer_contact
                        {_AUDIT_FROM} LEFT JOIN cases k ON k.finding_id=f.id {_AUDIT_SCOPE}
                        AND f.client_id=? {'AND f.id<?' if before_id is not None else ''} ORDER BY f.id DESC LIMIT ?""",
                  *params, *((before_id,) if before_id is not None else ()), limit + 1)
    items = [dict({k: v for k, v in row.items() if k != 'promised'}, action=row.j('promised', {}).get('action')) for row in rows[:limit]]
    return {'client_id': client['id'], 'name': client['name'], 'days': days, 'since': since,
            'counts': outcome_counts(db, client['agency_id'], days=days, client_id=client['id']),
            'items': items, 'next_before_id': items[-1]['finding_id'] if len(rows) > limit else None}


def appointment_exceptions(db, client, since):
    """Internal evidence for all current exceptions, including corrected records still awaiting contact."""
    return db.all(f"""SELECT f.id AS finding_id, f.promised, f.state, {_AUDIT_STATE} AS status,
                            {_REASSESSING} AS reassessing, o.fields, o.verdict, o.reason, o.read_at,
                            k.status AS case_status, k.customer_contact
                       {_AUDIT_FROM}
                       LEFT JOIN cases k ON k.finding_id=f.id AND k.agency_id=f.agency_id AND k.client_id=f.client_id
                       LEFT JOIN observations o ON o.id=(SELECT MAX(x.id) FROM observations x
                                                          WHERE x.finding_id=f.id AND x.agency_id=f.agency_id)
                       {_AUDIT_SCOPE} AND f.client_id=? AND c.client_id=f.client_id AND c.agency_id=f.agency_id
                       AND ({_AUDIT_STATE}<>'verified' OR k.status='fixed_awaiting_contact')
                       ORDER BY f.id DESC""", client['agency_id'], since, client['id'])
