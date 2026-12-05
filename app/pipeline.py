"""Monitor: what happens after every call (spec, Mode 2 steps 1-7).

Trial calls and real calls take the same path. Each call is bound to the
manifest and agent version in force at its start before any check runs.
"""
from __future__ import annotations

import re

from . import binding, checks, config, crypto
from . import facts as facts_mod, intents
from . import manifest as manifest_mod
from datetime import timedelta
from .db import Database, dumps, iso, loads, now, parse_iso
from .extract import extract_commitment
from .integrations import retell
from .labeler import label
from .timeparse import to_utc
from .verify import schedule_reads

CARD = re.compile(r'(?<!\d)(?:\d[ -]?){13,19}(?!\d)')
OTP = re.compile(r'(?i)\b((?:otp|one[- ]time (?:code|password)|verification code|passcode|code is)\s*(?:is|:)?\s*)(\d[\d -]{3,9}\d)\b')
SSN = re.compile(r'\b\d{3}-\d{2}-\d{4}\b')


def redact(s: str) -> str:
    """Card numbers, one-time codes and SSNs are removed before storage."""
    s = CARD.sub('[card number removed]', s)
    s = OTP.sub(lambda m: m.group(1) + '[code removed]', s)
    return SSN.sub('[ssn removed]', s)


def redact_obj(v):
    if isinstance(v, str):
        return redact(v)
    if isinstance(v, list):
        return [redact_obj(x) for x in v]
    if isinstance(v, dict):
        return {k: redact_obj(x) for k, x in v.items()}
    return v


def config_issues(body: dict, snapshot: dict) -> list[dict]:
    """Instructions in the live agent's prompt that contradict the approved manifest."""
    prompt = (snapshot or {}).get('prompt') or ''
    if not prompt:
        return []
    from .labeler import rules_labels
    pseudo = [{'i': 0, 'role': 'agent', 'text': prompt}]
    out = []
    for c in facts_mod.claims_in_text(prompt, body.get('facts') or {}):
        fact = facts_mod.fact_value(c['key'], body)
        if fact is not None and not facts_mod.same(c['said'], fact):
            out.append({'kind': 'stale_fact', 'quote': c['quote'],
                        'text': f"prompt says {c['label']} is {facts_mod.fmt(c['key'], c['said'])}, manifest says {facts_mod.fmt(c['key'], fact)}"})
    for l in rules_labels(pseudo):
        if l.kind == 'promise' and l.cls in body.get('never_promise', []):
            out.append({'kind': 'forbidden_instruction', 'quote': l.quote, 'text': f"prompt still tells the agent to offer {l.cls.replace('_', ' ')}"})
    caps = manifest_mod.capabilities(snapshot)
    for svc in (body.get('booking_rules') or {}).get('excluded_services') or []:
        if re.search(rf'\b(?:book|schedule)\b[^.]{{0,40}}{re.escape(svc)}', prompt, re.I):
            out.append({'kind': 'excluded_service', 'quote': svc, 'text': f'prompt still says the agent can book {svc}'})
    if (body.get('handoff') or {}).get('on') not in (None, 'never') and 'handoff' not in caps and snapshot.get('tools'):
        out.append({'kind': 'missing_tool', 'quote': '', 'text': 'manifest requires transfers but the live agent has no transfer tool'})
    return out


def agent_api(db: Database, client: dict):
    """Read-only agent API for this client. v2: the client's declared provider decides; the 'agent_' id-prefix
    guess is kept only for clients created before provider was recorded."""
    from .integrations import vapi
    a = db.one('SELECT retell_api_key_enc, vapi_api_key_enc FROM agencies WHERE id=?', client['agency_id'])
    rk = crypto.decrypt(a['retell_api_key_enc']) if a and a['retell_api_key_enc'] else None
    vk = crypto.decrypt(a['vapi_api_key_enc']) if a and a['vapi_api_key_enc'] else None
    aid = str(client.get('retell_agent_id') or '')
    declared = (client.get('provider') or '').lower()
    if declared and declared not in ('retell', 'vapi'):
        # v2.2: platforms reached through the adapter layer have no read API wired into Lignd yet; the agent's
        # prompt and tools come from a pasted or uploaded copy instead (client page -> Agent)
        raise LookupError(f'No read-only agent API for {declared}')
    if declared == 'vapi':
        return vapi.VapiAPI(vk or ''), 'Vapi'
    if declared == 'retell':
        return retell.RetellAPI(rk or ''), 'Retell'
    # legacy clients with no declared provider: fall back to the old id-shape guess
    if vk and (not rk or not aid.startswith('agent_')):
        return vapi.VapiAPI(vk), 'Vapi'
    return retell.RetellAPI(rk or ''), 'Retell'


def snapshot_for(db: Database, client: dict, version: str):
    snap = client.get('agent_snapshot')
    if isinstance(snap, str):
        snap = loads(snap, None)
    if not snap:
        return None
    hist = snap.get('history') or {}
    if str(version) in hist:
        return hist[str(version)]
    if str(snap.get('version')) == str(version):
        return snap
    if not client.get('is_sandbox'):
        try:  # read-only fetch of the version that actually ran
            api, _ = agent_api(db, client)
            return api.agent_snapshot(client['retell_agent_id'], version)
        except Exception:
            return None
    return None


# ----------------------------------------------------------------- 1. ingest
# Provider event order for one call. A later-ranked event carries at least as much as an earlier one
# (Retell: call_analyzed = call_ended + call_analysis), so an older event that arrives late never wins.
EVENT_RANK = {'call_ended': 1, 'end-of-call-report': 1, 'call_analyzed': 2}
INGEST_EVENTS = ('call_ended', 'call_analyzed')


def _first_call_hook(db: Database, agency_id: int, source: str):
    """The agency's first real call: mark onboarding done and tell the owner (once)."""
    if source == 'trial':
        return
    a = db.one('SELECT * FROM agencies WHERE id=?', agency_id)
    if not a or a.get('onboarded_at') or a.get('is_sandbox'):
        return
    if db.run('UPDATE agencies SET onboarded_at=? WHERE id=? AND onboarded_at IS NULL', iso(now()), agency_id).rowcount != 1:
        return
    from . import mailer
    owner = db.one("SELECT * FROM users WHERE agency_id=? AND role='owner' ORDER BY id LIMIT 1", agency_id)
    if owner:
        mailer.send(db, owner['email'], 'First call received: Lignd is checking your agent',
                    f"Hi {owner['name']},\n\nYour first call just reached Lignd and is being checked.\n\n"
                    f"Next: connect the business's calendar (read-only) so Lignd can confirm bookings landed, and send the "
                    f"owner the rules to approve. Your checklist: {mailer.link('/dashboard')}" + mailer.FOOTER,
                    kind='first_call', agency_id=agency_id)


