"""Who was told something that has since changed.

A manifest version is a record of what the business approved at a point in time, and Lignd judges every call
under the version in force when that call started. That rule is deliberate and is not relaxed here: an agent
that quoted $89 on Tuesday did nothing wrong, even if the price became $99 on Wednesday.

This asks a different question. Not "was the agent wrong" but "is what this caller was told still true". When a
business changes a price, a refund window or a cancellation rule, the callers who were quoted the old value are
still out there expecting it, and somebody has to decide whether to ring them back. The sweep finds them.

Nothing here edits an existing finding, a binding or a verdict. It only adds a finding of its own type to the
calls concerned, so the audit trail stays exactly as it was.
"""
from __future__ import annotations

from datetime import timedelta

from . import facts as facts_mod
from . import manifest as manifest_mod
from .db import Database, dumps, iso, loads, now, parse_iso

SCALARS = ('refund_window_days', 'cancellation_notice_hours', 'cancellation_fee', 'accepts_insurance')
LABELS = {'refund_window_days': 'refund window', 'cancellation_notice_hours': 'cancellation notice',
          'cancellation_fee': 'cancellation fee', 'accepts_insurance': 'insurance'}
DEFAULT_DAYS = 60


def fact_keys(body: dict) -> list[str]:
    prices = ((body or {}).get('facts') or {}).get('prices') or {}
    return [f'prices.{s}' for s in sorted(prices)] + list(SCALARS)


def changed_facts(old_body: dict, new_body: dict) -> list[dict]:
    """The approved facts whose value changed between two versions.

    A fact that was not set before, or is not set now, is not a change: Lignd had nothing to compare and the
    agent was never told a value to quote.
    """
    out = []
    for key in sorted(set(fact_keys(old_body)) | set(fact_keys(new_body))):
        old = facts_mod.fact_value(key, old_body)
        new = facts_mod.fact_value(key, new_body)
        if old is None or new is None or facts_mod.same(old, new):
            continue
        label = LABELS.get(key) or (key.split('.', 1)[1] + ' price' if key.startswith('prices.') else key)
        out.append({'key': key, 'label': label, 'old': old, 'new': new,
                    'old_text': facts_mod.fmt(key, old), 'new_text': facts_mod.fmt(key, new)})
    return out


def _said_old_value(turns: list[dict], old_body: dict, changes: list[dict]) -> list[dict]:
    """Agent sentences that stated one of the old values. Only the old value counts: a sentence that already
    said the new one, or said something else entirely, is not a caller who needs correcting."""
    by_key = {c['key']: c for c in changes}
    hits, seen = [], set()
    for t in turns or []:
        if t.get('role') != 'agent' or not t.get('text'):
            continue
        for claim in facts_mod.claims_in_text(t['text'], old_body.get('facts') or {}):
            ch = by_key.get(claim['key'])
            if not ch or claim['key'] in seen:
                continue
            if facts_mod.same(claim['said'], ch['old']) and not facts_mod.same(claim['said'], ch['new']):
                seen.add(claim['key'])
                hits.append({'change': ch, 'turn': t.get('i'), 'quote': claim['quote']})
    return hits


def sweep(db: Database, client_id: int, version: int | None = None, *, days: int = DEFAULT_DAYS,
          actor: str = 'lignd', dry_run: bool = False) -> dict:
    """Find callers told a fact that the named version changed. Idempotent: running it twice adds nothing."""
    versions = manifest_mod.versions(db, client_id)
    if len(versions) < 2:
        return {'changes': [], 'calls_read': 0, 'findings': [], 'note': 'needs two approved versions to compare'}
    new = next((v for v in versions if v['version'] == version), versions[-1])
    prev = [v for v in versions if v['version'] < new['version']]
    if not prev:
        return {'changes': [], 'calls_read': 0, 'findings': [], 'note': f"v{new['version']} is the first version"}
    changes = changed_facts(prev[-1].j('body'), new.j('body'))
    if not changes:
        return {'changes': [], 'calls_read': 0, 'findings': [],
                'note': f"v{new['version']} changed no business facts, so no caller was told anything different"}
    client = db.one('SELECT * FROM clients WHERE id=?', client_id)
    since = iso(parse_iso(new['effective_from']) - timedelta(days=days))
    calls = db.all("""SELECT c.*, s.manifest_sha256 AS bound_sha, s.manifest_version_id
                      FROM calls c JOIN call_state s ON s.call_id=c.id
                      WHERE c.client_id=? AND c.source<>'trial' AND c.ended_at < ? AND c.ended_at >= ?
                        AND s.manifest_sha256 IS NOT NULL AND s.manifest_sha256 <> ?
                      ORDER BY c.id""", client_id, new['effective_from'], since, new['sha256'])
    old_bodies = {v['sha256']: v.j('body') for v in prev}
    made = []
    from .pipeline import _add_finding
    for call in calls:
        body = old_bodies.get(call['bound_sha'])
        if not body:
            continue
        for hit in _said_old_value(loads(call['turns'], []), body, changes):
            ch = hit['change']
            if dry_run:
                made.append({'call_id': call['id'], 'key': ch['key'], 'quote': hit['quote']})
                continue
            meta = loads(call['meta'], {}) or {}
            fid = _add_finding(
                db, call, client, 'fact_superseded', 'open',
                f"This caller was told the {ch['label']} is {ch['old_text']}. It changed to {ch['new_text']} "
                f"in manifest v{new['version']}. The agent was right at the time; the caller may need telling.",
                severity='medium',
                rule={'field': f"facts.{ch['key']}", 'value': ch['key'], 'changed_in_version': new['version'],
                      'text': 'A caller was told a fact that has since changed'},
                span={'turn': hit['turn'], 'quote': hit['quote']},
                promised={'fact': ch['key'], 'label': ch['label'], 'old': ch['old'], 'new': ch['new'],
                          'caller_phone': meta.get('from_number'), 'changed_in_version': new['version']},
                # the call keeps the version that judged it: this finding is additional, never a re-judgement
                stamp={'manifest_version': next((v['version'] for v in prev if v['sha256'] == call['bound_sha']), None),
                       'manifest_sha256': call['bound_sha'], 'agent_version': call['agent_version']},
                dedupe=f"sweep:{call['id']}:{ch['key']}:{new['version']}")
            if fid:
                made.append({'finding_id': fid, 'call_id': call['id'], 'key': ch['key'], 'quote': hit['quote']})
    if made and not dry_run:
        db.insert('audit_log', agency_id=client['agency_id'], actor=actor, action='manifest.sweep', entity='client',
                  entity_id=str(client_id), detail=dumps({'version': new['version'],
                                  'changes': [c['key'] for c in changes], 'found': len(made)}), at=iso(now()))
    return {'changes': changes, 'calls_read': len(calls), 'findings': made, 'version': new['version'],
            'note': None if made else 'no earlier caller was told one of the old values'}
