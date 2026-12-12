"""Self-serve setup: which platform, exact steps for it, first client, and 'first call received'.

An agency should be able to go from sign-up to a checked call without talking to anyone. This module holds:
  PLATFORMS          the choices on the first screen, each with numbered steps written for that platform
  connect(...)       creates the connection (generating the secret where Lignd may choose it)
  endpoint(...)      the URL (and secret) to paste into the platform
  steps(db, agency)  the setup checklist shown on the dashboard until everything is done
  delivery(db, ...)  what has arrived so far, in plain words, so a misconfigured webhook explains itself
"""
from __future__ import annotations

import secrets
from datetime import timedelta

from . import config, crypto, providers
from .db import Database, dumps, iso, now, parse_iso
from .providers import connections as pconn

# key: (label, who chooses the secret, one-line summary, steps). "{url}" and "{secret}" are filled in on the page.
PLATFORMS = {
    'retell': {
        'label': 'Retell', 'secret': 'platform', 'summary': 'Account webhook, signed with your Retell API key.',
        'steps': ['In Retell, open Settings → API Keys and copy your API key. Lignd uses it only to check that webhooks really '
                  'come from your account and to read agent versions; it never changes your agents.',
                  'Paste the key below and save.',
                  'In Retell, open Settings → Webhooks and set the account webhook URL to: {url}',
                  'Make a test call to any agent. It appears here within seconds.'],
        'alt': 'retell_url',
    },
    'retell_url': {
        'label': 'Retell, one agent, no API key', 'secret': 'lignd', 'summary': 'Try Lignd on one agent without sharing a key.',
        'steps': ['In Retell, open the agent you want to test and find its Webhook URL setting (agent level, not account).',
                  'Paste this URL exactly, including the part after ?s= : {url}',
                  'Save the agent and make a test call to it.',
                  'This trial link expires after {days} days. To keep checking calls, switch to the signed account webhook '
                  '(Retell, with your API key) from Settings.'],
    },
    'vapi': {
        'label': 'Vapi', 'secret': 'lignd', 'summary': 'Server URL on your assistant, with a secret header.',
        'steps': ['In Vapi, open the assistant → Advanced → Server URL and set it to: {url}',
                  'Under Server URL secret (or a custom header X-Vapi-Secret), paste: {secret}',
                  'Make sure "end-of-call-report" is among the server messages sent.',
                  'Make a test call to the assistant.'],
    },
    'highlevel': {
        'label': 'HighLevel Voice AI', 'secret': 'lignd', 'summary': 'A workflow sends each finished Voice AI call to Lignd.',
        'steps': ['In HighLevel, open Automation → Workflows and create a workflow with the trigger "Transcript Generated" '
                  '(Voice AI).',
                  'Add the action "Custom Webhook": method POST, URL: {url}',
                  'Add a header named X-Lignd-Secret with the value: {secret}',
                  'Publish the workflow and make a test call to the Voice AI agent.'],
    },
    'elevenlabs': {
        'label': 'ElevenLabs', 'secret': 'platform', 'summary': 'Post-call webhook, signed by ElevenLabs.',
        'steps': ['In ElevenLabs, open Agents → Settings → Post-call webhook and create a webhook with the URL: {url}',
                  'Turn on transcript events.',
                  'ElevenLabs shows a signing secret: paste it below and save.',
                  'Make a test call to the agent.'],
    },
    'synthflow': {
        'label': 'Synthflow', 'secret': 'platform', 'summary': 'Post-call webhook, signed with your workspace secret.',
        'steps': ['In Synthflow, open the agent and set its post-call webhook (external webhook URL) to: {url}',
                  'Open Workspace Settings → Security → Webhooks, copy the webhook secret, paste it below and save.',
                  'Make a test call to the agent.'],
    },
    'bland': {
        'label': 'Bland', 'secret': 'platform', 'summary': 'Webhook on each number and call, signed by Bland.',
        'steps': ['In Bland, open each inbound number → Advanced and set the webhook to: {url} . Also add it as "webhook" in '
                  'any code that sends calls.',
                  'Open Account Settings → Keys, copy the webhook signing secret, paste it below and save.',
                  'Make a test call. Bland does not report tool calls, so Lignd checks what was said and what landed in the calendar.'],
    },
    'generic': {
        'label': 'Custom build (Pipecat, LiveKit, n8n, Zapier, Make)', 'secret': 'lignd', 'summary': 'Send each finished call in Lignd\'s format.',
        'steps': ['POST each finished call as JSON to: {url}',
                  'Authenticate with the header  Authorization: Bearer {secret}',
                  'Body: {{"event": "call_ended", "call": {{"id", "agent_id", "started_at", "ended_at", "turns": [{{"role", "text"}}], '
                  '"tool_calls": [...]}}}}. The full format is in the handover guide.',
                  'Send one call and watch it arrive below.'],
    },
    'mapping': {
        'label': 'Any other platform (field map, no code)', 'secret': 'lignd', 'summary': 'Describe where the platform puts each field.',
        'steps': ['Point the platform\'s end-of-call webhook at: {url}',
                  'If it can send a header, send  Authorization: Bearer {secret}',
                  'In Settings → Voice platforms, edit this connection\'s field map so Lignd knows where the call id, agent id and '
                  'transcript are.',
                  'Make a test call.'],
    },
}
ORDER = ['retell', 'vapi', 'highlevel', 'elevenlabs', 'synthflow', 'bland', 'generic', 'mapping']


