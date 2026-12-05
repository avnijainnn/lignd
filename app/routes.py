"""Execution Route Registry (Architecture v2, control plane).

The gate only protects the tool calls that are routed through it. A Vapi agent can also act through an API Request
tool that calls HighLevel directly, an MCP server, or Vapi's own transfer/SMS built-ins; a Retell agent through its
calendar integrations and MCP servers. None of those pass through Lignd. So before Lignd claims to *enforce* a
client's policy, every action the live agent can take is listed here with where it executes and whether Lignd sits
in front of it.

    coverage = protected mutating routes / all discovered mutating routes

Full enforcement can only be switched on when no unapproved mutating route is left unprotected. A route the
agency consciously leaves outside Lignd needs a recorded exception (who, when, why), and it stays visible.
"""
from __future__ import annotations

from .db import Database, iso, loads, now
from .manifest import normalize_destination, tool_capability

WRITE_CAPS = ('book', 'reschedule', 'cancel')
SIDE_EFFECT_CAPS = ('sms_confirmation', 'email_confirmation', 'handoff')
INTERCEPTION = ('gate', 'plugin', 'unprotected', 'not_needed')
COVERAGE_STATES = ('fully_protected', 'partially_protected', 'monitoring_only', 'unverified')


class CoverageError(ValueError):
    pass


def effect_type(cap: str) -> str:
    if cap == 'read':
        return 'read'
    if cap == 'end_call':
        return 'none'
    if cap in WRITE_CAPS:
        return 'write'
    if cap in SIDE_EFFECT_CAPS:
        return 'external_side_effect'
    return 'unknown'           # a custom tool: treated as mutating until someone says otherwise


def is_mutating(effect: str) -> bool:
    return effect in ('write', 'external_side_effect', 'unknown')


def tool_key(t: dict) -> str:
    return f"{t.get('execution_type') or 'unknown'}|{t.get('name') or t.get('type')}|{normalize_destination(t.get('destination')) or '-'}"


def gate_paths(agency: dict) -> tuple[str, ...]:
    k = agency.get('webhook_key') or ''
    return tuple(f'/gate/{p}/{k}' for p in ('retell', 'vapi', 'generic', 'vocode')) if k else ()


def interception_for(t: dict, agency: dict, source: str | None) -> str:
    eff = effect_type(tool_capability(t))
    if not is_mutating(eff):
        return 'not_needed'
    if source == 'plugin':
        return 'plugin'        # declared by the plugin bundle; the plugin wraps the handler in-process
    dest = str(t.get('destination') or '')
    if any(p in dest for p in gate_paths(agency)):
        return 'gate'
    return 'unprotected'


def discover(db: Database, client: dict, snapshot: dict | None) -> list[dict]:
    """Upsert one tool_routes row per action the agent's snapshot exposes. Returns the current routes."""
    agency = db.one('SELECT * FROM agencies WHERE id=?', client['agency_id']) or {}
    source = (snapshot or {}).get('source') or client.get('provider')
    t = iso(now())
    for tool in (snapshot or {}).get('tools') or []:
        cap = tool_capability(tool)
        key = tool_key(tool)[:400]
        row = dict(tool_name=str(tool.get('name') or '')[:120], capability=cap, effect_type=effect_type(cap),
                   execution_type=tool.get('execution_type') or ('plugin' if source == 'plugin' else 'unknown'),
                   destination=normalize_destination(tool.get('destination')),
                   interception_status=interception_for(tool, agency, source), last_seen_at=t)
        ex = db.one('SELECT id FROM tool_routes WHERE client_id=? AND tool_key=?', client['id'], key)
        if ex:
            db.update('tool_routes', {'id': ex['id']}, **row)
        else:
            db.insert('tool_routes', agency_id=client['agency_id'], client_id=client['id'], tool_key=key, discovered_at=t, **row)
    return db.all('SELECT * FROM tool_routes WHERE client_id=? ORDER BY capability, tool_name', client['id'])


def coverage(db: Database, client: dict, *, snapshot: dict | None = None) -> dict:
    """Enforcement coverage for one client, from the most recent route discovery."""
    if snapshot is not None:
        discover(db, client, snapshot)
    routes = db.all('SELECT * FROM tool_routes WHERE client_id=?', client['id'])
    if not routes and snapshot is None:
        stored = loads(client.get('agent_snapshot'), {}) or {}
        if stored.get('tools'):        # a client from before v2: read the routes from the agent copy Lignd already has
            discover(db, client, stored)
            routes = db.all('SELECT * FROM tool_routes WHERE client_id=?', client['id'])
    seen = {}
    snap = snapshot if snapshot is not None else loads(client.get('agent_snapshot'), {}) or {}
    live = {tool_key(t)[:400] for t in snap.get('tools') or []}
    if live:                                     # only the tools the agent has now
        routes = [r for r in routes if r['tool_key'] in live]
    mutating = [r for r in routes if is_mutating(r['effect_type'])]
    protected = [r for r in mutating if r['interception_status'] in ('gate', 'plugin')]
    excepted = [r for r in mutating if r['interception_status'] == 'unprotected' and r['exception_reason']]
    exposed = [r for r in mutating if r['interception_status'] == 'unprotected' and not r['exception_reason']]
    if not routes:
        state = 'unverified'
    elif not mutating or len(protected) == len(mutating):
        state = 'fully_protected'
    elif protected:
        state = 'partially_protected'
    else:
        state = 'monitoring_only'
    for r in exposed:
        seen[r['tool_key']] = {'tool': r['tool_name'], 'capability': r['capability'], 'execution_type': r['execution_type'],
                               'destination': r['destination']}
    return {'state': state, 'routes': len(routes), 'mutating': len(mutating), 'protected': len(protected),
            'excepted': len(excepted), 'ratio': (len(protected) / len(mutating)) if mutating else None,
            'unprotected': list(seen.values()), 'can_enforce': bool(routes) and not exposed}


def record_exception(db: Database, client: dict, key: str, reason: str, actor: str):
    if not (reason or '').strip():
        raise CoverageError('Say why this route is left outside Lignd; the reason is shown wherever coverage is reported')
    r = db.one('SELECT * FROM tool_routes WHERE client_id=? AND tool_key=?', client['id'], key)
    if not r:
        raise CoverageError('Unknown route')
    db.update('tool_routes', {'id': r['id']}, exception_reason=reason.strip()[:300], exception_by=actor, exception_at=iso(now()))
    db.insert('audit_log', agency_id=client['agency_id'], actor=actor, action='route.exception', entity='tool_route',
              entity_id=str(r['id']), detail=f'{{"tool_key": "{key[:200]}"}}', at=iso(now()))


def check_enforce(db: Database, client: dict) -> dict:
    """Raise CoverageError if switching this client to enforce would claim protection Lignd does not have."""
    cov = coverage(db, client)
    if cov['state'] == 'unverified':
        raise CoverageError("Lignd has not read this agent's tools yet, so it cannot tell which actions bypass the gate. "
                            'Sync the agent first.')
    if not cov['can_enforce']:
        names = ', '.join(f"{u['tool']} ({u['execution_type']} -> {u['destination'] or 'unknown'})" for u in cov['unprotected'][:5])
        raise CoverageError(f"{len(cov['unprotected'])} action(s) can change records without passing through Lignd: {names}. "
                            'Route them through the gate, or record an exception for each, before enforcing.')
    return cov