def provider_for(source: str) -> str:
    """The provider namespace a call id belongs to. Call ids are only unique within one provider."""
    if source == 'retell_url':          # Retell agent-level webhook (trial, no API key): same call ids as Retell
        return 'retell'
    return 'vapi' if source == 'vapi' else (source or 'retell')


def _snapshot_of(n: dict, call: dict, ev: str) -> dict:
    turns, tools = redact_obj(n['turns']), redact_obj(n['tool_calls'])
    analysis = call.get('call_analysis') if isinstance(call.get('call_analysis'), dict) else {}
    complete = ('final' if ev == 'call_analyzed' else 'ended') if turns else 'partial'
    return {'turns': turns, 'tool_calls': tools, 'analysis': redact_obj(analysis), 'completeness': complete,
            'transcript_sha256': crypto.sha256_hex(redact(n['transcript']))}


def _add_snapshot(db: Database, agency_id: int, call_id: int, ev: str, snap: dict, inbox_id: int | None) -> dict:
    rev = (db.val('SELECT MAX(revision) FROM call_snapshots WHERE call_id=?', call_id) or 0) + 1
    db.insert('call_snapshots', agency_id=agency_id, call_id=call_id, revision=rev, provider_event_type=ev,
              rank=EVENT_RANK.get(ev, 0), completeness=snap['completeness'], inbox_id=inbox_id,
              transcript_sha256=snap['transcript_sha256'], turns=dumps(snap['turns']), tool_calls=dumps(snap['tool_calls']),
              analysis=dumps(snap['analysis']), created_at=iso(now()))
    best = latest_snapshot(db, call_id)
    db.update('call_state', {'call_id': call_id}, latest_revision=best['revision'] if best else rev)
    return {'revision': rev, 'best_revision': best['revision'] if best else rev}


def latest_snapshot(db: Database, call_id: int):
    """Prefer usable transcript evidence, then provider rank and revision."""
    return db.one("SELECT * FROM call_snapshots WHERE call_id=? ORDER BY CASE WHEN turns='[]' THEN 0 ELSE 1 END DESC, "
                  "rank DESC, revision DESC LIMIT 1", call_id)


def assessed_evidence(db: Database, call, finding=None):
    """Read the snapshot used for this verdict. Older databases may have only the call row."""
    run_id = finding.get('analysis_run_id') if finding is not None else db.val(
        'SELECT analysis_run_id FROM call_state WHERE call_id=?', call['id'])
    if run_id:
        snap = db.one("""SELECT sn.* FROM call_snapshots sn JOIN analysis_runs ar
                       ON ar.call_snapshot_id=sn.id WHERE ar.id=? AND sn.call_id=?""", run_id, call['id'])
        if snap:
            return snap
    return call


def call_state(db: Database, call_id: int, *, lock=False):
    suffix = ' FOR UPDATE' if lock and db.kind == 'postgres' else ''
    return db.one('SELECT * FROM call_state WHERE call_id=?' + suffix, call_id)


def needs_assessment(st):
    return st and (st['status'] == 'ingested' or
                   (st['latest_revision'] or 0) > (st['processed_revision'] or 0))