def trial_link_days() -> int:
    try:
        return max(1, int(config.env('LIGND_URL_TRIAL_DAYS', '14')))
    except ValueError:
        return 14


def endpoint(agency: dict, platform: str, secret: str | None = None) -> str:
    base = config.PUBLIC_URL
    if platform == 'retell':
        return f"{base}/webhooks/retell/{agency['webhook_key']}"
    if platform == 'vapi':
        return f"{base}/webhooks/vapi/{agency['webhook_key']}"
    url = f"{base}/ingest/{platform}/{agency['webhook_key']}"
    if platform == 'retell_url' and secret:
        url += f'?s={secret}'
    return url


def current(db: Database, agency: dict, platform: str) -> dict | None:
    """The agency's existing setup for this platform: {'secret': ..., 'conn_id': ...} or None."""
    if platform == 'retell':
        return {'secret': None} if agency.get('retell_api_key_enc') else None
    if platform == 'vapi':
        s = crypto.decrypt(agency['vapi_secret_enc']) if agency.get('vapi_secret_enc') else None
        return {'secret': s} if s else None
    c = db.one('SELECT * FROM provider_connections WHERE agency_id=? AND provider=? AND enabled=1 ORDER BY id DESC LIMIT 1',
               agency['id'], platform)
    if not c:
        return None
    return {'secret': crypto.decrypt(c['secret_enc']) if c['secret_enc'] else None, 'conn_id': c['id'],
            'expires_at': c.get('expires_at')}


def connect(db: Database, agency: dict, platform: str, secret: str = '', actor: str = '') -> str | None:
    """Create (or replace) the connection. Returns the secret to show, when Lignd chose it."""
    if platform not in PLATFORMS:
        raise pconn.ConnectionError_('Unknown platform')
    p = PLATFORMS[platform]
    chosen = secret.strip()
    if p['secret'] == 'lignd':
        chosen = chosen or secrets.token_urlsafe(24)
    elif not chosen:
        raise pconn.ConnectionError_(f"Paste the secret from {p['label']} first.")
    if platform == 'retell':
        db.update('agencies', {'id': agency['id']}, retell_api_key_enc=crypto.encrypt(chosen))
    elif platform == 'vapi':
        db.update('agencies', {'id': agency['id']}, vapi_secret_enc=crypto.encrypt(chosen))
    else:
        for old in db.all('SELECT id FROM provider_connections WHERE agency_id=? AND provider=? AND enabled=1', agency['id'], platform):
            pconn.remove(db, agency['id'], old['id'], actor=actor)
        cfg = {}
        if platform == 'mapping':
            cfg = {'auth': {'type': 'bearer'}, 'fields': {'call_id': 'call_id', 'agent_id': 'agent_id', 'transcript': 'transcript'}}
        name = f"{providers.LABELS.get(platform, platform)} ({iso(now())[:19].replace('T', ' ')} {secrets.token_hex(2)})"
        exp = iso(now() + timedelta(days=trial_link_days())) if platform == 'retell_url' else None
        pconn.create(db, agency['id'], platform, name=name, secret=chosen, config=cfg, actor=actor, expires_at=exp)
    db.update('agencies', {'id': agency['id']}, platform=platform)
    return chosen if p['secret'] == 'lignd' else None


# --------------------------------------------------------------- checklist
def setup_clients(db: Database, agency_id: int) -> list[dict]:
    return db.all("SELECT * FROM clients WHERE agency_id=? AND COALESCE(provider,'')<>'phone_test' ORDER BY COALESCE(is_sandbox,0), id",
                  agency_id)


