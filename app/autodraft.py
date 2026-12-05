"""Draft a manifest from what the agency already has connected, with nothing to paste.

Onboarding used to ask the agency for the agent's tool definitions and system prompt. Agencies do not
have those to hand -- they have a Retell or Vapi account and a HighLevel sub-account. This reads both:
the agent's prompt and tools from the voice platform, and the opening hours and service names from the
business's own calendars, and leaves a draft the business can look over and approve.

Everything is still a suggestion: nothing takes effect until someone approves it.
"""
from __future__ import annotations

from . import manifest, pipeline
from .db import Database, dumps, iso, loads, now


class DraftError(Exception):
    pass


def pull(db: Database, client: dict) -> tuple[dict, list[str]]:
    """Read the agent and the calendars. Returns (snapshot, notes); a failure on one side is a note,
    not an error, so a half-connected client still gets a usable draft."""
    notes, snap = [], loads(client['agent_snapshot'], {}) or {}
    try:
        api, platform = pipeline.agent_api(db, client)
        fresh = api.agent_snapshot(client['retell_agent_id'])
        hist = snap.get('history') or {}
        hist[str(fresh['version'])] = fresh
        snap = {**fresh, 'history': hist, 'trial_line': snap.get('trial_line')}
        notes.append(f"Agent v{fresh['version']} read from {platform}: {len(fresh['tools'])} tool(s)"
                     + (f", prompt {len(fresh['prompt'])} characters" if fresh.get('prompt') else ', no prompt text'))
        if not fresh['tools']:
            notes.append('No tools came back from the platform, so the allowed actions are a guess. Check them.')
    except Exception as e:
        if not snap:
            raise DraftError(f'Could not read the agent, and nothing is stored for this client yet: {e}')
        notes.append(f'Could not read the agent just now ({e}); used the snapshot already stored.')
    try:
        from .integrations.highlevel import crm_for
        cals = [c.get('id') for c in (loads(client['calendars'], []) or []) if c.get('id')]
        rules = crm_for(db, client).calendar_rules(cals)
        snap['business_hours'] = rules.get('business_hours')
        snap['calendar_hours'] = rules.get('calendar_hours') or {}
        snap['services'] = rules.get('services')
        notes.append(f"Read {rules['calendars_read']} calendar(s)"
                     + (' with opening hours' if (rules.get('business_hours') or rules.get('calendar_hours')) else ', none with opening hours set')
                     + ('; their hours differ, so each is kept separately' if rules.get('calendars_differ') else ''))
    except Exception as e:
        notes.append(f'Could not read the calendars ({e}); hours will come from the prompt instead.')
    return snap, notes


def draft_from_connections(db: Database, client: dict, *, by: str) -> dict:
    """Pull, draft, store. Returns {'draft_id', 'policy', 'notes'}."""
    snap, notes = pull(db, client)
    db.update('clients', {'id': client['id']}, agent_snapshot=dumps(snap))
    client = db.one('SELECT * FROM clients WHERE id=?', client['id'])
    from . import routes
    cov = routes.coverage(db, client, snapshot=snap)       # v2: list every action and whether Lignd is in front of it
    if cov['unprotected']:
        notes.append(f"{len(cov['unprotected'])} action(s) can change records without passing through Lignd "
                     f"(coverage {cov['protected']}/{cov['mutating']}). Monitor still checks their outcome; enforcement needs them routed or excepted.")
    policy, dnotes = manifest.auto_draft(manifest.client_ctx(db, client['id']), snap)
    with db.tx():
        did = manifest.create_draft(db, client['id'], policy, by=by, source='auto-draft from connected accounts')
        db.insert('audit_log', agency_id=client['agency_id'], actor=by, action='manifest.autodraft', entity='client',
                  entity_id=str(client['id']), detail=dumps({'draft_id': did, 'notes': notes}), at=iso(now()))
    return {'draft_id': did, 'policy': policy, 'notes': notes + dnotes}
