"""Lignd's own call format, for anything else: a Pipecat or LiveKit bot, an in-house stack, an n8n/Zapier/Make
flow that relays another platform's webhook.

Auth: `Authorization: Bearer <secret>` (or `X-Lignd-Secret`), or `X-Lignd-Signature: sha256=<hex HMAC of body>`.

Body (simple form):
    {"event": "call_ended",                       # or "call_analyzed" for a later, richer copy of the same call
     "call": {"id": "c_123", "agent_id": "front-desk", "agent_version": "7",
              "started_at": "2026-11-19T15:00:00Z", "ended_at": "2026-11-19T15:04:10Z",   # ISO, unix s or unix ms
              "direction": "inbound", "from": "+15125550142", "to": "+15125550100",
              "turns": [{"role": "agent"|"caller", "text": "..."}, ...],     # or "transcript": "Agent: ...\\nCaller: ..."
              "tool_calls": [{"name": "book_appointment", "args": {...}, "result": {...}, "ok": true,
                              "after_turn": 3}],                             # after_turn: 0-based index in turns
              "transferred": false, "metadata": {...}, "analysis": {...}}}
Body (canonical form): {"event": ..., "call": <a Lignd canonical call, see providers/__init__.py>}.
"""
from __future__ import annotations

from .base import (Adapter, IngestError, bearer_ok, canonical, lignd_hmac_ok, parse_text_transcript, to_ms,
                   tool_items, turn)

EVENTS = ('call_ended', 'call_analyzed')


class GenericAdapter(Adapter):
    name = 'generic'
    label = 'Lignd call format (any platform)'
    secret_label = 'Secret your sender uses (Bearer token or HMAC key)'
    agent_id_hint = 'Your agent ID (call.agent_id)'
    setup = ('POST each finished call to the Lignd webhook URL shown for it in Lignd\'s call format (README: "Lignd call format"), with '
             'Authorization: Bearer <this secret> or an X-Lignd-Signature HMAC. Works from code, n8n, Zapier or Make.')

    def verify(self, raw, headers, secret, config):
        return bool(secret) and (bearer_ok(headers, secret) or lignd_hmac_ok(raw, headers, secret))

    def parse(self, p, config):
        if not isinstance(p, dict):
            raise IngestError('expected a JSON object')
        ev = p.get('event') or 'call_ended'
        if ev not in EVENTS:
            return []
        c = p.get('call') if isinstance(p.get('call'), dict) else None
        if c is None:
            raise IngestError('missing "call" object')
        if 'transcript_with_tool_calls' in c:                     # already canonical
            if not c.get('call_id') or not c.get('agent_id'):
                raise IngestError('missing call_id or agent_id')
            return [(ev, c)]
        cid, aid = c.get('id') or c.get('call_id'), c.get('agent_id')
        if not cid or not aid:
            raise IngestError('missing call.id or call.agent_id')
        if isinstance(c.get('turns'), list):
            turns = [turn('agent' if str(t.get('role')).lower() in ('agent', 'assistant', 'bot') else 'user', t.get('text'))
                     for t in c['turns'] if isinstance(t, dict)]
        else:
            turns = parse_text_transcript(c.get('transcript') or '')
        tools = [t for t in c.get('tool_calls') or [] if isinstance(t, dict)]
        items, real = [], [t for t in turns if t]
        placed = set()
        for i, t in enumerate(real):
            items.append(t)
            for j, tc in enumerate(tools):
                if j not in placed and tc.get('after_turn') == i:
                    items += tool_items(tc.get('id') or f'g_{j}', tc.get('name'), tc.get('args') or tc.get('arguments') or {},
                                        tc.get('result'), tc.get('ok', True))
                    placed.add(j)
        for j, tc in enumerate(tools):          # no position given: after the conversation
            if j not in placed:
                items += tool_items(tc.get('id') or f'g_{j}', tc.get('name'), tc.get('args') or tc.get('arguments') or {},
                                    tc.get('result'), tc.get('ok', True))
        return [(ev, canonical(
            cid, aid, items, start_ms=to_ms(c.get('started_at')), end_ms=to_ms(c.get('ended_at')),
            duration_s=c.get('duration_s'), agent_version=c.get('agent_version'), direction=c.get('direction'),
            from_number=c.get('from'), to_number=c.get('to'),
            disconnection_reason='call_transfer' if c.get('transferred') else c.get('end_reason'),
            metadata=c.get('metadata') or {}, analysis=c.get('analysis')))]