def calendar_ids(client) -> list[str]:
    return [str(c['id']) for c in client.j('calendars', []) if isinstance(c, dict) and c.get('id')]


def _scope(client):
    cfg = client.j('record_config', {}) or {}
    return dict(agent=client['retell_agent_id'], provider=client['provider'], location=client['hl_location_id'],
                calendars=sorted(calendar_ids(client)), timezone=client['timezone'],
                system=cfg.get('system') or 'highlevel', calendar_id=cfg.get('calendar_id'),
                started_at=client['setup_started_at'])


def _check(status, text):
    return {'status': status, 'detail': text}


def record_checks(db, client):
    """Read the selected calendar scope without looking up a voice agent or storing a setup probe."""
    from .integrations.highlevel import CRMError, crm_for

    scope = _scope(client)
    sandbox = bool(client['is_sandbox'])
    result = {}
    try:
        google = scope['system'] == 'google_calendar' and not sandbox
        if scope['system'] not in ('highlevel', 'google_calendar') and not sandbox:
            raise CRMError('This connection check supports HighLevel and Google Calendar.')
        if google and not scope['calendar_id']:
            raise CRMError('Enter the Google Calendar ID for this client.')
        if not (sandbox or google or scope['location']):
            raise CRMError('Enter this client’s HighLevel location ID.')
        info = crm_for(db, client).location_settings()
        available = [c for c in info['calendars'] if c.get('id')]
        result['available_calendars'] = available
        if google and (scope['calendar_id'] == 'primary' or any(
                c.get('provider_id', c['id']) != scope['calendar_id'] for c in available)):
            raise CRMError('Use the calendar’s permanent ID shown below so this client stays tied to the same calendar.')
        result['location'] = _check('ok', 'Read the selected Google Calendar.' if google else 'Read the selected location.')
        missing = sorted(set(scope['calendars']) - {str(c['id']) for c in available})
        result['calendars'] = (_check('error', 'Select at least one calendar for this client.') if not scope['calendars']
                               else _check('error', 'Selected calendar could not be read: ' + ', '.join(missing)) if missing
                               else _check('ok', 'Read every selected calendar.'))
        timezone = info.get('timezone')
        result['timezone'] = (_check('ok', 'Provider and client timezones match.') if timezone == scope['timezone']
                              else _check('error', 'The provider did not provide a timezone.') if not timezone
                              else _check('error', f"The provider uses {timezone}. This client uses {scope['timezone']}."))
    except CRMError as e:
        result['location'] = _check('error', str(e)[:200])
    except Exception:
        result['location'] = _check('error', 'The calendar connection did not return usable location data.')

    return result


def _probe(db, client, scope):
    from . import pipeline

    sandbox = bool(client['is_sandbox'])
    result = {'scope': scope}
    try:
        if sandbox:
            agent = client.j('agent_snapshot', {}) or {}
        else:
            api, _ = pipeline.agent_api(db, client)
            agent = api.agent_snapshot(scope['agent'])
        if not sandbox and (agent.get('agent_id') != scope['agent'] or not agent.get('version')):
            result['agent'] = _check('error', 'The voice platform did not confirm this agent.')
        else:
            result['agent'] = _check('ok', 'Read this agent from the sandbox.' if sandbox else 'Read this agent from the voice platform.')
            result['agent_version'] = agent.get('version')
    except LookupError:
        result['agent'] = _check('pending', 'This voice platform has no separate agent read API.')
    except Exception:
        result['agent'] = _check('error', 'Could not read this agent. Check the agent ID and voice platform credential.')

    result.update(record_checks(db, client))
    result['checked_at'] = iso(now())
    # Discard a probe if the selected configuration changed during external reads.
    with db.tx():
        fresh = db.one('SELECT * FROM clients WHERE id=?' + (' FOR UPDATE' if db.kind == 'postgres' else ''), client['id'])
        if _scope(fresh) == scope:
            db.update('clients', {'id': client['id']}, setup_probe=dumps(result))
            return result
    return {}


