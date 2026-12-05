"""The Lignd plugin: check a voice agent's actions against the business's signed manifest, inside the agent's own app."""
from __future__ import annotations

import asyncio
import dataclasses
import functools
import inspect
import json
import os
import re
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import bundle as bundlemod
from ._engine import gate
from ._engine import manifest as manifestmod
from ._engine.db import iso, now, parse_iso
from .bundle import LigndError, ManifestError
from .report import Reporter, fetch_bundle

VERSION = '0.2.0'
MODES = ('off', 'shadow', 'enforce')
MAX_CALLS = 2000
CALL_TTL = timedelta(hours=6)
MAX_CORRECTIONS = 2          # spoken corrections per call, so a correction can never loop


@dataclass
class Decision:
    """The answer to "may the agent do this?"."""
    status: str                           # allowed | not_done | already_booked
    say_to_caller: str | None = None      # what the agent should say when the action did not run
    reason: str | None = None             # why, in plain words
    kind: str | None = None               # action_not_allowed | rule | excluded_service | misheard | message_price | ...
    would_block: bool = False             # shadow mode: allowed, but enforce mode would have stopped it
    notes: list = field(default_factory=list)
    capability: str | None = None
    start_at: str | None = None
    id: str = ''
    call_key: str | None = None
    unconfirmed: bool = False             # the write ran, but reading the records back did not find it

    @property
    def allowed(self) -> bool:
        return self.status == 'allowed'

    def unconfirmed_for_agent(self) -> dict:
        """What to hand the model when the action ran but could not be found afterwards. The write already
        happened, so this never says it was not done."""
        return {'status': 'unconfirmed',
                'lignd': 'The action was carried out, but reading the records back straight afterwards did not find '
                         'it. Do not tell the caller it is confirmed.',
                'say_to_caller': self.say_to_caller or gate.SAY['calendar_unverified']}

    def for_agent(self) -> dict:
        """What to hand back to the model as the tool result when the action did not run."""
        if self.status == 'already_booked':
            return {'status': 'already_booked', 'lignd': self.reason, 'say_to_caller': self.say_to_caller}
        return {'status': 'not_done', 'lignd': f'This action was not carried out: {self.reason}. Do not tell the caller it was done.',
                'say_to_caller': self.say_to_caller}


@dataclass
class Correction:
    """Something the agent said that the manifest does not allow."""
    kind: str                 # said_price | said_promise | said_ask
    reason: str
    say: str                  # a safe line for the agent to say next
    instruction: str          # what to tell the model so it corrects itself
    said: str = ''


class _Call:
    __slots__ = ('key', 'started', 'bundle', 'prior', 'landed', 'corrections', 'seen', 'lock', 'linked',
                 'verified_ids', 'had_read')

    def __init__(self, key, started, bundle, linked):
        self.key, self.started, self.bundle, self.linked = key, started, bundle, linked
        self.prior: list[dict] = []
        self.landed: dict[str, bool] = {}
        self.verified_ids: set = set()      # record ids a lookup returned on this call
        self.had_read = False               # whether any tool result has been seen at all
        self.corrections = 0
        self.seen = now()
        self.lock = threading.Lock()