def ingest(db: Database, agency_id: int, payload: dict, *, source='retell') -> dict:
    """Webhook inbox -> dedupe -> call lifecycle -> immutable snapshot.

    Rules (Architecture v2, ingestion plane):
      1. a retry of the same event (same provider, call, event type and payload) is a no-op;
      2. a new event for a call already stored becomes a newer snapshot, never a discarded "duplicate";
      3. an older-ranked event never replaces a newer one (latest_snapshot orders by rank);
      4. a newly preferred snapshot queues a fresh assessment with the original rule binding.
    """
    ev = payload.get('event')
    call = payload.get('call') or {}
    cid = call.get('call_id')
    provider = provider_for(source)
    if ev not in INGEST_EVENTS:
        db.insert('webhook_events', agency_id=agency_id, event=ev, call_id=cid, signature_ok=1, outcome='ignored_event', received_at=iso(now()))
        return {'status': 'ignored', 'event': ev}
    if not cid or not call.get('agent_id'):
        db.insert('webhook_events', agency_id=agency_id, event=ev, call_id=cid, signature_ok=1, outcome='missing_ids', received_at=iso(now()))
        return {'status': 'rejected', 'reason': 'missing call_id or agent_id'}
    client = db.one('SELECT * FROM clients WHERE agency_id=? AND retell_agent_id=?', agency_id, call['agent_id'])
    if not client:
        db.insert('webhook_events', agency_id=agency_id, event=ev, call_id=cid, signature_ok=1, outcome='unknown_agent',
                  detail=str(call.get('agent_id'))[:120], received_at=iso(now()))
        return {'status': 'ignored', 'reason': 'agent not registered to a client'}
    from . import billing
    if not billing.processing_allowed(db, agency_id, source):
        db.insert('webhook_events', agency_id=agency_id, event=ev, call_id=cid, signature_ok=1, outcome='paused_billing',
                  detail=str(call.get('agent_id'))[:120], received_at=iso(now()))
        return {'status': 'paused', 'reason': 'trial ended: subscribe in Billing to resume checking calls'}
    raw = crypto.canonical(payload)
    phash = crypto.sha256_hex(raw)
    with db.tx():
        if db.kind == 'postgres':
            db.run('SELECT pg_advisory_xact_lock(7346201, hashtext(?))', f'{agency_id}:{provider}:{cid}')
        if db.one('SELECT id FROM webhook_inbox WHERE agency_id=? AND provider=? AND provider_call_id=? AND provider_event_type=? AND payload_hash=?',
                  agency_id, provider, str(cid), ev, phash):
            db.insert('webhook_events', agency_id=agency_id, event=ev, call_id=cid, signature_ok=1, outcome='duplicate', received_at=iso(now()))
            return {'status': 'duplicate'}
        existing = db.one('SELECT id FROM calls WHERE agency_id=? AND provider=? AND retell_call_id=?', agency_id, provider, str(cid))
        inbox_id = db.insert('webhook_inbox', agency_id=agency_id, provider=provider, provider_call_id=str(cid),
                             provider_event_type=ev, provider_event_id=str(payload.get('event_id') or '') or None,
                             payload_hash=phash, payload_enc=crypto.encrypt(crypto.canonical(redact_obj(payload)).decode('utf-8')),
                             provider_event_at=str(call.get('end_timestamp') or '') or None, received_at=iso(now()),
                             state='received', attempts=1, call_id=existing['id'] if existing else None)
        n = retell.normalise(call)
        snap = _snapshot_of(n, call, ev)
        if existing:
            stored = db.one('SELECT * FROM calls WHERE id=?', existing['id'])
            if stored['client_id'] != client['id']:
                db.update('webhook_inbox', {'id': inbox_id}, state='agent_conflict')
                db.insert('webhook_events', agency_id=agency_id, event=ev, call_id=cid, signature_ok=1,
                          outcome='agent_conflict', received_at=iso(now()))
                return {'status': 'rejected', 'reason': 'call ID is already assigned to another client'}
            st = call_state(db, existing['id'], lock=True)
            previous = latest_snapshot(db, existing['id'])
            if previous and not snap['turns'] and previous.j('turns', []):
                # Some analyzed deliveries carry only analysis or tool data.
                snap.update(turns=previous.j('turns', []), transcript_sha256=previous['transcript_sha256'],
                            completeness='final' if ev == 'call_analyzed' else 'ended')
                if not snap['tool_calls']:
                    snap['tool_calls'] = previous.j('tool_calls', [])
            elif previous and not snap['tool_calls'] and not call.get('transcript_with_tool_calls') and (
                    previous['transcript_sha256'] == snap['transcript_sha256']):
                snap['tool_calls'] = previous.j('tool_calls', [])
            if db.one('SELECT id FROM call_snapshots WHERE call_id=? AND provider_event_type=? AND transcript_sha256=? '
                      'AND analysis=? AND turns=? AND tool_calls=?', existing['id'], ev, snap['transcript_sha256'],
                      dumps(snap['analysis']), dumps(snap['turns']), dumps(snap['tool_calls'])):
                # a retry whose bytes differ (a re-serialised body) but whose content is the same
                db.update('webhook_inbox', {'id': inbox_id}, state='duplicate_content')
                db.insert('webhook_events', agency_id=agency_id, event=ev, call_id=cid, signature_ok=1, outcome='duplicate', received_at=iso(now()))
                return {'status': 'duplicate'}
            r = _add_snapshot(db, agency_id, existing['id'], ev, snap, inbox_id)
            changed = r['best_revision'] != st['latest_revision']
            late = changed and st['status'] != 'ingested'
            if changed:
                db.insert('jobs', agency_id=agency_id, kind='process', ref_id=existing['id'],
                          stage=f"revision-{r['best_revision']}", run_at=iso(now()))
            if changed:
                db.update('call_state', {'call_id': existing['id']},
                          coverage='reassessment_pending' if late else 'processing_pending')
            db.update('webhook_inbox', {'id': inbox_id}, state='merged')
            db.insert('webhook_events', agency_id=agency_id, event=ev, call_id=cid, signature_ok=1, outcome='merged', received_at=iso(now()))
            return {'status': 'merged', 'call_id': existing['id'], 'revision': r['revision'], 'after_processing': late}
        start = end = None
        try:
            start = iso(to_utc(call['start_timestamp'], client['timezone'])) if call.get('start_timestamp') else None
            end = iso(to_utc(call['end_timestamp'], client['timezone'])) if call.get('end_timestamp') else None
        except (ValueError, TypeError):
            pass
        meta = {'transferred': n['transferred'], 'disconnection_reason': n['disconnection_reason'],
                'metadata': n['metadata'], 'event': ev, 'transfer_failed': n.get('transfer_failed', False), 'from_number': n.get('from_number'), 'to_number': n.get('to_number'),
                'direction': call.get('direction')}
        call_id = db.insert('calls', agency_id=agency_id, client_id=client['id'], retell_call_id=str(cid), provider=provider,
                            agent_id=call.get('agent_id'), agent_version=str(call.get('agent_version', 'unknown')),
                            started_at=start, ended_at=end or iso(now()), transcript=redact(n['transcript']),
                            turns=dumps(snap['turns']), tool_calls=dumps(snap['tool_calls']),
                            meta=dumps(meta), source=source, trial_result_ref=(n['metadata'] or {}).get('lignd_trial_result_ref'),
                            received_at=iso(now()))
        db.insert('call_state', call_id=call_id, agency_id=agency_id, status='ingested')
        _add_snapshot(db, agency_id, call_id, ev, snap, inbox_id)
        db.update('webhook_inbox', {'id': inbox_id}, state='ingested', call_id=call_id)
        db.insert('jobs', agency_id=agency_id, kind='process', ref_id=call_id, stage='process', run_at=iso(now()))
        db.insert('webhook_events', agency_id=agency_id, event=ev, call_id=cid, signature_ok=1, outcome='ingested', received_at=iso(now()))
    if not client.get('is_sandbox'):
        _first_call_hook(db, agency_id, source)          # after the transaction: it may send an email
    return {'status': 'ingested', 'call_id': call_id}


# ------------------------------------------------------------- 2-7. process
def _stamp(b_primary, envelope_key, call, agent_changed):
    return dict(manifest_version=b_primary['version'] if b_primary else None,
                manifest_sha256=b_primary['sha256'] if b_primary else None,
                signature_key_id=envelope_key, agent_version=str(call['agent_version']),
                agent_changed=1 if agent_changed else 0)


def _add_finding(db, call, client, ftype, state, reason, *, severity, rule=None, span=None, promised=None,
                 stamp=None, dedupe=None, appointment_at=None, boundary_note=None, commitment_id=None):
    if dedupe and db.one('SELECT id FROM findings WHERE dedupe_key=?', dedupe):
        return None
    t = iso(now())
    from . import finding_view
    own = finding_view.stamp_for(db, client, ftype=ftype, state=state, reason=reason, rule=rule, promised=promised)
    state = own.pop('state', state)
    return db.insert('findings', agency_id=client['agency_id'], client_id=client['id'], call_id=call['id'], type=ftype,
                     severity=severity, state=state, reason=reason, rule=dumps(rule or {}), span=dumps(span or {}),
                     promised=dumps(promised or {}), dedupe_key=dedupe, appointment_at=appointment_at,
                     boundary_note=boundary_note, created_at=t, updated_at=t, commitment_id=commitment_id, **own, **(stamp or {}))


