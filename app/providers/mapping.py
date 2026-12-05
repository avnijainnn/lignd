"""Any other platform, described by a field map instead of code.

The agency (or Lignd staff) writes a small JSON map on the connection that says where each field lives in that
platform's webhook. Paths use dots and [n] / [*]: "data.call.id", "messages[*]".

    {"auth": {"type": "bearer"}                        # bearer | hmac_hex | hmac_b64 | none (testing only)
              | {"type": "hmac_hex", "header": "X-Signature", "prefix": "sha256="},
     "only_if": {"path": "event", "equals": "call.completed"},       # optional: ignore other deliveries
     "fields": {"call_id": "data.id", "agent_id": "data.assistant_id", "agent_version": "data.version",
                "started_at": "data.started_at", "ended_at": "data.ended_at", "duration_s": "data.duration",
                "direction": "data.direction", "from": "data.from", "to": "data.to",
                "transcript": "data.transcript",                    # a string, or a list of turn objects
                "turn_role": "role", "turn_text": "text",           # inside each turn object
                "tool_calls": "data.tool_calls", "tool_name": "name", "tool_args": "arguments",
                "tool_result": "result", "tool_ok": "success"},
     "roles": {"agent": ["assistant", "ai"], "caller": ["customer"]},
     "event": "call_ended"}
"""
from __future__ import annotations

import json

from .base import (Adapter, IngestError, bearer_ok, canonical, dig, header, hmac_b64, hmac_hex, parse_text_transcript,
                   same, to_ms, tool_items, turn)


def validate_map(cfg: dict) -> dict:
    if not isinstance(cfg, dict):
        raise IngestError('The field map must be a JSON object')
    f = cfg.get('fields') or {}
    missing = [k for k in ('call_id', 'agent_id', 'transcript') if not f.get(k)]
    if missing:
        raise IngestError('The field map needs fields.' + ', fields.'.join(missing))
    a = cfg.get('auth') or {'type': 'bearer'}
    if a.get('type') not in ('bearer', 'hmac_hex', 'hmac_b64', 'none'):
        raise IngestError('auth.type must be bearer, hmac_hex, hmac_b64 or none')
    if a.get('type') in ('hmac_hex', 'hmac_b64') and not a.get('header'):
        raise IngestError('auth.header is needed for an HMAC signature')
    return cfg


class MappingAdapter(Adapter):
    name = 'mapping'
    label = 'Other platform (field map)'
    secret_label = 'Secret or HMAC key the platform uses'
    agent_id_hint = 'The agent ID found at fields.agent_id'
    setup = ('Point the platform\'s end-of-call webhook at the Lignd webhook URL shown for it, and describe where its fields are in the '
             'connection\'s field map (README: "Field map"). No code needed.')

    def verify(self, raw, headers, secret, config):
        a = (config or {}).get('auth') or {'type': 'bearer'}
        t = a.get('type')
        if t == 'none':
            return True
        if not secret:
            return False
        if t == 'bearer':
            return bearer_ok(headers, secret)
        sig = header(headers, a.get('header') or '') or ''
        pre = a.get('prefix') or ''
        if pre and sig.startswith(pre):
            sig = sig[len(pre):]
        want = hmac_hex(secret, raw) if t == 'hmac_hex' else hmac_b64(secret, raw)
        return same(sig, want)

    def parse(self, p, config):
        cfg = validate_map(config or {})
        cond = cfg.get('only_if')
        if cond and str(dig(p, cond.get('path'))) != str(cond.get('equals')):
            return []
        f = cfg['fields']
        g = lambda k: dig(p, f[k]) if f.get(k) else None    # noqa: E731
        cid, aid = g('call_id'), g('agent_id')
        if not cid or not aid:
            raise IngestError('the field map found no call id or agent id in this delivery')
        roles = cfg.get('roles') or {}
        agent_words = {str(x).lower() for x in roles.get('agent') or []}
        caller_words = {str(x).lower() for x in roles.get('caller') or []}
        tr = g('transcript')
        if isinstance(tr, list):
            items = []
            for t in tr:
                if not isinstance(t, dict):
                    continue
                r = str(dig(t, f.get('turn_role') or 'role') or '').lower()
                r = 'agent' if r in agent_words else 'user' if r in caller_words else r
                items.append(turn(r, dig(t, f.get('turn_text') or 'text')))
        else:
            items = parse_text_transcript(str(tr or ''), agent_labels=agent_words, caller_labels=caller_words)
        tcs = g('tool_calls') if f.get('tool_calls') else []
        for i, tc in enumerate(tcs if isinstance(tcs, list) else []):
            if not isinstance(tc, dict):
                continue
            args = dig(tc, f.get('tool_args') or 'arguments')
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {'raw': args}
            ok = dig(tc, f.get('tool_ok')) if f.get('tool_ok') else True
            items += tool_items(f'm_{i}', dig(tc, f.get('tool_name') or 'name') or '', args or {},
                                dig(tc, f.get('tool_result') or 'result'), ok is not False)
        return [(cfg.get('event') or 'call_ended', canonical(
            cid, aid, items, start_ms=to_ms(g('started_at')), end_ms=to_ms(g('ended_at')), duration_s=g('duration_s'),
            agent_version=g('agent_version'), direction=g('direction'), from_number=g('from'), to_number=g('to')))]
