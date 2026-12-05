"""Provider adapter layer: one way in for every voice platform an agency might use.

Every platform sends "the call is over" in its own shape and signs it its own way. An adapter does exactly two
things for one platform:

    verify(raw_body, headers, secret, config) -> bool     is this really from that platform (that account)?
    parse(payload, config) -> list[(event, call)]          the call, in Lignd's canonical call shape

Everything after that (webhook inbox, dedupe, snapshots, binding, checks, record reads, cases) is the same for
every platform, because it only ever sees the canonical call.

The canonical call ("Lignd call") is a plain dict; its field names follow Retell's call object, because that is
the shape the pipeline was first written against (see `canonical.py` for the full contract):

    {'call_id', 'agent_id', 'agent_version', 'start_timestamp' (ms), 'end_timestamp' (ms), 'direction',
     'from_number', 'to_number', 'disconnection_reason', 'metadata', 'call_analysis',
     'transcript_with_tool_calls': [ {'role': 'agent'|'user', 'content'}
                                   | {'role': 'tool_call_invocation', 'tool_call_id', 'name', 'arguments'}
                                   | {'role': 'tool_call_result', 'tool_call_id', 'content', 'successful'} ]}

Adapters (see REGISTRY): retell, vapi (the original webhooks), highlevel (HighLevel Voice AI), elevenlabs,
synthflow, bland, generic (send the canonical call yourself), and mapping (any other platform, described by a
field map the agency fills in, no code).
"""
from __future__ import annotations

from .base import Adapter, IngestError
from .bland import BlandAdapter
from .elevenlabs import ElevenLabsAdapter
from .generic import GenericAdapter
from .highlevel import HighLevelAdapter
from .mapping import MappingAdapter
from .retell_url import RetellUrlAdapter
from .synthflow import SynthflowAdapter

REGISTRY: dict[str, Adapter] = {a.name: a for a in (
    HighLevelAdapter(), ElevenLabsAdapter(), SynthflowAdapter(), BlandAdapter(), GenericAdapter(), MappingAdapter(),
    RetellUrlAdapter(),
)}
# Retell and Vapi keep their original endpoints and credentials (Settings -> Retell / Vapi); they are listed here so
# every part of the app can name every platform the same way.
BUILTIN = {'retell': 'Retell', 'vapi': 'Vapi'}
ALL_PROVIDERS = tuple(BUILTIN) + tuple(REGISTRY)
LABELS = {**BUILTIN, **{k: a.label for k, a in REGISTRY.items()}}


def get(name: str) -> Adapter:
    a = REGISTRY.get((name or '').lower())
    if not a:
        raise IngestError(f'Unknown voice platform: {name}', 404)
    return a


__all__ = ['Adapter', 'IngestError', 'REGISTRY', 'BUILTIN', 'ALL_PROVIDERS', 'LABELS', 'get']