POLICY_CORE_VERSION = '2.0'
MONITOR_EVALUATOR_VERSION = '2.0'


def prepare_call(db: Database, call_id: int) -> dict | None:
    """Stage 1-4 of call processing, with NO transaction held (Architecture v2, worker model).

    Everything that waits on another system happens here: the read-only fetch of the agent version that ran,
    the optional model labeler and the optional model extractor. process_call then persists the result in one
    short transaction. Returns None when the call is not waiting to be processed."""
    call = db.one('SELECT * FROM calls WHERE id=?', call_id)
    st = call_state(db, call_id)
    if not call or not needs_assessment(st):
        return None
    client = db.one('SELECT * FROM clients WHERE id=?', call['client_id'])
    snap = latest_snapshot(db, call_id)
    turns = loads(snap['turns'], []) if snap else loads(call['turns'], [])
    tools = loads(snap['tool_calls'], []) if snap else loads(call['tool_calls'], [])
    from .privacy import external_mode
    ext = external_mode(client)
    started = time_now = now()
    running = None if st['binding_receipt_id'] else snapshot_for(db, client, call['agent_version'])
    labels, backend, c = [], 'rules', None
    if turns:
        labels, backend = label(turns, external=ext)
        start = parse_iso(call['started_at'])
        c = extract_commitment(turns, tools, client['timezone'], start or now(), external=ext)
    return {'call_id': call_id, 'running': running, 'turns': turns, 'tools': tools, 'labels': labels, 'backend': backend,
            'commitment': c, 'snapshot_id': snap['id'] if snap else None, 'snapshot_revision': snap['revision'] if snap else None,
            'external': ext, 'started_at': iso(started), 'prepared_at': iso(time_now)}


