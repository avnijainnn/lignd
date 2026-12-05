"""Agency connections to voice platforms, and the single receive path for every adapter.

    receive(db, agency, provider, raw, headers) -> (http_code, result)

1. find the agency's enabled connections for that platform (an agency may have several accounts on one platform)
2. the first connection whose secret verifies the delivery wins; nothing verifies -> 401, logged
3. the adapter turns the payload into canonical calls -> pipeline.ingest, exactly like Retell and Vapi
"""
from __future__ import annotations

import json

from .. import crypto
from ..db import Database, dumps, iso, loads, now
from . import REGISTRY, IngestError, get
from .mapping import validate_map

MAX_BODY = 5_000_000


class ConnectionError_(ValueError):
    pass


def create(db: Database, agency_id: int, provider: str, *, name: str = '', secret: str = '', config: dict | None = None,
           actor: str = '', expires_at: str | None = None) -> int:
    a = get(provider)
    name = (name or a.label).strip()[:80]
    cfg = config or {}
    if a.name == 'mapping':
        validate_map(cfg)
    if not secret.strip() and not (a.name == 'mapping' and (cfg.get('auth') or {}).get('type') == 'none') \
            and not (a.name == 'highlevel' and cfg.get('public_key')):
        raise ConnectionError_(f'{a.label} needs a secret so Lignd can tell its webhooks from anyone else\'s')
    if db.one('SELECT id FROM provider_connections WHERE agency_id=? AND provider=? AND name=?', agency_id, a.name, name):
        raise ConnectionError_(f'There is already a {a.label} connection called "{name}"')
    cid = db.insert('provider_connections', agency_id=agency_id, provider=a.name, name=name,
                    secret_enc=crypto.encrypt(secret.strip()) if secret.strip() else None, config=dumps(cfg),
                    enabled=1, created_at=iso(now()), expires_at=expires_at)
    db.insert('audit_log', agency_id=agency_id, actor=actor or 'lignd', action='connection.create', entity='provider_connection',
              entity_id=str(cid), detail=json.dumps({'provider': a.name, 'name': name}), at=iso(now()))
    return cid


def remove(db: Database, agency_id: int, conn_id: int, actor: str = ''):
    c = db.one('SELECT * FROM provider_connections WHERE id=? AND agency_id=?', conn_id, agency_id)
    if not c:
        raise ConnectionError_('Connection not found')
    db.update('provider_connections', {'id': conn_id}, enabled=0)
    db.insert('audit_log', agency_id=agency_id, actor=actor or 'lignd', action='connection.disable', entity='provider_connection',
              entity_id=str(conn_id), detail=json.dumps({'provider': c['provider']}), at=iso(now()))


def receive(db: Database, agency: dict, provider: str, raw: bytes, headers: dict) -> tuple[int, dict]:
    if len(raw) > MAX_BODY:
        return 413, {'status': 'rejected', 'reason': 'too large'}
    try:
        adapter = get(provider)
    except IngestError as e:
        return e.code, {'status': 'rejected', 'reason': str(e)}
    conns = db.all('SELECT * FROM provider_connections WHERE agency_id=? AND provider=? AND enabled=1 ORDER BY id',
                   agency['id'], adapter.name)
    if not conns:
        db.insert('webhook_events', agency_id=agency['id'], event=None, call_id=None, signature_ok=0,
                  outcome=f'no_connection:{adapter.name}', received_at=iso(now()))
        return 401, {'status': 'rejected', 'reason': f'{adapter.label} is not connected for this agency (Settings → Voice platforms)'}
    live = [c for c in conns if not c.get('expires_at') or c['expires_at'] > iso(now())]
    if not live:
        db.insert('webhook_events', agency_id=agency['id'], event=None, call_id=None, signature_ok=0,
                  outcome=f'expired:{adapter.name}', received_at=iso(now()))
        return 401, {'status': 'rejected', 'reason': f'This {adapter.label} trial connection has expired. Reconnect in Lignd Settings.'}
    conns = live
    conn = None
    for c in conns:
        secret = crypto.decrypt(c['secret_enc']) if c['secret_enc'] else ''
        try:
            if adapter.verify(raw, headers, secret, loads(c['config'], {}) or {}):
                conn = c
                break
        except Exception:
            continue
    if conn is None:
        db.insert('webhook_events', agency_id=agency['id'], event=None, call_id=None, signature_ok=0,
                  outcome=f'bad_signature:{adapter.name}', received_at=iso(now()))
        return 401, {'status': 'rejected', 'reason': 'invalid signature'}
    try:
        payload = json.loads(raw)
        calls = adapter.parse(payload, loads(conn['config'], {}) or {})
    except ValueError as e:
        _mark(db, conn, 'bad_payload')
        return 400, {'status': 'rejected', 'reason': str(e) or 'invalid json'}
    if not calls:
        _mark(db, conn, 'ignored')
        return 200, {'status': 'ignored'}
    from .. import pipeline
    out = []
    for ev, call in calls:
        out.append(pipeline.ingest(db, agency['id'], {'event': ev, 'call': call}, source=adapter.name))
    _mark(db, conn, out[-1].get('status', 'ok'))
    res = out[0] if len(out) == 1 else {'status': 'ok', 'results': out}
    return (200 if res.get('status') != 'rejected' else 400), res


def _mark(db: Database, conn: dict, outcome: str):
    db.run('UPDATE provider_connections SET last_event_at=?, last_outcome=?, events=events+1 WHERE id=?',
           iso(now()), outcome[:40], conn['id'])


def listing(db: Database, agency_id: int) -> list[dict]:
    rows = db.all('SELECT * FROM provider_connections WHERE agency_id=? AND enabled=1 ORDER BY provider, name', agency_id)
    return [dict(r, label=REGISTRY[r['provider']].label if r['provider'] in REGISTRY else r['provider']) for r in rows]
