"""ElevenLabs Agents (ElevenAgents / Conversational AI), via the post_call_transcription webhook.

Signature: header `ElevenLabs-Signature: t=<unix seconds>,v0=<hex>`, where hex = HMAC-SHA256(secret,
"<t>.<raw body>"). The header may carry several v0 values (any one may match); deliveries older than 30 minutes are
refused, as the ElevenLabs SDKs do.

Payload: {type: post_call_transcription, event_timestamp, data: {agent_id, conversation_id, status, version_id,
transcript: [{role: agent|user, message, time_in_call_secs, tool_calls, tool_results}], metadata:
{start_time_unix_secs, call_duration_secs, termination_reason, phone_call?}, analysis: {call_successful,
transcript_summary, ...}}}. Tool call and phone fields are read defensively, since their sub-fields are not in the
public webhook page: tool_calls[].{request_id, tool_name, params_as_json}, tool_results[].{request_id, result_value,
is_error}, metadata.phone_call.{direction, external_number, agent_number}.
"""
from __future__ import annotations

import time

from .base import Adapter, IngestError, canonical, hmac_hex, header, same, tool_items, turn

TOLERANCE_S = 30 * 60


class ElevenLabsAdapter(Adapter):
    name = 'elevenlabs'
    label = 'ElevenLabs Agents'
    secret_label = 'Webhook signing secret (from ElevenLabs → Settings → Webhooks)'
    agent_id_hint = 'ElevenLabs agent ID (agent_id)'
    setup = ('In ElevenLabs: Agents → Settings → Post-call webhook → create a webhook with the Lignd webhook URL shown for it, enable '
             '"transcript" events, and paste the signing secret it shows here.')

    def verify(self, raw, headers, secret, config):
        sig = header(headers, 'elevenlabs-signature') or ''
        parts = [x.strip() for x in sig.split(',') if '=' in x]
        ts = next((x[2:] for x in parts if x.startswith('t=')), None)
        sigs = [x[3:] for x in parts if x.startswith('v0=')]
        if not secret or not ts or not sigs or not ts.isdigit():
            return False
        if abs(time.time() - int(ts)) > TOLERANCE_S:
            return False
        want = hmac_hex(secret, ts.encode() + b'.' + raw)
        return any(same(s, want) for s in sigs)

    def parse(self, p, config):
        if not isinstance(p, dict):
            raise IngestError('expected a JSON object')
        if p.get('type') != 'post_call_transcription':
            return []                       # audio and call-initiation-failure webhooks carry no conversation
        d = p.get('data') or {}
        if not d.get('conversation_id') or not d.get('agent_id'):
            raise IngestError('missing conversation_id or agent_id')
        items, open_calls = [], {}
        for e in d.get('transcript') or []:
            if not isinstance(e, dict):
                continue
            t = turn(e.get('role'), e.get('message'))
            if t:
                items.append(t)
            for tc in e.get('tool_calls') or []:
                if isinstance(tc, dict):
                    rid = tc.get('request_id') or f"el_{len(open_calls)}"
                    open_calls[rid] = {'name': tc.get('tool_name') or '', 'args': tc.get('params_as_json') or tc.get('params') or {}}
                    items.append(None)               # placeholder: keeps the tool at its place in the conversation
                    open_calls[rid]['at'] = len(items) - 1
            for tr in e.get('tool_results') or []:
                if isinstance(tr, dict) and tr.get('request_id') in open_calls:
                    open_calls[tr['request_id']]['result'] = tr.get('result_value')
                    open_calls[tr['request_id']]['ok'] = not tr.get('is_error')
        # expand placeholders in order
        out = []
        by_at = {v['at']: (rid, v) for rid, v in open_calls.items()}
        for i, it in enumerate(items):
            if it is not None:
                out.append(it)
            elif i in by_at:
                rid, v = by_at[i]
                out += tool_items(rid, v['name'], v['args'], v.get('result'), v.get('ok', True if 'result' in v else None))
        md = d.get('metadata') or {}
        ph = md.get('phone_call') if isinstance(md.get('phone_call'), dict) else {}
        direction = ph.get('direction') or 'inbound'
        ext, own = ph.get('external_number'), ph.get('agent_number')
        an = d.get('analysis') or {}
        start = md.get('start_time_unix_secs')
        return [('call_analyzed', canonical(
            d['conversation_id'], d['agent_id'], out, start_ms=int(start * 1000) if isinstance(start, (int, float)) else None,
            duration_s=md.get('call_duration_secs'), agent_version=d.get('version_id'), direction=direction,
            from_number=ext if direction == 'inbound' else own, to_number=own if direction == 'inbound' else ext,
            disconnection_reason=md.get('termination_reason'),
            metadata={'user_id': d.get('user_id'), 'status': d.get('status')},
            analysis={'call_summary': an.get('transcript_summary'), 'call_successful': an.get('call_successful'),
                      'data_collection': an.get('data_collection_results')}))]
