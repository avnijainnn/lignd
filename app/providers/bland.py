"""Bland, via the post-call webhook (the call record, sent once when the call ends; it has no event-type field).

Signature: header `X-Webhook-Signature` = lowercase hex HMAC-SHA256 of the request body, keyed with the account's
webhook secret (Account Settings → Keys). Bland's own sample signs JSON.stringify(body), so Lignd accepts a match
against the raw bytes or against the compact re-serialised JSON.

Payload: call_id, c_id, call_length (minutes), to, from, inbound, completed, status, answered_by, summary,
concatenated_transcript, transcripts[{id, user, text, created_at}], variables, metadata, call_ended_by,
disposition_tag, pathway_id?, started_at?/created_at?, end_at?. Separate deliveries that carry an `event_type`
(evals, citations, post-transfer transcripts) are ignored.

Limits: tool results are not in the post-call body, so Lignd reads the promise from the conversation and confirms it
by the caller's phone number in the record system. Bland calls have no agent id: Lignd matches the client by
`metadata.lignd_agent_id`, then `pathway_id`, then the business's number (the `to` of an inbound call).
"""
from __future__ import annotations

import json

from .base import Adapter, IngestError, canonical, header, hmac_hex, same, to_ms, turn


class BlandAdapter(Adapter):
    name = 'bland'
    label = 'Bland'
    secret_label = 'Webhook signing secret (Bland → Account Settings → Keys)'
    agent_id_hint = 'Pathway ID or the business phone number the agent answers'
    tool_calls = 'none'
    setup = ('In Bland: put the Lignd webhook URL shown for it as the webhook on each inbound number (Advanced) and in every send-call '
             'request, and paste the account webhook secret here. Bland sets webhooks per number and per call, so '
             'check every number and code path that places calls.')

    def verify(self, raw, headers, secret, config):
        sig = header(headers, 'x-webhook-signature')
        if not secret or not sig:
            return False
        if same(sig, hmac_hex(secret, raw)):
            return True
        try:
            compact = json.dumps(json.loads(raw), separators=(',', ':'), ensure_ascii=False).encode()
        except ValueError:
            return False
        return same(sig, hmac_hex(secret, compact))

    def parse(self, p, config):
        if not isinstance(p, dict):
            raise IngestError('expected a JSON object')
        if p.get('event_type'):
            return []
        cid = p.get('call_id') or p.get('c_id')
        if not cid:
            raise IngestError('missing call_id')
        inbound = bool(p.get('inbound'))
        md = p.get('metadata') if isinstance(p.get('metadata'), dict) else {}
        business = p.get('to') if inbound else p.get('from')
        agent = md.get('lignd_agent_id') or p.get('pathway_id') or (config or {}).get('agent_id') or business
        rows = sorted([t for t in p.get('transcripts') or [] if isinstance(t, dict)], key=lambda t: str(t.get('created_at') or ''))
        items = [turn('agent' if str(t.get('user')).lower() in ('assistant', 'agent', 'bot') else 'user', t.get('text'))
                 for t in rows if str(t.get('user') or '').lower() != 'agent-action']
        if not any(items) and p.get('concatenated_transcript'):
            from .base import parse_text_transcript
            items = parse_text_transcript(p['concatenated_transcript'])
        start = to_ms(p.get('started_at') or p.get('created_at'))
        end = to_ms(p.get('end_at'))
        minutes = p.get('call_length')
        ended_by = str(p.get('call_ended_by') or '')
        return [('call_ended', canonical(
            cid, agent, items, start_ms=start, end_ms=end,
            duration_s=float(minutes) * 60 if isinstance(minutes, (int, float)) else p.get('corrected_duration'),
            direction='inbound' if inbound else 'outbound', from_number=p.get('from'), to_number=p.get('to'),
            disconnection_reason='call_transfer' if 'transfer' in ended_by.lower() else (ended_by or p.get('status')),
            metadata={**md, 'answered_by': p.get('answered_by'), 'disposition': p.get('disposition_tag')},
            analysis={'call_summary': p.get('summary'), 'variables': p.get('variables')} if p.get('summary') else None))]