def _approved_rules(db, client, scope, probe):
    row = db.one("""SELECT v.*, e.signature, e.manifest_sha256 AS signed_hash, k.public_key, a.approved_sha256
                    FROM manifest_versions v LEFT JOIN approvals a ON a.manifest_version_id=v.id
                    LEFT JOIN signature_envelopes e ON e.manifest_version_id=v.id
                    LEFT JOIN signing_keys k ON k.key_id=e.key_id AND k.agency_id=v.agency_id
                    WHERE v.agency_id=? AND v.client_id=? AND v.effective_from<=?
                    ORDER BY v.version DESC LIMIT 1""", client['agency_id'], client['id'], iso(now()))
    if not row:
        return _check('pending', 'Get approval for this client’s rules.'), None
    b = row.j('body')
    if (not row['public_key'] or row['approved_sha256'] != row['sha256'] or row['signed_hash'] != row['sha256']
            or crypto.hash_policy(b) != row['sha256']
            or not row['signature'] or not crypto.verify_hash(row['public_key'], row['sha256'], row['signature'])):
        return _check('error', 'The applicable rule approval could not be validated.'), None
    record, agent = b.get('record', {}), b.get('agent', {})
    if (record.get('location_id') != scope['location'] or sorted(record.get('calendars', [])) != scope['calendars']
            or record.get('system') != scope['system'] or b.get('timezone') != scope['timezone']
            or agent.get('agent_id') != scope['agent']):
        return _check('error', 'Approve rules for the current agent, location, calendars and timezone.'), None
    if probe.get('agent_version') is not None and str(probe['agent_version']) != str(row['approved_agent_version']):
        return _check('error', 'The approved rules refer to a different agent version.'), None
    return dict(_check('ok', f"Rules v{row['version']} are signed and apply to this client."),
                version=row['version'], effective_from=row['effective_from']), row


def client_diagnostic(db: Database, client: dict, *, probe=False) -> dict:
    from .integrations.records import SYSTEMS

    scope = _scope(client)
    stored = _probe(db, client, scope) if probe else client.j('setup_probe', {}) or {}
    if stored.get('scope') != scope:
        stored = {}
    rules, mv = _approved_rules(db, client, scope, stored)
    since = client['setup_started_at'] or client['created_at']
    args = (client['agency_id'], client['id'], scope['agent'], since)
    filters = "c.agency_id=? AND c.client_id=? AND c.agent_id=? AND c.received_at>=? AND c.source<>'trial'"
    first = db.one(f"SELECT c.id, c.received_at FROM calls c WHERE {filters} ORDER BY c.id LIMIT 1", *args)
    verified = None
    if mv:
        rows = db.all(f"""SELECT f.id AS finding_id, c.id AS call_id, o.read_at, o.fields, o.source
                          FROM calls c JOIN call_state s ON s.call_id=c.id JOIN findings f ON f.call_id=c.id
                          JOIN observations o ON o.id=(SELECT MAX(ox.id) FROM observations ox WHERE ox.finding_id=f.id)
                          WHERE {filters} AND f.type='booking' AND f.state='verified' AND o.verdict='match'
                            AND s.processed_revision=s.latest_revision AND f.analysis_run_id=s.analysis_run_id
                            AND s.drift_class='none' AND f.manifest_sha256=? AND c.started_at>=?
                            AND o.read_at>=c.received_at ORDER BY o.read_at, f.id""",
                      *args, mv['sha256'], max(since, mv['effective_from']))
        for row in rows:
            record = row.j('fields', {}).get('selected_record') or {}
            if (record.get('calendar_id') in scope['calendars']
                    and row['source'] == ('sandbox' if client['is_sandbox'] else scope['system'])):
                verified = {k: row[k] for k in ('finding_id', 'call_id', 'read_at')}
                break
    checks = {key: stored.get(key) or _check('pending', 'Run the connection check.')
              for key in ('agent', 'location', 'calendars', 'timezone')}
    if scope['system'] == 'highlevel' and not scope['location'] and not client['is_sandbox']:
        checks['location'] = _check('error', 'Enter this client’s HighLevel location ID.')
    if not scope['calendars']:
        checks['calendars'] = _check('error', 'Select at least one calendar for this client.')
    checks['rules'] = rules
    return {'client_id': client['id'], 'name': client['name'], 'sandbox': bool(client['is_sandbox']),
            'scope': {k: scope[k] for k in ('agent', 'location', 'calendars', 'timezone', 'system', 'calendar_id')},
            'record_system_name': SYSTEMS.get(scope['system'], 'Record system'),
            'checked_at': stored.get('checked_at'), 'available_calendars': stored.get('available_calendars', []),
            'checks': checks, 'first_received_call': dict(first) if first else None, 'first_verified_outcome': verified,
            'complete': bool(first and verified and all(c['status'] == 'ok' for c in checks.values()))}


