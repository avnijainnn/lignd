"""The server side of the Lignd plugin (plugin/lignd): onboarding a company from its tool list and prompt,
exporting the signed manifest as one file, and receiving the decisions the plugin made inside the company's app.

The flow a company goes through:

  1. it sends its agent's tool definitions and system prompt;
  2. Lignd drafts the manifest from them (`onboard`), an operator finishes it and the company approves it through
     the usual approval link, which signs it;
  3. the company gets one file (`bundle`) or a URL that serves it, and adds the plugin to its voice agent.

Command line, for the operator:

    python -m app.plugin onboard --agency <slug> --name "Acme Dental" --agent-id acme-frontdesk \\
        --timezone America/Chicago --tools tools.json --prompt prompt.txt
    python -m app.plugin export --agency <slug> --agent-id acme-frontdesk --out acme.lignd.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import accounts, config, crypto, gate, manifest
from .db import Database, dumps, iso, loads, now, parse_iso

BUNDLE_VERSION = 1
MAX_REPORT = 200


class PluginError(Exception):
    pass


# ----------------------------------------------------------------- reading what the company sends
def read_tools(raw) -> list[dict]:
    """Tool definitions in any of the usual shapes → [{name, type, description, parameters}].

    Accepts OpenAI chat tools ({"type": "function", "function": {...}}), OpenAI Realtime / Gemini / Pipecat function
    schemas ({"name", "description", "parameters"}), Gemini's {"function_declarations": [...]} wrapper,
    Anthropic tools ({"name", "input_schema"}) and a bare list of names."""
    if isinstance(raw, str):
        raw = json.loads(raw)
    if isinstance(raw, dict):
        raw = raw.get('tools') or raw.get('functions') or raw.get('function_declarations') or raw.get('standard_tools') or [raw]
    out, seen = [], set()
    for t in raw or []:
        if isinstance(t, str):
            t = {'name': t}
        if not isinstance(t, dict):
            continue
        if isinstance(t.get('function_declarations'), list):      # Gemini: [{"function_declarations": [...]}]
            out += [x for x in read_tools(t['function_declarations']) if x['name'] not in seen]
            seen.update(x['name'] for x in out)
            continue
        fn = t.get('function') if isinstance(t.get('function'), dict) else t
        name = str(fn.get('name') or '').strip()
        if not name or name in seen:
            continue
        seen.add(name)
        params = fn.get('parameters') or fn.get('input_schema') or {}
        if not params and isinstance(fn.get('properties'), dict):   # Pipecat FunctionSchema: properties + required at the top
            params = {'type': 'object', 'properties': fn['properties'], 'required': fn.get('required') or []}
        out.append({'name': name, 'type': 'custom', 'description': str(fn.get('description') or '')[:2000],
                    'parameters': params if isinstance(params, dict) else {}})
    if not out:
        raise PluginError('No tools found. Send the list of functions the agent can call (name, description, parameters).')
    return out


def onboard(db: Database, agency_id: int, *, name: str, agent_id: str, timezone: str, tools, prompt: str,
            by: str = 'plugin onboarding') -> dict:
    """Register a company's agent from its tools and prompt and draft its manifest. Nothing is approved or signed here."""
    tl = read_tools(tools)
    snap = {'version': '1', 'prompt': prompt or '', 'tools': tl, 'source': 'plugin'}
    snap['history'] = {'1': {'version': '1', 'prompt': snap['prompt'], 'tools': tl}}
    with db.tx():
        try:
            cid = accounts.create_client(db, agency_id, name=name, retell_agent_id=agent_id, timezone=timezone, snapshot=snap,
                                             provider='plugin')
        except accounts.AccountError as e:
            raise PluginError(str(e).replace('Retell agent', 'agent'))
        policy, notes = manifest.auto_draft(manifest.client_ctx(db, cid), snap)
        did = manifest.create_draft(db, cid, policy, by=by, source='auto')
    unknown = sorted(t['name'] for t in tl if manifest.tool_capability(t).startswith('custom:'))
    if unknown:
        notes.append('Tools Lignd has no rule for yet (allowed or blocked as a group by the "unknown tools" setting): ' + ', '.join(unknown))
    return {'client_id': cid, 'draft_id': did, 'policy': policy, 'notes': notes, 'tools': [t['name'] for t in tl]}