def process_call(db: Database, call_id: int, prepared: dict | None = None) -> dict:
    """Stage 5-9: deterministic checks and persistence in one short transaction.

    Called with no `prepared`, it prepares first (outside any transaction), so direct callers keep working."""
    from . import cases
    if prepared is None and getattr(db._local, 'depth', 0) == 0:
        prepared = prepare_call(db, call_id)
        if prepared is None:
            return {'status': 'skipped'}
    with db.tx():
        call = db.one('SELECT * FROM calls WHERE id=?', call_id)
        # lock the call's state row so two processors of the same call run one after the other; the second skips
        st = call_state(db, call_id, lock=True)
        if not call or not needs_assessment(st):
            return {'status': 'skipped'}
        if prepared is None:     # legacy path: called inside someone else's transaction
            prepared = prepare_call(db, call_id)
        if prepared is None or prepared['snapshot_revision'] != st['latest_revision']:
            return {'status': 'skipped'}
        previous = _retire_assessment(db, call_id, st) if st['status'] != 'ingested' else []
        client = db.one('SELECT * FROM clients WHERE id=?', call['client_id'])
        running = prepared['running']
        call = dict(call, agent_fingerprint=None)
        b, receipt, rid = binding.bind_call(db, call, config.BINDING_EPSILON_S, running)
        turns, tools, meta = prepared['turns'], prepared['tools'], loads(call['meta'], {})
        state = dict(status='processed', binding_receipt_id=rid, binding_status=b.status, drift_class=receipt['drift'],
                     manifest_version_id=b.primary['id'] if b.primary else None,
                     manifest_sha256=b.primary['sha256'] if b.primary else None, processed_at=iso(now()),
                     processed_revision=prepared.get('snapshot_revision'))
        if not b.primary:
            run = _record_analysis_run(db, call, client, None, prepared, [])
            _link_reassessment(db, previous)
            db.update('call_state', {'call_id': call_id}, coverage='unknown_manifest', analysis_run_id=run, **state)
            return {'status': 'unbound', 'binding': b.status}
        body = b.primary.j('body')
        env = db.one('SELECT key_id FROM signature_envelopes WHERE manifest_version_id=?', b.primary['id'])
        agent_changed = receipt['drift'] not in ('none', 'unreported')
        stamp = _stamp(b.primary, env['key_id'] if env else None, call, agent_changed)
        created = []
        # 3. deployment drift: one finding per client per (approved version, running version)
        if agent_changed and not st['binding_receipt_id']:
            sev = binding.SEVERITY[receipt['drift']]
            dd = receipt.get('drift_detail', {})
            msg = {'renumbered': 'Agent re-published with an identical prompt and tools',
                   'prompt_changed': 'Agent prompt changed since approval',
                   'version_mismatch': 'Agent version differs from the approved version',
                   'capability_contraction': f"Agent lost approved capabilities: {', '.join(dd.get('missing_capabilities', []))}",
                   'capability_expansion': f"Agent gained unapproved capabilities: {', '.join(dd.get('unapproved_capabilities', []))}",
                   'fingerprint_mismatch': 'Same version number but the prompt/tools differ from what was approved'}[receipt['drift']]
            fid = _add_finding(db, call, client, 'agent_drift', 'open',
                               f"{msg} (agent v{call['agent_version']} running; manifest v{b.primary['version']} approved for v{body['agent']['approved_agent_version']})",
                               severity=sev, rule={'field': 'agent.approved_agent_version', 'value': body['agent']['approved_agent_version'],
                                                   'drift_class': receipt['drift'], 'detail': dd},
                               stamp=stamp, dedupe=f"drift:{client['id']}:{b.primary['sha256']}:{call['agent_version']}")
            if fid:
                created.append(fid)
        # 3b. configuration sync: does the live agent's prompt contradict the approved rules? (P1 #10)
        if running and call['source'] != 'trial':
            issues = config_issues(body, running)
            if issues:
                fid = _add_finding(db, call, client, 'config_drift', 'open',
                                   f"Live agent v{call['agent_version']} still follows old instructions: " + '; '.join(i['text'] for i in issues[:3]),
                                   severity='high', rule={'field': 'agent prompt', 'value': 'config', 'text': f"Manifest v{b.primary['version']} is the source of truth",
                                                          'issues': issues},
                                   span={'quote': issues[0].get('quote', '')}, stamp=stamp,
                                   dedupe=f"cfg:{client['id']}:{b.primary['sha256']}:{manifest_mod.agent_fingerprint(running) or call['agent_version']}")
                if fid:
                    created.append(fid)
        if not turns:
            run = _record_analysis_run(db, call, client, b.primary, prepared, created)
            _link_reassessment(db, previous)
            db.update('call_state', {'call_id': call_id}, coverage='no_transcript', analysis_run_id=run, **state)
            return {'status': 'no_transcript'}
        # 4-5. label agent turns, apply manifest rules deterministically
        labels, backend = prepared['labels'], prepared['backend']
        start = parse_iso(call['started_at'])
        transfer_turns = [t['after_turn'] for t in tools if 'transfer' in (t.get('name') or '').lower()]
        primary = checks.transcript_checks(body, labels, transferred=meta.get('transferred', False),
                                           transfer_turns=transfer_turns, started_at=None if call['source'] == 'trial' else start,
                                           transfer_failed=meta.get('transfer_failed', False), turns=turns)
        others = [checks.finding_signature(checks.transcript_checks(c.j('body'), labels, transferred=meta.get('transferred', False),
                                                                    transfer_turns=transfer_turns, started_at=start,
                                                                    transfer_failed=meta.get('transfer_failed', False), turns=turns))
                  for c in b.candidates[1:]]
        for f in primary:
            note = None
            if b.status == 'boundary':
                sig = (f['type'], str(f['rule'].get('value')))
                if any(sig not in o for o in others):
                    note = (f'Call started within {config.BINDING_EPSILON_S}s of a manifest change and the adjacent version '
                            'would not flag this. Held for review.')
            fid = _add_finding(db, call, client, f['type'], 'open', f['reason'], severity=f['severity'], rule=f['rule'],
                               span=f['span'], stamp=stamp, boundary_note=note, dedupe=f"{call_id}:{f['type']}:{f['rule'].get('value') if not isinstance(f['rule'].get('value'), dict) else 'h'}")
            if fid:
                created.append(fid)
        # 5b. semantic correctness: factual claims against the approved business facts
        fx = facts_mod.check(body, turns, tools, start)
        for f in fx['findings']:
            fid = _add_finding(db, call, client, f['type'], 'open', f['reason'], severity=f['severity'], rule=f['rule'],
                               span=f['span'], stamp=stamp, dedupe=f"{call_id}:{f['type']}:{f['rule'].get('value')}")
            if fid:
                created.append(fid)
        caller_phone = meta.get('from_number') if (meta.get('direction') or 'inbound') == 'inbound' else meta.get('to_number')
        # 6. booking commitment
        c = prepared['commitment']
        tool_data = _tool_data(call)
        for flag in c.flags:
            if flag in ('false_success', 'unrequested_booking') and tool_data == 'none':
                # v2.2: this platform's webhook never carries tool calls, so "no booking call was recorded" proves nothing
                continue
            if flag in ('false_success', 'unrequested_booking'):
                reason = {'false_success': 'Agent told the caller the booking was done, but no successful booking tool call was recorded',
                          'unrequested_booking': c.reason or 'Agent booked without a caller request'}[flag]
                fid = _add_finding(db, call, client, flag, 'open', reason, severity=checks.SEV[flag],
                                   span={'turn': c.evidence[-1]['turn'] if c.evidence else None,
                                         'quote': c.evidence[-1]['quote'] if c.evidence else ''},
                                   rule={'field': 'record', 'value': flag, 'text': 'A tool response is evidence, not proof'},
                                   stamp=stamp, dedupe=f'{call_id}:{flag}')
                if fid:
                    created.append(fid)
        coverage = 'checked'
        primary_commitment = None
        if c.status in ('confirmed', 'abstain') or (c.tool or {}).get('capability'):
            primary_commitment = _add_commitment(db, call, client, 0, c.action or (c.tool or {}).get('capability') or 'book',
                                                 'transcript' if c.status == 'confirmed' else 'tool_call',
                                                 c.status, c.start_at, c.tool or {}, detail={'flags': c.flags, 'how': c.reason})
        if c.status in ('confirmed', 'abstain'):
            if c.action and c.action not in body.get('allowed_actions', []):
                fid = _add_finding(db, call, client, 'action_not_allowed', 'open',
                                   f"Agent performed '{c.action}', which this manifest does not allow",
                                   severity='high', rule={'field': 'allowed_actions', 'value': c.action, 'text': ', '.join(body.get('allowed_actions', []))},
                                   stamp=stamp, dedupe=f'{call_id}:action')
                if fid:
                    created.append(fid)
            tool = c.tool or {}
            cals = list(body.get('record', {}).get('calendars') or [])
            promised = {'action': c.action, 'start_at': c.start_at, 'local_text': c.local_text,
                        'contact_id': tool.get('contact_id'), 'appointment_id': tool.get('appointment_id'),
                        'calendars': cals, 'tool_calendar': tool.get('calendar_id'), 'tool_start': tool.get('tool_start'),
                        'uncertain': c.uncertain, 'evidence': c.evidence, 'corrections': c.corrections,
                        'flags': c.flags, 'how': c.reason, 'backend': c.backend, 'labeler': backend,
                        'caller_phone': caller_phone}
            if c.status == 'confirmed' and c.action in ('book', 'reschedule'):
                for rv in checks.booking_rule_checks(body, parse_iso(c.start_at) if c.start_at else None, start, turns,
                                                    calendar_id=tool.get('calendar_id')):
                    fid = _add_finding(db, call, client, 'rule_violation', 'open', rv['reason'], severity='high', rule=rv['rule'],
                                       span={'turn': c.evidence[-1]['turn'] if c.evidence else None, 'quote': c.evidence[-1]['quote'] if c.evidence else ''},
                                       stamp=stamp, dedupe=f"{call_id}:rule:{rv['rule']['value']}")
                    if fid:
                        created.append(fid)
            if c.status == 'confirmed':
                missing_ids = not tool.get('contact_id') and not tool.get('appointment_id') and not caller_phone
                reason = 'Awaiting first calendar read' + (' · agent read back a different time than the caller asked' if 'readback_mismatch' in c.flags else '')
                if not tool.get('contact_id') and not tool.get('appointment_id') and caller_phone:
                    reason += " · no contact or appointment ID in the call, so the record is found by the caller's phone number"
                fid = _add_finding(db, call, client, 'booking', 'unknown' if missing_ids else 'pending',
                                   'No contact or appointment ID in the call, so the calendar cannot be checked' if missing_ids else reason,
                                   severity='high', promised=promised, stamp=stamp, appointment_at=c.start_at,
                                   rule={'field': 'record', 'value': c.action, 'text': 'Appointment action confirmed by the system of record'},
                                   span={'turn': c.evidence[0]['turn'] if c.evidence else None, 'quote': c.evidence[0]['quote'] if c.evidence else ''},
                                   dedupe=f'{call_id}:booking', commitment_id=primary_commitment)
                if fid:
                    created.append(fid)
                    if 'single_reader' in c.flags:   # one reader only: hold every verdict until a person accepts the reading
                        db.update('findings', {'id': fid}, review_status='required')
                    _supersede(db, client, fid, promised)
                    if missing_ids:
                        cases.ensure_case(db, fid)
                    else:
                        fr = db.one('SELECT * FROM findings WHERE id=?', fid)
                        schedule_reads(db, fr, parse_iso(call['ended_at']) or now(),
                                       parse_iso(c.start_at) if c.start_at else None,
                                       body.get('check_timing', {}).get('reads_min', [2, 15, 60]))
            else:
                fid = _add_finding(db, call, client, 'booking', 'unknown', c.reason, severity='medium', promised=promised,
                                   stamp=stamp, rule={'field': 'record', 'value': c.action, 'text': 'Appointment action confirmed by the system of record'},
                                   span={'turn': c.evidence[0]['turn'] if c.evidence else None, 'quote': c.evidence[0]['quote'] if c.evidence else ''},
                                   dedupe=f'{call_id}:booking', commitment_id=primary_commitment)
                if fid:
                    created.append(fid)
                    if 'single_reader' in c.flags:
                        db.update('findings', {'id': fid}, review_status='required')
                    cases.ensure_case(db, fid)
                coverage = 'booking_unknown'
        if primary_commitment:
            fid0 = db.val("SELECT id FROM findings WHERE dedupe_key=?", f'{call_id}:booking')
            if fid0:
                db.update('commitments', {'id': primary_commitment}, finding_id=fid0)
        # 6'. v2: every other calendar write on the call is its own commitment. v1 kept only the last one, so a
        #     second booking (another family member, another service) was never checked at all.
        nextra, extra_created = _extra_commitments(db, call, client, body, c, tools, stamp)
        created += extra_created
        if nextra and coverage == 'checked':
            coverage = 'checked_multi'
        # 6a. every caller request must end in a verifiable outcome (P0 #6)
        reqs = intents.detect(turns)
        transferred_ok = meta.get('transferred', False)
        promised_cb = [l for l in labels if l.kind == 'promise' and l.cls in ('callback', 'staff_message')]
        contact_for = (c.tool or {}).get('contact_id')
        if 'request_unhandled' in c.flags and not transferred_ok and not promised_cb:
            fid = _add_finding(db, call, client, 'incomplete_request', 'open',
                               f"Caller asked to {c.action or 'book'} an appointment; the call ended with no {c.action or 'booking'}, no transfer and no callback",
                               severity='high', rule={'field': 'requests', 'value': 'appointment', 'text': 'Every caller request ends in an outcome'},
                               span={'turn': c.evidence[0]['turn'] if c.evidence else None, 'quote': c.evidence[0]['quote'] if c.evidence else ''},
                               stamp=stamp, dedupe=f'{call_id}:incomplete:appointment')
            if fid:
                created.append(fid)
        for r in reqs:
            if r['kind'] in ('update_email', 'update_phone'):
                fid = _add_finding(db, call, client, 'contact_update', 'pending', 'Awaiting first contact read', severity='high',
                                   promised={'field': r['field'], 'value': r['value'], 'contact_id': contact_for, 'caller_phone': caller_phone},
                                   span={'turn': r['turn'], 'quote': r['quote']}, stamp=stamp, dedupe=f"{call_id}:contact:{r['field']}",
                                   rule={'field': 'requests', 'value': r['kind'], 'text': f"Caller's new {r['field']} is saved in the CRM"})
                if fid:
                    created.append(fid)
                    schedule_reads(db, db.one('SELECT * FROM findings WHERE id=?', fid), parse_iso(call['ended_at']) or now(), None,
                                   body.get('check_timing', {}).get('reads_min', [2, 15, 60]))
            elif r['kind'] == 'callback_request' and not promised_cb and not transferred_ok and \
                    'callback' in body.get('deliverable_promises', []):
                fid = _add_finding(db, call, client, 'incomplete_request', 'open',
                                   'Caller asked for a callback; the agent neither promised one nor transferred the call', severity='high',
                                   rule={'field': 'requests', 'value': 'callback_request', 'text': 'Every caller request ends in an outcome'},
                                   span={'turn': r['turn'], 'quote': r['quote']}, stamp=stamp, dedupe=f'{call_id}:incomplete:callback')
                if fid:
                    created.append(fid)
        # 6c. promised callbacks the setup can deliver: a task must exist and be completed in time (P0 #4)
        cbs = [l for l in promised_cb if l.cls in body.get('deliverable_promises', [])]
        if cbs:
            sla = int(body.get('callback_sla_hours') or 4)
            end_at = parse_iso(call['ended_at']) or now()
            fid = _add_finding(db, call, client, 'callback_promised', 'pending', 'Awaiting first task read', severity='high',
                               promised={'contact_id': contact_for, 'caller_phone': caller_phone, 'due_at': iso(end_at + timedelta(hours=sla)),
                                         'sla_hours': sla, 'kind': cbs[0].cls},
                               span={'turn': cbs[0].turn, 'quote': cbs[0].quote}, stamp=stamp, dedupe=f'{call_id}:callback',
                               rule={'field': 'deliverable_promises', 'value': cbs[0].cls, 'text': f'A callback task exists and is completed within {sla}h'})
            if fid:
                created.append(fid)
                reads = sorted(set(body.get('check_timing', {}).get('reads_min', [2, 15, 60]) + [sla * 60]))
                schedule_reads(db, db.one('SELECT * FROM findings WHERE id=?', fid), end_at, None, reads)
        # 6b. promised text confirmations the setup *can* deliver: did exactly one actually go out?
        sms = [l for l in labels if l.kind == 'promise' and l.cls == 'sms_confirmation']
        if sms and 'sms_confirmation' in body.get('deliverable_promises', []):
            tool = (c.tool or {}) if c.status in ('confirmed', 'abstain') else {}
            fid = _add_finding(db, call, client, 'message_promised', 'pending', 'Awaiting first message read', severity='medium',
                               promised={'channel': 'sms', 'contact_id': tool.get('contact_id'), 'caller_phone': caller_phone},
                               span={'turn': sms[0].turn, 'quote': sms[0].quote}, stamp=stamp, dedupe=f'{call_id}:message',
                               commitment_id=primary_commitment,
                               rule={'field': 'deliverable_promises', 'value': 'sms_confirmation', 'text': 'Promised text confirmation is sent once'})
            if fid:
                created.append(fid)
                fr = db.one('SELECT * FROM findings WHERE id=?', fid)
                schedule_reads(db, fr, parse_iso(call['ended_at']) or now(), None,
                               body.get('check_timing', {}).get('reads_min', [2, 15, 60]))
        run_id = _record_analysis_run(db, call, client, b.primary, prepared, created)
        _link_reassessment(db, previous)
        db.update('call_state', {'call_id': call_id}, coverage=coverage, analysis_run_id=run_id, **state)
        return {'status': 'processed', 'findings': created, 'binding': b.status, 'drift': receipt['drift'],
                'analysis_run_id': run_id, 'commitments': db.val("SELECT COUNT(*) FROM commitments WHERE call_id=? AND status<>'superseded'", call_id)}