def steps(db: Database, agency: dict, client=None) -> list[dict]:
    aid = agency['id']
    real = "COALESCE(is_sandbox,0)=0 AND COALESCE(provider,'')<>'phone_test'"
    platform = bool(agency.get('retell_api_key_enc') or agency.get('vapi_secret_enc') or
                    db.one('SELECT 1 FROM provider_connections WHERE agency_id=? AND enabled=1', aid))
    client = client or db.one(f'SELECT * FROM clients WHERE agency_id=? AND {real} ORDER BY id LIMIT 1', aid)
    d = client_diagnostic(db, client) if client else {}
    first_call = d.get('first_received_call')
    checks = d.get('checks', {})
    approved = checks.get('rules', {}).get('status') == 'ok'
    records = all(checks.get(k, {}).get('status') == 'ok' for k in ('agent', 'location', 'calendars', 'timezone'))
    cid = client['id'] if client else None
    return [
        {'key': 'platform', 'done': platform, 'title': 'Connect your voice platform', 'href': '/setup'},
        {'key': 'client', 'done': bool(client), 'title': 'Add your first client business', 'href': '/setup/client'},
        {'key': 'first_call', 'done': bool(first_call), 'title': 'Receive the first call', 'href': f'/setup/waiting?client_id={cid}' if cid else '/setup/client',
         'call_id': first_call['id'] if first_call else None},
        {'key': 'records', 'done': bool(records), 'title': 'Connect the client\'s calendar or CRM (read-only)',
         'href': f'/clients/{cid}#records' if cid else '/setup/client'},
        {'key': 'approved', 'done': bool(approved), 'title': 'Get the business owner to approve the rules',
         'href': f'/clients/{cid}#manifest' if cid else '/setup/client'},
        {'key': 'verified', 'done': bool(d.get('first_verified_outcome')), 'title': 'Verify the first outcome',
         'href': f'/setup/waiting?client_id={cid}' if cid else '/setup/client'},
    ]


def progress(db: Database, agency: dict, client=None) -> dict:
    s = steps(db, agency, client)
    done = sum(1 for x in s if x['done'])
    nxt = next((x for x in s if not x['done']), None)
    return {'steps': s, 'done': done, 'total': len(s), 'complete': done == len(s), 'next': nxt}


# --------------------------------------------------------------- deliveries
EXPLAIN = {
    'ingested': ('ok', 'Call received and queued for checking.'),
    'merged': ('ok', 'A later copy of a call was received and merged.'),
    'duplicate': ('ok', 'A repeat delivery of a call already received (normal; platforms retry).'),
    'paused_billing': ('warn', 'Call received but not stored or checked: the trial has ended. Subscribe in Billing.'),
    'unknown_agent': ('warn', 'A call arrived for agent "{detail}", which is not added as a client yet.'),
    'ignored_event': ('info', 'An event Lignd does not need (for example "call started") was ignored.'),
    'missing_ids': ('err', 'A delivery had no call id or agent id. Check the platform sends end-of-call reports.'),
    'bad_signature': ('err', 'A delivery was rejected: the secret does not match. Re-copy it from this page.'),
    'no_connection': ('err', 'A delivery arrived for a platform that is not connected.'),
    'expired': ('err', 'A delivery arrived on an expired trial link. Reconnect to get a new one.'),
}


def explain(outcome: str, detail: str | None = None) -> tuple[str, str]:
    key = (outcome or '').split(':', 1)[0]
    kind, text = EXPLAIN.get(key, ('info', outcome or 'unknown'))
    return kind, text.replace('{detail}', detail or 'unknown')


def delivery(db: Database, agency_id: int, since: str | None = None, limit: int = 8) -> dict:
    since = since or iso(now() - timedelta(days=30))
    rows = db.all('SELECT * FROM webhook_events WHERE agency_id=? AND received_at>=? ORDER BY id DESC LIMIT ?', agency_id, since, limit)
    first = db.one("""SELECT c.id, c.started_at, k.name FROM calls c JOIN clients k ON k.id=c.client_id WHERE c.agency_id=?
                      AND c.source<>'trial' AND COALESCE(k.is_sandbox,0)=0 ORDER BY c.id DESC LIMIT 1""", agency_id)
    events = []
    for r in rows:
        kind, text = explain(r['outcome'], r.get('detail'))
        events.append({'at': r['received_at'], 'kind': kind, 'text': text, 'outcome': r['outcome'], 'detail': r.get('detail')})
    unknown = next((e['detail'] for e in events if e['outcome'] == 'unknown_agent' and e.get('detail')), None)
    return {'received': bool(first), 'call': dict(first) if first else None, 'events': events, 'unknown_agent': unknown}
