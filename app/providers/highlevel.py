"""HighLevel Voice AI (the agent built into HighLevel), via its VoiceAiCallEnd event.

Payload (HighLevel marketplace docs, VoiceAiCallEnd): id, locationId, agentId, contactId, fromNumber, createdAt,
duration, summary, transcript (plain text), translation, extractedData, messageId, trialCall, and
executedCallActions[] with actionType (CALL_TRANSFER, DATA_EXTRACTION, IN_CALL_DATA_EXTRACTION, WORKFLOW_TRIGGER,
SMS, APPOINTMENT_BOOKING, CUSTOM_ACTION, KNOWLEDGE_BASE), actionName, actionParameters, executedAt.

Two ways to get it to Lignd:
  1. A HighLevel workflow: trigger "Transcript Generated" (Voice AI) -> action "Custom Webhook" POSTing the call to
     Lignd's URL with header `X-Lignd-Secret: <secret>` (or Authorization: Bearer <secret>).
  2. A HighLevel marketplace app subscribed to VoiceAiCallEnd. Its deliveries are signed by HighLevel; paste
     HighLevel's webhook public key (PEM) into the connection's config as `public_key` and Lignd checks
     `x-wh-signature` (RSA-SHA256 over the raw body).

Limits, stated plainly: the APPOINTMENT_BOOKING action carries the calendar, not the booked time, so Lignd takes the
time from the conversation and confirms it against the contact's appointments in HighLevel. `createdAt` is read as
the call's start and `duration` as seconds.
"""
from __future__ import annotations

import base64

from .base import Adapter, IngestError, bearer_ok, canonical, header, lignd_hmac_ok, parse_text_transcript, to_ms, tool_items

ACTION_TOOL = {'APPOINTMENT_BOOKING': 'book_appointment', 'CALL_TRANSFER': 'transfer_call', 'SMS': 'send_sms',
               'WORKFLOW_TRIGGER': 'trigger_workflow', 'DATA_EXTRACTION': 'update_contact_field',
               'IN_CALL_DATA_EXTRACTION': 'update_contact_field', 'KNOWLEDGE_BASE': 'lookup_knowledge_base'}
TIME_KEYS = ('startTime', 'start_time', 'selectedSlot', 'appointmentTime', 'slot', 'startAt')


class HighLevelAdapter(Adapter):
    name = 'highlevel'
    label = 'HighLevel Voice AI'
    secret_label = 'Shared secret (sent as X-Lignd-Secret by your workflow)'
    agent_id_hint = 'Voice AI agent ID (agentId)'
    tool_calls = 'actions_only'
    setup = ('In HighLevel: Automation → Workflows → trigger "Transcript Generated" (Voice AI calls) → action '
             '"Custom Webhook", POST to the Lignd webhook URL shown for it with header X-Lignd-Secret set to this secret and the Voice AI '
             'call as the body. Or subscribe a marketplace app to VoiceAiCallEnd and add its public key.')

    def verify(self, raw, headers, secret, config):
        if secret and (bearer_ok(headers, secret) or lignd_hmac_ok(raw, headers, secret)):
            return True
        pem = (config or {}).get('public_key')
        sig = header(headers, 'x-wh-signature')
        if pem and sig:
            try:
                from cryptography.hazmat.primitives import hashes, serialization
                from cryptography.hazmat.primitives.asymmetric import padding
                key = serialization.load_pem_public_key(pem.encode())
                key.verify(base64.b64decode(sig), raw, padding.PKCS1v15(), hashes.SHA256())
                return True
            except Exception:
                return False
        return False

    def parse(self, p, config):
        if not isinstance(p, dict):
            raise IngestError('expected a JSON object')
        typ = str(p.get('type') or 'VoiceAiCallEnd')
        if typ not in ('VoiceAiCallEnd', 'TranscriptGenerated', 'voice_ai_call_end'):
            return []
        call_id = p.get('id') or p.get('callId') or p.get('call_id')
        agent_id = p.get('agentId') or p.get('agent_id')
        if not call_id or not agent_id:
            raise IngestError('missing id or agentId')
        items = parse_text_transcript(p.get('transcript') or '', agent_labels=('voice ai', 'agent'),
                                      caller_labels=('contact', 'caller'))
        contact = p.get('contactId')
        transferred = False
        for i, a in enumerate(p.get('executedCallActions') or []):
            if not isinstance(a, dict):
                continue
            at = str(a.get('actionType') or '')
            params = a.get('actionParameters') if isinstance(a.get('actionParameters'), dict) else {}
            name = ACTION_TOOL.get(at) or (a.get('actionName') or at or 'custom_action')
            args = {'contactId': contact}
            if at == 'APPOINTMENT_BOOKING':
                args['calendarId'] = params.get('calendarId')
                for k in TIME_KEYS:
                    if params.get(k):
                        args['startTime'] = params[k]
                        break
            elif at == 'CALL_TRANSFER':
                args['to'] = params.get('transferToValue')
                transferred = True
            elif at == 'SMS':
                args['message'] = params.get('messageBody')
            items += tool_items(a.get('_id') or f'hl_{i}', name, args, {'executedAt': a.get('executedAt'), 'actionName': a.get('actionName')}, True)
        start = to_ms(p.get('createdAt') or p.get('startedAt'))
        return [('call_ended', canonical(
            call_id, agent_id, items, start_ms=start, duration_s=p.get('duration'), from_number=p.get('fromNumber'),
            to_number=p.get('toNumber'), direction=p.get('direction') or 'inbound',
            disconnection_reason='call_transfer' if transferred else None,
            metadata={'contact_id': contact, 'location_id': p.get('locationId'), 'message_id': p.get('messageId'),
                      'trial_call': bool(p.get('trialCall'))},
            analysis={'call_summary': p.get('summary'), 'extracted_data': p.get('extractedData')} if p.get('summary') or p.get('extractedData') else None))]