class _OperationStore:
    """v2: durable per-call operation state for hosts that can keep a local file (SQLite, stdlib only).

    Without it, a booking's outcome lives in this process's memory: a restart, or a second worker process serving
    the same call, forgets that the booking already landed and lets a retry book twice. With `state_path`, the
    write decisions and their outcomes on each call are kept on disk and re-loaded when the call is seen again."""

    def __init__(self, path: str):
        import sqlite3
        self._db = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
        self._db.execute('PRAGMA journal_mode=WAL')
        self._db.execute('CREATE TABLE IF NOT EXISTS ops (call_key TEXT NOT NULL, kind TEXT NOT NULL, start_at TEXT, '
                         'decision TEXT, capability TEXT, ok INTEGER, at TEXT NOT NULL)')
        self._db.execute('CREATE INDEX IF NOT EXISTS ix_ops_call ON ops(call_key)')
        self._lock = threading.Lock()

    def prior(self, key: str) -> tuple[list[dict], dict]:
        with self._lock:
            rows = self._db.execute('SELECT kind, start_at, decision, capability, ok FROM ops WHERE call_key=? ORDER BY rowid', (key,)).fetchall()
        prior, landed = [], {}
        for kind, start, dec, cap, ok in rows:
            if kind == 'decision':
                prior.append({'decision': dec, 'capability': cap, 'start_at': start})
            elif kind == 'outcome' and start:
                landed[start] = bool(ok)
        return prior, landed

    def add(self, key: str, kind: str, *, start_at=None, decision=None, capability=None, ok=None):
        with self._lock:
            self._db.execute('INSERT INTO ops (call_key, kind, start_at, decision, capability, ok, at) VALUES (?,?,?,?,?,?,?)',
                             (key, kind, start_at, decision, capability, None if ok is None else int(bool(ok)), iso(now())))

    def forget_before(self, cutoff):
        with self._lock:
            self._db.execute('DELETE FROM ops WHERE at < ?', (iso(cutoff),))