# ----------------------------------------------------------------- the signed manifest file
def bundle(db: Database, client: dict, at=None) -> dict:
    """The manifest in force for this client, with its signature and the public key, as one self-contained file."""
    mv = db.one('SELECT * FROM manifest_versions WHERE client_id=? AND effective_from<=? ORDER BY version DESC LIMIT 1',
                client['id'], iso(at or now()))
    if not mv:
        raise PluginError('This client has no approved manifest yet. Approve the draft first.')
    env = db.one('SELECT * FROM signature_envelopes WHERE manifest_version_id=?', mv['id'])
    key = db.one('SELECT key_id, public_key FROM signing_keys WHERE key_id=?', env['key_id'])
    ap = db.one('SELECT approver_name, role, approved_at FROM approvals WHERE manifest_version_id=?', mv['id'])
    agency = db.one('SELECT webhook_key FROM agencies WHERE id=?', client['agency_id'])
    cfg = gate.config_for(client)
    return {
        'lignd_bundle': BUNDLE_VERSION,
        'issued_at': iso(now()),
        'client': {'name': client['name'], 'timezone': client['timezone']},
        'agent_id': client['retell_agent_id'],
        'manifest': {'version': mv['version'], 'sha256': mv['sha256'], 'effective_from': mv['effective_from'], 'body': loads(mv['body'])},
        'signature': {'alg': env['alg'], 'key_id': env['key_id'], 'public_key': key['public_key'], 'value': env['signature']},
        'approval': {'approver': ap['approver_name'], 'role': ap['role'], 'approved_at': ap['approved_at']} if ap else None,
        # operating settings are the company's own choice and are not part of the signed manifest
        'settings': {'mode': cfg['mode'] if cfg['mode'] in ('shadow', 'enforce') else 'shadow', 'fail': cfg['fail'],
                     'unknown_tools': cfg['unknown_tools'], 'mishearing': cfg['mishearing'],
                     'id_provenance': cfg['id_provenance'], 'verify_write': cfg['verify_write']},
        'server': {'manifest_url': f"{config.PUBLIC_URL}/plugin/manifest/{agency['webhook_key']}",
                   'report_url': f"{config.PUBLIC_URL}/plugin/report/{agency['webhook_key']}"},
    }


def client_for(db: Database, agency: dict, agent_id: str):
    return db.one('SELECT * FROM clients WHERE agency_id=? AND retell_agent_id=?', agency['id'], str(agent_id or ''))


# ----------------------------------------------------------------- decisions reported by the plugin
_DECISIONS = ('allow', 'block', 'already_done', 'flag')


