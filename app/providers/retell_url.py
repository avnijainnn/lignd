"""Retell without an API key: the agent-level webhook, authenticated by a secret in the URL.

Retell signs account webhooks with the account's API key, so verifying them needs that key. For a trial, an agency
can instead set one agent's own webhook URL (agent settings -> Webhook URL) to the Lignd URL with the connection
secret in it:

    https://app.lignd.com/ingest/retell_url/<agency key>?s=<secret>

Lignd then sees only that agent's calls and never holds a credential for the Retell account. The trade-off is that
the URL itself is the secret (anyone who has it can post calls), so these connections expire (14 days by default)
and an agency moves to the signed webhook with its API key when it subscribes. The payload is Retell's own
{"event", "call"} body, already in the canonical shape.
"""
from __future__ import annotations

from .base import Adapter, IngestError, same

EVENTS = ('call_ended', 'call_analyzed')


class RetellUrlAdapter(Adapter):
    name = 'retell_url'
    label = 'Retell (one agent, no API key)'
    secret_label = 'URL secret (Lignd creates it)'
    agent_id_hint = 'Retell agent ID (agent_...)'
    setup = ('In Retell, open the agent → Webhook URL, and paste the Lignd URL including ?s=… . Only that agent\'s calls '
             'reach Lignd, and no API key is shared. Expires after the trial; switch to the signed account webhook to keep it.')

    def verify(self, raw, headers, secret, config):
        return same(headers.get('x-lignd-url-secret'), secret)

    def parse(self, p, config):
        if not isinstance(p, dict):
            raise IngestError('expected a JSON object')
        ev = p.get('event')
        if ev not in EVENTS:
            return []
        c = p.get('call')
        if not isinstance(c, dict) or not c.get('call_id') or not c.get('agent_id'):
            raise IngestError('missing call.call_id or call.agent_id')
        c = dict(c)
        c.setdefault('transcript_with_tool_calls', c.get('transcript_object') or [])
        c.setdefault('metadata', {})
        c['metadata'] = {**(c.get('metadata') or {}), 'lignd_auth': 'url_secret'}
        return [(ev, c)]
