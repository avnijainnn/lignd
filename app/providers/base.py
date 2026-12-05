"""Shared pieces for provider adapters: the adapter interface, signature helpers, canonical-call builders."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timezone


class IngestError(ValueError):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


class Adapter:
    """One voice platform. Subclasses set name/label/setup and implement verify() and parse()."""
    name = ''
    label = ''
    # What the agency pastes into Lignd (shown in Settings) and what it configures on the platform
    secret_label = 'Signing secret'
    setup = ''
    # where this platform's agent id comes from, shown on the client form
    agent_id_hint = 'Agent ID'
    # does this platform's payload carry the agent's tool calls (bookings with their arguments)?
    tool_calls = 'full'          # full | actions_only | none

    def verify(self, raw: bytes, headers: dict, secret: str, config: dict) -> bool:
        raise NotImplementedError

    def parse(self, payload: dict, config: dict) -> list[tuple[str, dict]]:
        """[(event, canonical_call)]. Empty list = a message this adapter deliberately ignores."""
        raise NotImplementedError


# ------------------------------------------------------------------ signatures
def header(headers: dict, *names: str) -> str | None:
    low = {str(k).lower(): v for k, v in (headers or {}).items()}
    for n in names:
        v = low.get(n.lower())
        if v:
            return str(v)
    return None


def hmac_hex(secret: str, msg: bytes) -> str:
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def hmac_b64(secret: str, msg: bytes) -> str:
    return base64.b64encode(hmac.new(secret.encode(), msg, hashlib.sha256).digest()).decode()


def same(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(str(a).strip(), str(b).strip())


def bearer_ok(headers: dict, secret: str) -> bool:
    """`Authorization: Bearer <secret>` or `X-Lignd-Secret: <secret>` (for platforms that can only add a header)."""
    auth = header(headers, 'authorization') or ''
    tok = auth[7:].strip() if auth.lower().startswith('bearer ') else None
    return same(tok, secret) or same(header(headers, 'x-lignd-secret'), secret)


def lignd_hmac_ok(raw: bytes, headers: dict, secret: str) -> bool:
    """`X-Lignd-Signature: sha256=<hex HMAC-SHA256 of the raw body>`."""
    sig = header(headers, 'x-lignd-signature') or ''
    sig = sig.split('=', 1)[1] if sig.lower().startswith('sha256=') else sig
    return same(sig, hmac_hex(secret, raw))


def sign_lignd(raw: bytes, secret: str) -> str:
    return 'sha256=' + hmac_hex(secret, raw)


# ------------------------------------------------------------------ time
def to_ms(v) -> int | None:
    """Unix seconds, unix ms, or ISO 8601 -> unix ms. None when it cannot be read."""
    if v is None or v == '':
        return None
    if isinstance(v, (int, float)):
        return int(v if v > 10_000_000_000 else v * 1000)
    s = str(v).strip()
    if re.fullmatch(r'\d+(\.\d+)?', s):
        return to_ms(float(s))
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def now_ms() -> int:
    return int(time.time() * 1000)


# ------------------------------------------------------------------ canonical call
AGENT_ROLES = {'agent', 'assistant', 'bot', 'ai', 'model'}
CALLER_ROLES = {'user', 'human', 'caller', 'customer', 'contact', 'lead'}


def role_of(r) -> str | None:
    r = str(r or '').strip().lower()
    if r in AGENT_ROLES:
        return 'agent'
    if r in CALLER_ROLES:
        return 'user'
    return None


def turn(role: str, text: str) -> dict | None:
    r = role_of(role) or role
    t = str(text or '').strip()
    return {'role': r, 'content': t} if t and r in ('agent', 'user') else None


def tool_items(tid: str, name: str, args, result=None, ok: bool | None = True) -> list[dict]:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {'raw': args}
    out = [{'role': 'tool_call_invocation', 'tool_call_id': tid, 'name': name or '', 'arguments': json.dumps(args or {})}]
    if result is not None or ok is not None:
        out.append({'role': 'tool_call_result', 'tool_call_id': tid,
                    'content': result if isinstance(result, str) else json.dumps(result if result is not None else {}),
                    'successful': ok is not False})
    return out


LINE = re.compile(r'^\s*([A-Za-z][A-Za-z _-]{0,20})\s*:\s*(.*)$')


def parse_text_transcript(text: str, agent_labels=(), caller_labels=()) -> list[dict]:
    """'bot: hi\\nhuman: hello' (or Agent:/User:, AI:/Customer: ...) -> canonical turns.
    A line with no speaker label continues the previous turn."""
    agents = {x.lower() for x in AGENT_ROLES | set(agent_labels)}
    callers = {x.lower() for x in CALLER_ROLES | set(caller_labels)}
    items: list[dict] = []
    for line in str(text or '').splitlines():
        m = LINE.match(line)
        who = m.group(1).strip().lower() if m else None
        if m and (who in agents or who in callers):
            t = turn('agent' if who in agents else 'user', m.group(2))
            if t:
                items.append(t)
        elif line.strip() and items:
            items[-1]['content'] += ' ' + line.strip()
    return items


def canonical(call_id, agent_id, items, *, start_ms=None, end_ms=None, duration_s=None, agent_version=None,
              direction=None, from_number=None, to_number=None, disconnection_reason=None, metadata=None,
              analysis=None) -> dict:
    if end_ms is None and start_ms is not None and duration_s:
        try:
            end_ms = int(start_ms + float(duration_s) * 1000)
        except (TypeError, ValueError):
            end_ms = None
    c = {'call_id': str(call_id) if call_id is not None else None, 'agent_id': str(agent_id) if agent_id is not None else None,
         'agent_version': agent_version if agent_version not in (None, '') else 'unknown',
         'transcript_with_tool_calls': [i for i in items if i], 'direction': direction or 'inbound',
         'from_number': from_number, 'to_number': to_number, 'disconnection_reason': disconnection_reason,
         'metadata': metadata or {}}
    if start_ms is not None:
        c['start_timestamp'] = start_ms
    if end_ms is not None:
        c['end_timestamp'] = end_ms
    if analysis:
        c['call_analysis'] = analysis
    return c


def dig(obj, path: str):
    """'data.call.id', 'items[0].text', 'turns[*].text' (list result) -> value or None."""
    cur = [obj]
    many = False
    for part in re.findall(r'[^.\[\]]+|\[\*\]|\[\d+\]', str(path or '')):
        nxt = []
        for c in cur:
            if part == '[*]':
                many = True
                if isinstance(c, list):
                    nxt.extend(c)
            elif part.startswith('['):
                i = int(part[1:-1])
                if isinstance(c, list) and -len(c) <= i < len(c):
                    nxt.append(c[i])
            elif isinstance(c, dict) and part in c:
                nxt.append(c[part])
        cur = nxt
    if many:
        return cur
    return cur[0] if cur else None
