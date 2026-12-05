"""Lignd gate client: check an AI agent's action against the signed manifest before running it.

One file, standard library only, so it drops into any voice-agent codebase (Pipecat, LiveKit Agents, Bolna,
a home-grown loop). Usage:

    gate = LigndGate("https://lignd.example.com/gate/generic/<key>", secret="<gate secret>", agent_id="agent_123")
    d = gate.check("book_appointment", {"startTime": "2026-11-05T10:00:00-06:00"},
                   call_id="call_1", transcript=[{"role": "user", "text": "Thursday at 10 please"}])
    if d.allowed:
        book(...)
    else:
        say(d.say_to_caller)

Framework helpers:
    gate.pipecat(handler)          wrap a Pipecat function handler (async def handler(params))
    gate.tool(fn)                  wrap any tool function (sync or async); keeps its signature, so LiveKit's
                                   @function_tool and similar decorators still read the parameters
"""
from __future__ import annotations

import functools
import inspect
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field


@dataclass
class Decision:
    status: str                      # allowed | not_done | already_booked | error
    say_to_caller: str | None = None
    reason: str | None = None
    raw: dict = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        return self.status == 'allowed'

    def for_agent(self) -> dict:
        """What to hand back to the LLM as the tool result when the action did not run."""
        return {'status': self.status, 'lignd': self.reason, 'say_to_caller': self.say_to_caller}


class LigndGate:
    def __init__(self, url: str, secret: str, agent_id: str, *, timeout: float = 3.0, fail_open: bool = True):
        self.url, self.secret, self.agent_id, self.timeout, self.fail_open = url, secret, agent_id, timeout, fail_open

    # ------------------------------------------------------------------ core
    def check(self, tool: str, args: dict, *, call_id: str | None = None, started_at: str | None = None,
              from_number: str | None = None, transcript=None) -> Decision:
        body = {'tool': tool, 'args': args or {}, 'check_only': True,
                'call': {k: v for k, v in {'id': call_id, 'agent_id': self.agent_id, 'started_at': started_at,
                                            'from_number': from_number, 'transcript': _transcript(transcript)}.items() if v}}
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method='POST',
                                     headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {self.secret}'})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                out = json.loads(r.read() or b'{}')
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            # Lignd unreachable: the caller's fail mode decides, the same way the server's does
            if self.fail_open:
                return Decision('allowed', reason=f'Lignd unreachable ({type(e).__name__}); allowed by fail-open', raw={})
            return Decision('error', say_to_caller='Let me have a team member confirm that for you.',
                            reason=f'Lignd unreachable ({type(e).__name__}); blocked by fail-closed', raw={})
        return Decision(out.get('status', 'error'), out.get('say_to_caller'), out.get('lignd'), out)

    async def acheck(self, *a, **kw) -> Decision:
        import asyncio
        return await asyncio.to_thread(self.check, *a, **kw)

    # ------------------------------------------------------------------ wrappers
    def tool(self, fn=None, *, name: str | None = None, call_id=None, transcript=None):
        """Decorator for a tool function. `call_id` / `transcript` may be values or callables taking the
        function's arguments. A blocked action returns the instruction for the agent instead of running."""
        def deco(f):
            tool_name = name or f.__name__
            sig = inspect.signature(f)

            def _args(a, kw):
                b = sig.bind_partial(*a, **kw)
                return {k: v for k, v in b.arguments.items() if _plain(v)}

            def _ctx(v, a, kw):
                return v(*a, **kw) if callable(v) else v

            if inspect.iscoroutinefunction(f):
                @functools.wraps(f)
                async def wrapper(*a, **kw):
                    d = await self.acheck(tool_name, _args(a, kw), call_id=_ctx(call_id, a, kw), transcript=_ctx(transcript, a, kw))
                    return await f(*a, **kw) if d.allowed else json.dumps(d.for_agent())
            else:
                @functools.wraps(f)
                def wrapper(*a, **kw):
                    d = self.check(tool_name, _args(a, kw), call_id=_ctx(call_id, a, kw), transcript=_ctx(transcript, a, kw))
                    return f(*a, **kw) if d.allowed else json.dumps(d.for_agent())
            return wrapper
        return deco(fn) if fn else deco

    def pipecat(self, handler, *, call_id=None):
        """Wrap a Pipecat function handler: `llm.register_function("book_appointment", gate.pipecat(book))`.
        Reads params.function_name, params.arguments and the conversation from params.context."""
        @functools.wraps(handler)
        async def wrapper(params):
            msgs = _context_messages(getattr(params, 'context', None))
            cid = call_id(params) if callable(call_id) else call_id
            d = await self.acheck(params.function_name, dict(params.arguments or {}), call_id=cid, transcript=msgs)
            if d.allowed:
                return await handler(params)
            await params.result_callback(d.for_agent())
        return wrapper


def _plain(v) -> bool:
    return isinstance(v, (str, int, float, bool, list, dict, type(None)))


def _transcript(t):
    if not t:
        return None
    if isinstance(t, str):
        return t
    out = []
    for m in t:
        if isinstance(m, dict):
            role, text = m.get('role'), m.get('text') or m.get('content')
        else:
            role, text = getattr(m, 'role', None), getattr(m, 'text', None) or getattr(m, 'content', None)
        if isinstance(text, list):   # OpenAI-style content parts
            text = ' '.join(p.get('text', '') for p in text if isinstance(p, dict))
        if role in ('user', 'assistant', 'agent', 'caller') and text:
            out.append({'role': role, 'text': str(text)})
    return out or None


def _context_messages(ctx):
    if ctx is None:
        return None
    for attr in ('get_messages', 'messages'):
        v = getattr(ctx, attr, None)
        if callable(v):
            try:
                return v()
            except TypeError:
                continue
        if v is not None:
            return v
    return None