def record(db: Database, agency: dict, payload: dict) -> dict:
    """Store decisions the plugin made locally. Idempotent on the plugin's own decision id, so a retried report
    never doubles a row. A decision is kept only if it names a manifest version this client really has."""
    client = client_for(db, agency, payload.get('agent_id'))
    if not client:
        raise PluginError('agent not registered to a client in Lignd')
    items = payload.get('decisions')
    if not isinstance(items, list) or len(items) > MAX_REPORT:
        raise PluginError(f'send "decisions" as a list of at most {MAX_REPORT}')
    from .pipeline import redact_obj
    shas = {r['sha256']: r['id'] for r in db.all('SELECT id, sha256 FROM manifest_versions WHERE client_id=?', client['id'])}
    stored = skipped = rejected = 0
    for it in items:
        if not isinstance(it, dict) or it.get('decision') not in _DECISIONS or not it.get('id'):
            rejected += 1
            continue
        did = str(it['id'])[:80]
        sha = it.get('manifest_sha256')
        if sha not in shas:
            rejected += 1
            continue
        if db.one("SELECT 1 FROM gate_decisions WHERE client_id=? AND platform='plugin' AND tool_call_id=?", client['id'], did):
            skipped += 1
            continue
        try:
            at = iso(parse_iso(str(it.get('at')))) if it.get('at') else iso(now())
        except ValueError:
            at = iso(now())
        detail = {k: it.get(k) for k in ('start_at', 'notes', 'say', 'decided_ms', 'heard', 'enforced', 'mode', 'ran', 'said') if it.get(k) is not None}
        if detail.get('said'):
            detail['said'] = redact_obj(str(detail['said'])[:500])
        detail.update(source='plugin', framework=str(it.get('framework') or '')[:40] or None, plugin_version=str(payload.get('plugin_version') or '')[:20] or None)
        args = it.get('args') if isinstance(it.get('args'), dict) else {}
        db.insert('gate_decisions', agency_id=agency['id'], client_id=client['id'], call_ref=f"plugin:{str(it.get('call_id') or 'nocall')[:120]}",
                  platform='plugin', tool_call_id=did, tool_name=str(it.get('tool') or '')[:120], capability=str(it.get('capability') or '')[:60],
                  args=dumps(redact_obj(args)), decision=it['decision'], kind=str(it.get('kind'))[:40] if it.get('kind') else None,
                  reasons=dumps([str(r)[:500] for r in (it.get('reasons') or [])][:10]), rule=dumps(it.get('rule') if isinstance(it.get('rule'), dict) else {}),
                  manifest_version_id=shas[sha], manifest_sha256=sha, detail=dumps(detail), at=at)
        stored += 1
    return {'stored': stored, 'duplicates': skipped, 'rejected': rejected}


# ----------------------------------------------------------------- command line
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='python -m app.plugin', description='Onboard a company for the Lignd plugin and export its signed manifest file.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    o = sub.add_parser('onboard', help='register an agent from its tools and prompt, and draft the manifest')
    o.add_argument('--agency', required=True, help='agency slug (the Lignd account that owns the client)')
    o.add_argument('--name', required=True)
    o.add_argument('--agent-id', required=True, help='any stable id for this agent; the plugin is configured with the same value')
    o.add_argument('--timezone', required=True, help='IANA timezone of the business, e.g. America/Chicago')
    o.add_argument('--tools', required=True, help='JSON file with the agent\'s tool/function definitions')
    o.add_argument('--prompt', help='text file with the agent\'s system prompt')
    e = sub.add_parser('export', help='write the signed manifest file for an approved client')
    e.add_argument('--agency', required=True)
    e.add_argument('--agent-id', required=True)
    e.add_argument('--out', required=True)
    a = ap.parse_args(argv)
    from .db import get_db
    db = get_db()
    agency = db.one('SELECT * FROM agencies WHERE slug=?', a.agency)
    if not agency:
        print(f'no agency with slug {a.agency!r}', file=sys.stderr)
        return 2
    try:
        if a.cmd == 'onboard':
            r = onboard(db, agency['id'], name=a.name, agent_id=a.agent_id, timezone=a.timezone,
                        tools=Path(a.tools).read_text(), prompt=Path(a.prompt).read_text() if a.prompt else '')
            print(f"Client {r['client_id']} created with a draft manifest (draft {r['draft_id']}).")
            for n in r['notes']:
                print('  - ' + n)
            print(f"Finish and approve it at {config.PUBLIC_URL}/clients/{r['client_id']}/manifest, then run export.")
        else:
            c = client_for(db, agency, a.agent_id)
            if not c:
                raise PluginError(f'no client with agent id {a.agent_id!r}')
            b = bundle(db, c)
            Path(a.out).write_text(json.dumps(b, indent=2, ensure_ascii=False))
            print(f"Wrote {a.out}: manifest v{b['manifest']['version']} ({b['manifest']['sha256'][:12]}…), key {b['signature']['key_id']}")
            print(f"Public key to pin in the plugin: {b['signature']['public_key']}")
    except (PluginError, manifest.ManifestError, OSError, ValueError) as ex:
        print(str(ex), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