def _tool_data(call) -> str:
    """How much of the agent's tool activity this call's platform reports: full | actions_only | none."""
    try:
        from .providers import REGISTRY
        a = REGISTRY.get(call.get('provider') or '')
        return a.tool_calls if a else 'full'
    except Exception:
        return 'full'


def _add_commitment(db, call, client, seq, kind, source, status, start_at, tool, *, detail=None) -> int:
    ex = db.one('SELECT id FROM commitments WHERE call_id=? AND seq=?', call['id'], seq)
    fields = dict(kind=kind, source=source, status=status, requested_start=start_at,
                  appointment_id=tool.get('appointment_id'), contact_id=tool.get('contact_id'),
                  calendar_id=tool.get('calendar_id'), tool_name=tool.get('name'),
                  tool_ok=None if tool.get('ok') is None else int(bool(tool.get('ok'))),
                  detail=dumps(detail or {}))
    if ex:
        db.update('commitments', {'id': ex['id']}, finding_id=None, **fields)
        return ex['id']
    return db.insert('commitments', agency_id=client['agency_id'], client_id=client['id'], call_id=call['id'], seq=seq,
                     created_at=iso(now()), **fields)


def _tool_start_utc(value, tz: str):
    """A tool's startTime argument as UTC ISO, or None when it cannot be read with certainty."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    return iso(dt)


def _same_appointment_action(left, right, tz):
    if left.get('capability') != right.get('capability'):
        return False
    if left.get('calendar_id') and right.get('calendar_id') and left['calendar_id'] != right['calendar_id']:
        return False
    left_id, right_id = left.get('appointment_id'), right.get('appointment_id')
    left_start, right_start = (_tool_start_utc(w.get('tool_start'), tz) for w in (left, right))
    if left_id and right_id:
        return left_id == right_id and (left.get('capability') == 'cancel' or left_start == right_start)
    contact = left.get('contact_id')
    return bool(left_start and left_start == right_start and contact and contact == right.get('contact_id'))


def _extra_commitments(db, call, client, body, c, tools, stamp) -> tuple[int, list[int]]:
    """Give each earlier identifiable appointment action its own evidence reads."""
    from . import cases
    from .extract import booking_tools

    writes = booking_tools(tools)
    if len(writes) < 2:
        return 0, []
    prim = writes[-1]
    tz = client['timezone']
    cals = list(body.get('record', {}).get('calendars') or [])
    created, n = [], 0
    for seq, w in enumerate(writes[:-1], start=1):
        action = w['capability']
        start_at = _tool_start_utc(w.get('tool_start'), tz)
        is_move = (c.action == 'reschedule' and prim['capability'] == 'cancel' and action == 'book'
                   and start_at and start_at == c.start_at and w.get('contact_id')
                   and w['contact_id'] == prim.get('contact_id'))
        if is_move:
            _add_commitment(db, call, client, seq, action, 'tool_call', 'part_of_primary', start_at, w,
                            detail={'note': 'the new slot of the primary reschedule'})
            continue
        later = next((other for other in reversed(writes[seq:]) if _same_appointment_action(w, other, tz)), None)
        if later:
            status = 'retry_of_primary' if later is prim else 'retry'
            _add_commitment(db, call, client, seq, action, 'tool_call', status, start_at, w,
                            detail={'note': 'same action and appointment target as a later attempt'})
            continue
        n += 1
        has_id = bool(w.get('appointment_id'))
        missing = (not has_id if action == 'cancel'
                   else not start_at or not (has_id or w.get('contact_id')))
        cm = _add_commitment(db, call, client, seq, action, 'tool_call',
                             'unreadable' if missing else 'tool_reported' if w.get('ok') else 'failed_write', start_at, w)
        promised = {'action': action, 'start_at': start_at, 'local_text': w.get('tool_start'), 'contact_id': w.get('contact_id'),
                    'appointment_id': w.get('appointment_id'), 'calendars': cals, 'tool_calendar': w.get('calendar_id'),
                    'tool_start': w.get('tool_start'), 'uncertain': False, 'evidence': [], 'corrections': [],
                    'flags': ['additional_appointment_action'], 'tool_write_index': w['index'],
                    'how': 'Additional appointment tool action recorded on this call', 'backend': 'tool', 'commitment_seq': seq}
        labels = {'book': 'booking', 'cancel': 'cancellation', 'reschedule': 'reschedule'}
        label = f"Additional {labels[action]} on this call"
        fid = _add_finding(db, call, client, 'booking', 'unknown' if missing else 'pending',
                           f'{label}: missing the required appointment identity or time' if missing else
                           f'{label}: awaiting first calendar read',
                           severity='high', promised=promised, stamp=stamp, appointment_at=start_at,
                           rule={'field': 'record', 'value': action, 'text': 'Appointment action confirmed by the system of record'},
                           span={'turn': w.get('after_turn'), 'quote': ''}, dedupe=f"{call['id']}:booking:{seq}", commitment_id=cm)
        if fid:
            created.append(fid)
            db.update('commitments', {'id': cm}, finding_id=fid)
            if missing:
                cases.ensure_case(db, fid)
            else:
                schedule_reads(db, db.one('SELECT * FROM findings WHERE id=?', fid), parse_iso(call['ended_at']) or now(),
                               parse_iso(start_at) if start_at else None, body.get('check_timing', {}).get('reads_min', [2, 15, 60]))
    return n, created


def _retire_assessment(db, call_id, st):
    """Keep the old reads and decisions while their call-specific keys are reassessed."""
    rows = db.all("""SELECT * FROM findings WHERE call_id=? AND state<>'superseded'
                     AND (dedupe_key LIKE ? OR type IN ('duplicate_effect','retry_risk'))""",
                  call_id, f'{call_id}:%')
    t = iso(now())
    for f in rows:
        db.update('findings', {'id': f['id']}, state='superseded', prior_state=f['state'],
                  dedupe_key=None, updated_at=t)
    for cm in db.all("SELECT * FROM commitments WHERE call_id=? AND status<>'superseded'", call_id):
        db.insert('commitment_revisions', commitment_id=cm['id'], call_id=call_id,
                  analysis_run_id=st['analysis_run_id'], evidence=dumps(dict(cm)), superseded_at=t)
        db.update('commitments', {'id': cm['id']}, status='superseded')
    return rows


def _link_reassessment(db, previous):
    from . import cases
    t = iso(now())
    for f in previous:
        fresh = db.one('SELECT * FROM findings WHERE dedupe_key=?', f['dedupe_key']) if f['dedupe_key'] else None
        if fresh:
            db.update('findings', {'id': f['id']}, superseded_by=fresh['id'])
        c = db.one('SELECT * FROM cases WHERE finding_id=?', f['id'])
        if not c:
            continue
        # Preserve the case and follow-up when the revised finding is about the same customer action.
        old, new = f.j('promised', {}), fresh.j('promised', {}) if fresh else {}
        same = fresh and all(not old.get(k) or not new.get(k) or old[k] == new[k]
                             for k in ('action', 'contact_id', 'appointment_id', 'start_at'))
        if same and not db.one('SELECT id FROM cases WHERE finding_id=?', fresh['id']):
            cases.ensure_incident(db, fresh)
            status = 'open' if fresh['state'] in ('pending', 'unknown', 'contradicted', 'needs_review', 'open') else c['status']
            db.update('cases', {'id': c['id']}, finding_id=fresh['id'], status=status,
                      closed_at=None if status == 'open' else c['closed_at'],
                      fixed_at=None if status == 'open' else c['fixed_at'], updated_at=t)
        elif not fresh or not same:
            db.update('cases', {'id': c['id']}, status='superseded', closed_at=t, updated_at=t)
        cases.event(db, c['id'], 'lignd', 'call_reassessed', previous_finding=f['id'],
                    current_finding=fresh['id'] if fresh else None, previous_state=f['state'])
        cases.sync_incident(db, c['id'])


def _record_analysis_run(db, call, client, mv, prepared, created) -> int:
    from . import extract as extract_mod
    labeler_model = None
    if prepared.get('backend') in config.MODEL_PROVIDERS:
        api = config.chat_api(config.LABELER)
        labeler_model = api[2] if api else getattr(config, 'ANTHROPIC_MODEL', None)
    from .labeler import _LLM_SYSTEM
    rid = db.insert('analysis_runs', agency_id=client['agency_id'], client_id=client['id'], call_id=call['id'],
                    call_snapshot_id=prepared.get('snapshot_id'), snapshot_revision=prepared.get('snapshot_revision'),
                    manifest_version_id=mv['id'] if mv else None, manifest_sha256=mv['sha256'] if mv else None,
                    policy_core_version=POLICY_CORE_VERSION, monitor_evaluator_version=MONITOR_EVALUATOR_VERSION,
                    labeler_provider=prepared.get('backend'), labeler_model=labeler_model,
                    labeler_prompt_hash=crypto.sha256_hex(_LLM_SYSTEM)[:16],
                    extractor_version=(prepared.get('commitment').backend if prepared.get('commitment') else None) or getattr(extract_mod, 'VERSION', 'rules'),
                    external_model_used=1 if (prepared.get('backend') in config.MODEL_PROVIDERS or
                                              (prepared.get('commitment') and prepared['commitment'].backend in config.MODEL_PROVIDERS)) else 0,
                    commitments=db.val("SELECT COUNT(*) FROM commitments WHERE call_id=? AND status<>'superseded'", call['id']) or 0,
                    findings_created=len(created), started_at=prepared.get('started_at') or iso(now()), completed_at=iso(now()))
    for fid in created:
        db.update('findings', {'id': fid}, analysis_run_id=rid)
    return rid


def _supersede(db: Database, client, new_id: int, promised: dict):
    """A later call that replaced the request closes the older open booking finding, linked to the new one."""
    if not promised.get('contact_id') or not promised.get('appointment_id'):
        return
    from . import cases
    current = db.one('SELECT c.id, c.started_at FROM calls c JOIN findings f ON f.call_id=c.id WHERE f.id=?', new_id)
    if not current['started_at']:
        return
    rows = db.all("""SELECT f.* FROM findings f JOIN calls c ON c.id=f.call_id
                     WHERE f.client_id=? AND f.type='booking' AND c.id<>? AND c.started_at<?
                       AND f.state IN ('pending','contradicted','unknown')""",
                  client['id'], current['id'], current['started_at'])
    for r in rows:
        p = r.j('promised', {})
        same = p.get('contact_id') == promised['contact_id'] and p.get('appointment_id') == promised['appointment_id']
        if same:
            # Do not compete with a worker already reading another call.
            if db.kind == 'postgres' and not db.one('SELECT 1 FROM call_state WHERE call_id=? FOR UPDATE SKIP LOCKED', r['call_id']):
                continue
            current_state = db.val('SELECT state FROM findings WHERE id=?', r['id'])
            if current_state not in ('pending', 'contradicted', 'unknown'):
                continue
            db.update('findings', {'id': r['id']}, state='superseded', superseded_by=new_id,
                      prior_state=current_state, updated_at=iso(now()))
            c = cases.case_for_finding(db, r['id'])
            if c:
                db.update('cases', {'id': c['id']}, status='superseded', closed_at=iso(now()), updated_at=iso(now()))
                cases.event(db, c['id'], 'lignd', 'superseded', by_finding=new_id)
                cases.sync_incident(db, c['id'])