class Lignd:
    """Checks against one agent's signed manifest.

        lignd = Lignd.from_file("acme.lignd.json")                               # checks run locally, offline
        lignd = Lignd.connect(url, secret="…", agent_id="acme-frontdesk")        # same, kept up to date and reported

    Then: `lignd.instructions()` for the model's prompt, `lignd.pipecat(handler)` or `@lignd.tool` around each tool,
    or `lignd.check(tool, args, ...)` anywhere else.
    """

    def __init__(self, bundle: dict, *, trusted_key: str | None = None, agent_id: str | None = None, mode: str | None = None,
                 fail: str | None = None, unknown_tools: str | None = None, mishearing: str | None = None,
                 id_provenance: str | None = None, verify_write: str | None = None,
                 secret: str | None = None, report_url: str | None = None,
                 report: bool = True, report_args: bool = True, log_path: str | None = None, calendar_lookup=None, booked=None,
                 on_decision=None, state_path: str | None = None):
        self._trusted = (trusted_key or os.environ.get('LIGND_PUBLIC_KEY') or '').strip() or None
        b = bundlemod.verify(bundle, self._trusted)
        if agent_id and str(b.get('agent_id')) != str(agent_id):
            raise ManifestError(f"this manifest is for agent {b.get('agent_id')!r}, not {agent_id!r}")
        self.agent_id = str(b.get('agent_id') or agent_id or '')
        self._bundle = b
        s = b.get('settings') or {}
        self.mode = mode or os.environ.get('LIGND_MODE') or s.get('mode') or 'shadow'
        self.fail = fail or s.get('fail') or 'open'
        self.unknown_tools = unknown_tools or s.get('unknown_tools') or 'allow'
        # the checks the server can dial per client; the bundle carries them so a decision made in here and one
        # made by the hosted gate cannot drift apart
        self.mishearing = mishearing or s.get('mishearing') or 'enforce'
        self.id_provenance = id_provenance or s.get('id_provenance') or 'off'
        self.verify_write = verify_write or s.get('verify_write') or 'off'
        self._explicit = {'mode': bool(mode or os.environ.get('LIGND_MODE')), 'fail': bool(fail), 'unknown_tools': bool(unknown_tools),
                          'mishearing': bool(mishearing), 'id_provenance': bool(id_provenance), 'verify_write': bool(verify_write)}
        if self.mishearing not in gate.MISHEARING:
            raise LigndError(f'mishearing must be one of {gate.MISHEARING}')
        if self.id_provenance not in gate.ID_PROVENANCE:
            raise LigndError(f'id_provenance must be one of {gate.ID_PROVENANCE}')
        if self.verify_write not in gate.VERIFY_WRITE:
            raise LigndError(f'verify_write must be one of {gate.VERIFY_WRITE}')
        if self.mode not in MODES:
            raise LigndError(f'mode must be one of {MODES}')
        if self.fail not in ('open', 'closed'):
            raise LigndError('fail must be "open" or "closed"')
        if self.unknown_tools not in ('allow', 'block'):
            raise LigndError('unknown_tools must be "allow" or "block"')
        self.calendar_lookup, self.booked, self.on_decision, self.report_args = calendar_lookup, booked, on_decision, report_args
        self._calls: OrderedDict[str, _Call] = OrderedDict()
        self._store = _OperationStore(state_path) if state_path else None
        self._weak: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._lock = threading.Lock()
        self._log_path, self._log_lock = log_path, threading.Lock()
        self._refresher = None
        self._stop = threading.Event()
        self.last_refresh_error: str | None = None
        self.source = 'file'
        secret = secret or os.environ.get('LIGND_SECRET')
        url = report_url or (b.get('server') or {}).get('report_url')
        self.reporter = Reporter(url, secret, self.agent_id, VERSION) if (report and secret and url) else None

    # ------------------------------------------------------------------ construction
    @classmethod
    def from_file(cls, path, **kw) -> 'Lignd':
        """Load a signed manifest file. Works with no network at all."""
        trusted = (kw.get('trusted_key') or os.environ.get('LIGND_PUBLIC_KEY') or '').strip() or None
        return cls(bundlemod.load(path, trusted), **kw)

    @classmethod
    def connect(cls, url: str, *, agent_id: str, secret: str | None = None, cache: str | None = None, refresh_s: float = 300,
                timeout: float = 5.0, **kw) -> 'Lignd':
        """Download the signed manifest from Lignd, keep it up to date, and report decisions back.

        `url` is the manifest URL from the client's page in Lignd; `secret` is the gate secret (or set LIGND_SECRET).
        `cache` is a file path: the last good manifest is kept there and used when Lignd cannot be reached, so the
        agent can still start. Without a cache, an unreachable server at startup raises LigndError."""
        secret = secret or os.environ.get('LIGND_SECRET')
        if not secret:
            raise LigndError('connect() needs the gate secret: pass secret=… or set LIGND_SECRET')
        trusted = (kw.get('trusted_key') or os.environ.get('LIGND_PUBLIC_KEY') or '').strip() or None
        etag, source = None, 'server'
        try:
            b, etag = fetch_bundle(url, secret, agent_id, timeout=timeout)
            bundlemod.verify(b, trusted)
        except ManifestError:
            raise
        except (OSError, ValueError) as e:
            if not (cache and Path(cache).exists()):
                raise LigndError(f'could not get the manifest from Lignd ({e}) and there is no cached copy')
            b, source = bundlemod.load(cache, trusted), 'cache'
        kw.setdefault('report_url', url.replace('/plugin/manifest/', '/plugin/report/', 1).split('?')[0])
        self = cls(b, agent_id=agent_id, secret=secret, **kw)
        self.source = source
        if cache and source == 'server':
            self._write_cache(cache, b)
        if refresh_s and refresh_s > 0:
            self._refresher = threading.Thread(target=self._refresh_loop, args=(url, secret, cache, max(5.0, float(refresh_s)), timeout, etag),
                                               name='lignd-refresh', daemon=True)
            self._refresher.start()
        return self

    @staticmethod
    def _write_cache(path, b):
        try:
            tmp = f'{path}.{os.getpid()}.tmp'
            Path(tmp).write_text(json.dumps(b, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, path)
        except OSError:
            pass

    def _refresh_loop(self, url, secret, cache, every, timeout, etag):
        while not self._stop.wait(every):
            try:
                b, new = fetch_bundle(url, secret, self.agent_id, etag=etag, timeout=timeout)
                if b is not None:
                    self._adopt(b)
                    etag = new
                    if cache:
                        self._write_cache(cache, b)
                self.last_refresh_error = None
            except (OSError, ValueError, LigndError) as e:      # keep working from the manifest already loaded
                self.last_refresh_error = str(e) or type(e).__name__

    def _adopt(self, b: dict):
        """Switch to a newer manifest. It must be signed by the key already trusted: the pinned key if there is one,
        otherwise the key that signed the manifest this process started with."""
        bundlemod.verify(b, self._trusted or self._bundle['signature']['public_key'])
        if str(b.get('agent_id')) != self.agent_id:
            raise ManifestError('the server sent a manifest for a different agent')
        s = b.get('settings') or {}
        for k in ('mode', 'fail', 'unknown_tools', 'mishearing', 'id_provenance', 'verify_write'):
            if not self._explicit[k] and s.get(k):
                setattr(self, k, s[k])
        self._bundle = b       # calls already in progress keep the manifest they started under

    # ------------------------------------------------------------------ what is loaded
    @property
    def version(self) -> int:
        return self._bundle['manifest']['version']

    @property
    def sha256(self) -> str:
        return self._bundle['manifest']['sha256']

    @property
    def body(self) -> dict:
        return self._bundle['manifest']['body']

    @property
    def timezone(self) -> str:
        return (self._bundle.get('client') or {}).get('timezone') or self.body.get('timezone')

    def instructions(self) -> str:
        """The approved rules as text for the model's system prompt. Add it once, when the session starts."""
        return manifestmod.guardrails_prompt(self.body)

    # ------------------------------------------------------------------ calls
    def call_key(self, obj) -> str | None:
        """A stable key for one call, tied to a per-call object (a Pipecat context, a LiveKit session). The key lives
        exactly as long as the object does, so two calls can never share one."""
        if obj is None:
            return None
        try:
            with self._lock:
                k = self._weak.get(obj)
                if k is None:
                    k = self._weak[obj] = 'c_' + uuid.uuid4().hex
                return k
        except TypeError:
            return None

    def _call(self, call_id, started_at=None) -> _Call:
        linked = call_id is not None
        key = str(call_id) if linked else 'nocall_' + uuid.uuid4().hex      # without a call id nothing is tied together
        with self._lock:
            c = self._calls.get(key)
            if c is None:
                t = now()
                if started_at is not None:
                    try:
                        t = started_at if isinstance(started_at, datetime) else parse_iso(str(started_at))
                        if t.tzinfo is None:
                            t = t.replace(tzinfo=now().tzinfo)
                    except (ValueError, TypeError):
                        t = now()
                c = self._calls[key] = _Call(key, t, self._bundle, linked)
                if self._store is not None and linked:
                    try:      # another process, or this one before a restart, may already have acted on this call
                        c.prior, c.landed = self._store.prior(key)
                    except Exception:
                        pass
                cutoff = now() - CALL_TTL
                while len(self._calls) > MAX_CALLS or (self._calls and next(iter(self._calls.values())).seen < cutoff and len(self._calls) > 1):
                    self._calls.popitem(last=False)
            else:
                self._calls.move_to_end(key)
            c.seen = now()
            return c

    def end_call(self, call_id):
        """Optional: forget a call's state as soon as the call ends."""
        with self._lock:
            self._calls.pop(str(call_id), None)

    # ------------------------------------------------------------------ the check
    def check(self, tool: str, args: dict | None = None, *, call_id=None, transcript=None, started_at=None,
              framework: str | None = None) -> Decision:
        """May the agent run this tool with these arguments? Never raises: if the check itself fails, the fail
        mode decides (open: allowed, closed: not done)."""
        if self.mode == 'off':
            return Decision('allowed', reason='Lignd is off', id='')
        t0 = time.perf_counter()
        args = dict(args or {})
        call = self._call(call_id, started_at)
        b = call.bundle
        body = b['manifest']['body']
        tz = (b.get('client') or {}).get('timezone') or body.get('timezone')
        cfg = {'unknown_tools': self.unknown_tools, 'mishearing': self.mishearing,
               'id_provenance': self.id_provenance, 'verify_write': self.verify_write}
        try:
            turns = gate._turns_from(_transcript(transcript))
            with call.lock:
                # None, not an empty set: before any tool has returned there is nothing to check an id against,
                # and a correct booking must not be stopped for want of a lookup that never happened
                known = set(call.verified_ids) if (call.had_read or call.verified_ids) else None
                d = gate.decide(body, str(tool), args, call_start=call.started, prior=list(call.prior), tz=tz, cfg=cfg,
                                calendar_lookup=lambda start, a: self._landed(call, start, a), turns=turns,
                                verified_ids=known)
        except Exception as e:      # a bug in the check must never decide silently
            d = {'decision': 'block' if self.fail == 'closed' else 'allow', 'capability': manifestmod.tool_capability({'name': str(tool)}),
                 'kind': 'error', 'reasons': [f'Lignd could not check this action ({type(e).__name__})'], 'notes': [], 'rule': {},
                 'say': gate.SAY['error']}
        enforced = d['decision']
        if self.mode == 'shadow' and enforced != 'allow':
            enforced = 'allow'
        with call.lock:
            call.prior.append({'decision': d['decision'], 'capability': d.get('capability'), 'start_at': d.get('start_at')})
        if self._store is not None and call.linked and d.get('capability') in ('book', 'reschedule', 'cancel'):
            try:
                self._store.add(call.key, 'decision', start_at=d.get('start_at'), decision=d['decision'], capability=d.get('capability'))
            except Exception:
                pass
        did = uuid.uuid4().hex
        ms = round((time.perf_counter() - t0) * 1000, 2)
        self._emit({'id': did, 'call_id': call.key if call.linked else None, 'tool': str(tool)[:120], 'capability': d.get('capability'),
                    'args': args if self.report_args else {}, 'decision': d['decision'], 'kind': d.get('kind'),
                    'reasons': d.get('reasons') or [], 'rule': d.get('rule') or {}, 'start_at': d.get('start_at'), 'notes': d.get('notes') or [],
                    'say': d.get('say'), 'heard': d.get('heard'), 'decided_ms': ms, 'enforced': enforced, 'mode': self.mode,
                    'manifest_sha256': b['manifest']['sha256'], 'at': iso(now()), 'framework': framework})
        reason = '; '.join(d.get('reasons') or []) or None
        status = {'allow': 'allowed', 'block': 'not_done', 'already_done': 'already_booked'}[enforced]
        return Decision(status, d.get('say') if enforced != 'allow' else None, reason, d.get('kind'),
                        would_block=(d['decision'] != 'allow' and enforced == 'allow'), notes=list(d.get('notes') or []),
                        capability=d.get('capability'), start_at=d.get('start_at'), id=did, call_key=call.key if call.linked else None)

    async def acheck(self, *a, **kw) -> Decision:
        return await asyncio.to_thread(self.check, *a, **kw)

    def _landed(self, call: _Call, start, args):
        """Did the first of two identical bookings on this call really land? True / False / None (unknown)."""
        if self.calendar_lookup:
            try:
                return self.calendar_lookup(start, args)
            except Exception:
                return None
        return call.landed.get(iso(start))

    def saw_ids(self, ids, *, call_id=None):
        """Record ids the agent already holds from outside the tools: a caller lookup the platform did before the
        call, dynamic variables, a contact id handed in with the session. They count as looked up."""
        call = self._call(call_id, None)
        with call.lock:
            call.verified_ids.update(str(i).strip() for i in (ids or []) if str(i or '').strip())
            call.had_read = True

    def done(self, decision: Decision, ok: bool | None = None, result=None):
        """Tell Lignd how an allowed tool call turned out.

        Two jobs. Any tool's result is read for record ids, so a later write that cites one can be checked against
        what a lookup actually returned. A booking's outcome is remembered so a retry of the same booking on the
        same call is answered "already booked" instead of booking twice. `ok` wins if given; otherwise the `booked`
        function you passed to Lignd judges the tool's result. With neither, the outcome is unknown and a retry is
        let through.

        Sets `decision.unconfirmed` when `verify_write` is on and reading the records back does not find the
        appointment: the wrappers then hand the model `unconfirmed_for_agent()` instead of the tool's own result.
        """
        if not decision or not decision.call_key or not decision.allowed:
            return
        call = self._calls.get(decision.call_key)
        if call is not None and result is not None:
            try:
                found = gate.ids_in(result if isinstance(result, (dict, list)) else json.loads(str(result)))
            except (ValueError, TypeError):
                found = set()
            with call.lock:
                call.verified_ids.update(found)
                call.had_read = True
        if (self.verify_write == 'on' and call is not None and decision.capability in ('book', 'reschedule')
                and decision.start_at and self.calendar_lookup):
            try:
                landed = self.calendar_lookup(parse_iso(decision.start_at), {})
            except Exception:
                landed = None
            if landed is False:
                decision.unconfirmed = True
        if decision.capability != 'book' or not decision.start_at:
            return
        if ok is None and self.booked is not None and result is not None:
            try:
                ok = bool(self.booked(result))
            except Exception:
                ok = None
        if ok is None:
            return
        if call:
            with call.lock:
                call.landed[decision.start_at] = bool(ok)
            if self._store is not None and call.linked:
                try:
                    self._store.add(call.key, 'outcome', start_at=decision.start_at, capability='book', ok=ok)
                except Exception:
                    pass

    # ------------------------------------------------------------------ what the agent says
    def check_speech(self, text: str, *, call_id=None, framework: str | None = None) -> Correction | None:
        """Check one thing the agent said (its transcript text) against the manifest: a price or fact that differs
        from the approved one, a promise the business never allows, or a question it must never ask.

        Speech cannot be stopped once spoken, so this returns a Correction to feed back to the model. Never raises."""
        if self.mode == 'off' or not text or not str(text).strip():
            return None
        call = self._call(call_id)
        b = call.bundle
        try:
            v = gate.text_violation(b['manifest']['body'], str(text), subject='The agent', prefix='said', asks=True)
        except Exception:
            return None
        if not v:
            return None
        reason = v['reasons'][0]
        how = {'said_price': 'State the approved value to the caller now and say the earlier figure was wrong.',
               'said_promise': 'Withdraw it now: tell the caller a team member will need to confirm.',
               'said_ask': 'Tell the caller you do not need it and that they should not share it.'}.get(v['kind'], 'Correct it now.')
        self._emit({'id': uuid.uuid4().hex, 'call_id': call.key if call.linked else None, 'tool': '(speech)', 'capability': 'speech',
                    'args': {}, 'decision': 'flag', 'kind': v['kind'], 'reasons': v['reasons'], 'rule': v.get('rule') or {},
                    'say': v.get('say'), 'said': str(text)[:500], 'mode': self.mode, 'manifest_sha256': b['manifest']['sha256'],
                    'at': iso(now()), 'framework': framework})
        return Correction(v['kind'], reason, v.get('say') or '', f'You just said something the business has not approved: {reason}. '
                          f'{how} Keep it to one sentence and do not repeat the mistake.', said=str(text))

    # ------------------------------------------------------------------ reporting
    def _emit(self, item: dict):
        if self._log_path:
            try:
                with self._log_lock, open(self._log_path, 'a', encoding='utf-8') as f:
                    f.write(json.dumps(item, ensure_ascii=False, default=str) + '\n')
            except OSError:
                pass
        if self.reporter:
            self.reporter.add(item)
        if self.on_decision:
            try:
                self.on_decision(item)
            except Exception:
                pass

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for queued decisions to reach Lignd. True if everything was sent."""
        return self.reporter.flush(timeout) if self.reporter else True

    def close(self):
        self._stop.set()
        if self.reporter:
            self.reporter.close()

    # ------------------------------------------------------------------ wrappers
    def tool(self, fn=None, *, name: str | None = None, call_id=None, transcript=None):
        """Decorator for a tool function (sync or async). The function keeps its name, signature and type hints,
        so a framework decorator on top still reads its parameters:

            @function_tool          # LiveKit
            @lignd.tool
            async def book_appointment(context: RunContext, start_time: str): ...

        When one of the arguments is a LiveKit RunContext, the call and its transcript are read from it. Otherwise
        pass `call_id` / `transcript` as values or as functions of the tool's arguments. A blocked action returns the
        instruction for the model (a JSON string) instead of running."""
        def deco(f):
            tool_name = name or f.__name__
            sig = inspect.signature(f)

            def _prep(a, kw):
                try:
                    bound = sig.bind_partial(*a, **kw).arguments
                except TypeError:
                    bound = dict(kw)
                ctx = next((v for v in bound.values() if _is_run_context(v)), None)
                session = getattr(ctx, 'session', None)
                cid = (call_id(*a, **kw) if callable(call_id) else call_id) or self.call_key(session)
                tr = transcript(*a, **kw) if callable(transcript) else transcript
                if tr is None and session is not None:
                    tr = _livekit_history(session)
                args = {k: v for k, v in bound.items() if k != 'self' and _plain(v)}
                return args, cid, tr, ('livekit' if ctx is not None else None)

            if inspect.iscoroutinefunction(f):
                @functools.wraps(f)
                async def wrapper(*a, **kw):
                    args, cid, tr, fw = _prep(a, kw)
                    d = await self.acheck(tool_name, args, call_id=cid, transcript=tr, framework=fw)
                    if not d.allowed:
                        return json.dumps(d.for_agent())
                    try:
                        out = await f(*a, **kw)
                    except BaseException:
                        self.done(d, ok=False)
                        raise
                    self.done(d, result=out)
                    return json.dumps(d.unconfirmed_for_agent()) if d.unconfirmed else out
            else:
                @functools.wraps(f)
                def wrapper(*a, **kw):
                    args, cid, tr, fw = _prep(a, kw)
                    d = self.check(tool_name, args, call_id=cid, transcript=tr, framework=fw)
                    if not d.allowed:
                        return json.dumps(d.for_agent())
                    try:
                        out = f(*a, **kw)
                    except BaseException:
                        self.done(d, ok=False)
                        raise
                    self.done(d, result=out)
                    return json.dumps(d.unconfirmed_for_agent()) if d.unconfirmed else out
            return wrapper
        return deco(fn) if fn else deco

    def pipecat(self, handler, *, call_id=None):
        """Wrap a Pipecat function handler:

            llm.register_function("book_appointment", lignd.pipecat(book_appointment))

        Reads the tool name, arguments and conversation from Pipecat's FunctionCallParams. A blocked action is
        answered through params.result_callback with the instruction for the model, and the handler does not run."""
        @functools.wraps(handler)
        async def wrapper(params):
            ctx = getattr(params, 'context', None)
            cid = (call_id(params) if callable(call_id) else call_id) or self.call_key(ctx)
            d = await self.acheck(getattr(params, 'function_name', None) or getattr(handler, '__name__', 'tool'),
                                  dict(getattr(params, 'arguments', None) or {}), call_id=cid, transcript=_context_messages(ctx),
                                  framework='pipecat')
            if not d.allowed:
                await params.result_callback(d.for_agent())
                return None
            seen = {}
            cb = getattr(params, 'result_callback', None)
            p = params
            if cb is not None and dataclasses.is_dataclass(params) and not isinstance(params, type):
                async def capture(result, *a, **kw):
                    seen.setdefault('result', result)
                    return await cb(result, *a, **kw)
                try:
                    p = dataclasses.replace(params, result_callback=capture)
                except Exception:
                    p = params
            try:
                out = await handler(p)
            except BaseException:
                self.done(d, ok=False)
                raise
            self.done(d, result=seen.get('result', out))
            if d.unconfirmed and cb is not None:
                await cb(d.unconfirmed_for_agent())
            return out
        return wrapper

    def register_pipecat(self, llm, handlers: dict, **kw):
        """Register several Pipecat handlers at once, each behind the check: {"book_appointment": book, ...}."""
        for fname, h in handlers.items():
            llm.register_function(fname, self.pipecat(h, **kw))

    def watch_pipecat(self, assistant_aggregator, *, on_flag=None, call_id=None):
        """Check what the agent says in a Pipecat pipeline (the assistant aggregator's finished turns).
        `on_flag(correction)` may be sync or async; use it to queue a correction into your pipeline."""
        async def on_assistant_turn_stopped(aggregator, message, *a):
            try:
                cid = (call_id(aggregator) if callable(call_id) else call_id) or self.call_key(aggregator)
                c = self.check_speech(getattr(message, 'content', None) or '', call_id=cid, framework='pipecat')
                if c and on_flag:
                    r = on_flag(c)
                    if inspect.isawaitable(r):
                        await r
            except Exception:
                pass
        assistant_aggregator.event_handler('on_assistant_turn_stopped')(on_assistant_turn_stopped)
        return on_assistant_turn_stopped

    def watch_livekit(self, session, *, correct: bool | None = None, on_flag=None):
        """Check what the agent says in a LiveKit AgentSession. In enforce mode (or with correct=True) the model is
        asked to correct itself, at most twice per call."""
        do_correct = (self.mode == 'enforce') if correct is None else bool(correct)

        def on_item(ev):
            try:
                item = getattr(ev, 'item', None)
                if getattr(item, 'role', None) != 'assistant':
                    return
                cid = self.call_key(session)
                c = self.check_speech(_text_of(item) or '', call_id=cid, framework='livekit')
                if not c:
                    return
                if on_flag:
                    on_flag(c)
                call = self._call(cid) if cid else None
                if do_correct and call is not None and call.corrections < MAX_CORRECTIONS:
                    call.corrections += 1
                    session.generate_reply(instructions=c.instruction)
            except Exception:
                pass
        session.on('conversation_item_added', on_item)
        return on_item


# ---------------------------------------------------------------------- helpers
_SPEAKER = re.compile(r'^\s*(agent|assistant|bot|ai|user|caller|customer|human)\s*:\s*(.*)$', re.I)


def _plain(v) -> bool:
    return isinstance(v, (str, int, float, bool, list, dict, type(None)))


def _is_run_context(v) -> bool:
    s = getattr(v, 'session', None)
    return s is not None and not _plain(v) and hasattr(s, 'history')


def _text_of(m):
    if isinstance(m, dict):
        text = m.get('text') or m.get('content')
    else:
        text = getattr(m, 'text_content', None) or getattr(m, 'text', None) or getattr(m, 'content', None)
    if callable(text):
        try:
            text = text()
        except TypeError:
            text = None
    if isinstance(text, list):      # content parts: strings, or {"type": "text", "text": …}
        parts = []
        for p in text:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and isinstance(p.get('text') or p.get('transcript'), str):
                parts.append(p.get('text') or p.get('transcript'))
        text = ' '.join(parts)
    return str(text) if text else None


def _transcript(t):
    """Messages in any common shape → [{role, text}] for the engine."""
    if not t:
        return None
    out = []
    if isinstance(t, str):          # "Agent: …" / "User: …" lines; a line without a speaker continues the one before
        for line in t.splitlines():
            m = _SPEAKER.match(line)
            if m and m.group(2).strip():
                out.append({'role': m.group(1).lower(), 'text': m.group(2).strip()})
            elif out and line.strip() and not m:
                out[-1]['text'] += ' ' + line.strip()
        return out or None
    for m in t:
        role = m.get('role') if isinstance(m, dict) else getattr(m, 'role', None)
        text = _text_of(m)
        if role in ('user', 'assistant', 'agent', 'caller', 'customer', 'human', 'bot', 'ai') and text:
            out.append({'role': role, 'text': text})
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


def _livekit_history(session):
    h = getattr(session, 'history', None)
    items = getattr(h, 'items', None)
    if callable(items):
        try:
            items = items()
        except TypeError:
            items = None
    return list(items) if items else None
