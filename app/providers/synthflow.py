"""Synthflow, via its post-call webhook.

Signature (Synthflow security docs): header `Synthflow-Signature` (shown in their examples as the server variable
HTTP_SYNTHFLOW_SIGNATURE) = base64(HMAC-SHA256(workspace webhook secret, call_id)). Sub-accounts that do not share
the workspace key send unsigned webhooks; for those, put the secret in an `X-Lignd-Secret` header if the sending
side can, otherwise leave the connection unsigned only for testing.

Payload: {status, lead: {name, phone_number, prompt_variables}, call: {call_id, model_id, status, end_call_reason,
start_time (ISO 8601 with offset), duration, timezone, transcript ("bot: ...\\nhuman: ..."), ...},
executed_actions: {<name>: {name, action_type, parameters_hard_coded, parameters_from_llm, error_message,
return_value, timestamp}}, analysis, collected_variables, action_execution_timeline?}.

Notes: Synthflow sends the post-call webhook to the `external_webhook_url` given per call (outbound) or set on the
agent; every source of calls must point at Lignd. `duration` is read as seconds.
"""
from __future__ import annotations

import json

from .base import Adapter, IngestError, bearer_ok, canonical, header, hmac_b64, parse_text_transcript, same, to_ms, tool_items


class SynthflowAdapter(Adapter):
    name = 'synthflow'
    label = 'Synthflow'
    secret_label = 'Webhook secret (Synthflow → Workspace Settings → Security → Webhooks)'
    agent_id_hint = 'Synthflow agent ID (model_id)'
    setup = ('In Synthflow: set the post-call webhook (external_webhook_url, on the agent or in each Make-a-call '
             'request) to the Lignd webhook URL shown for it, and paste the workspace webhook secret here.')

    def verify(self, raw, headers, secret, config):
        if not secret:
            return False
        if bearer_ok(headers, secret):
            return True
        sig = header(headers, 'synthflow-signature', 'x-synthflow-signature', 'http_synthflow_signature')
        try:
            cid = (json.loads(raw).get('call') or {}).get('call_id')
        except (ValueError, AttributeError):
            return False
        return bool(cid) and same(sig, hmac_b64(secret, str(cid).encode()))

    def parse(self, p, config):
        if not isinstance(p, dict):
            raise IngestError('expected a JSON object')
        c = p.get('call') or {}
        if not c.get('call_id') or not c.get('model_id'):
            raise IngestError('missing call.call_id or call.model_id')
        items = parse_text_transcript(c.get('transcript') or '')
        acts = p.get('executed_actions') or {}
        acts = list(acts.values()) if isinstance(acts, dict) else (acts if isinstance(acts, list) else [])
        acts = sorted([a for a in acts if isinstance(a, dict)], key=lambda a: str(a.get('timestamp') or ''))
        for i, a in enumerate(acts):
            args = {}
            for k in ('parameters_hard_coded', 'parameters_from_llm'):
                v = a.get(k)
                if isinstance(v, str):
                    try:
                        v = json.loads(v)
                    except ValueError:
                        v = {'raw': v}
                if isinstance(v, dict):
                    args.update(v)
            items += tool_items(a.get('action_id') or f'sf_{i}', a.get('name') or a.get('action_type') or 'action', args,
                                a.get('return_value'), not a.get('error_message'))
        lead = p.get('lead') or {}
        direction = c.get('direction') or ('outbound' if lead.get('phone_number') and not c.get('from_number') else 'inbound')
        caller = c.get('from_number') or (lead.get('phone_number') if direction == 'inbound' else None)
        reason = c.get('end_call_reason') or ''
        return [('call_ended', canonical(
            c['call_id'], c['model_id'], items, start_ms=to_ms(c.get('start_time')), duration_s=c.get('duration'),
            direction=direction, from_number=caller,
            to_number=c.get('to_number') or (lead.get('phone_number') if direction == 'outbound' else None),
            disconnection_reason='call_transfer' if 'transfer' in str(reason).lower() else reason,
            metadata={'lead_name': lead.get('name'), 'external_id': c.get('external_id'), 'timezone': c.get('timezone')},
            analysis={'analysis': p.get('analysis'), 'collected_variables': p.get('collected_variables')} if p.get('analysis') else None))]
