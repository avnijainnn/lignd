"""HTTP layer (Starlette). Server-rendered screens + JSON API + Retell webhook.

Security basics: session auth with scrypt passwords, CSRF token on every form,
tenant isolation (every query is scoped to the session's agency), signed Retell
webhooks verified on the raw body, secrets encrypted at rest, no write paths to
customer systems.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import accounts, assurance, autodraft, binding, cases, checks, config, crypto, dashboards, gate, manifest, pipeline, providers, reports, routes, sweep, trials, verify, worker
from .providers import connections as pconn
from . import plugin as pluginmod
from .db import dumps, get_db, iso, loads, now, parse_iso
from .integrations import retell
from .integrations.highlevel import CRMError, crm_for
from .integrations import vapi
from .integrations import records as record_systems

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / 'templates'))


# ------------------------------------------------------------------ filters
def ago(s):
    if not s:
        return '—'
    dt = parse_iso(s) if isinstance(s, str) else s
    d = now() - dt
    secs = d.total_seconds()
    fut = secs < 0
    secs = abs(secs)
    if secs < 60:
        txt = 'just now' if not fut else 'in under a minute'
        return txt
    for unit, n in (('d', 86400), ('h', 3600), ('m', 60)):
        if secs >= n:
            v = int(secs // n)
            return f'in {v}{unit}' if fut else f'{v}{unit} ago'


def localtime(s, tz='UTC', fmt='%a %d %b, %-I:%M %p'):
    if not s:
        return '—'
    dt = (parse_iso(s) if isinstance(s, str) else s).astimezone(ZoneInfo(tz or 'UTC'))
    # '%-I' style (no leading zero) is a glibc extension: Windows and the browser build don't have it
    for code, val in (('%-I', dt.hour % 12 or 12), ('%-d', dt.day), ('%-H', dt.hour), ('%-m', dt.month), ('%-M', dt.minute)):
        fmt = fmt.replace(code, str(val))
    return dt.strftime(fmt)


def short(h, n=10):
    return (h or '')[:n]


templates.env.filters.update(ago=ago, localtime=localtime, short=short, j=lambda s, d=None: loads(s, d) if isinstance(s, str) else (s or d),
                             title=lambda t: checks.TITLES.get(t, (t or '').replace('_', ' ').capitalize()),
                             pct=reports.pct, tool_lines=manifest.tools_to_lines, reply_lines=manifest.replies_to_lines,
                             tojson_pretty=lambda v: json.dumps(v, indent=2, ensure_ascii=False))
def pill(s, label=None):
    from markupsafe import Markup, escape
    s = s or 'unknown'
    return Markup(f'<span class="pill s-{escape(s)}">{escape(label or str(s).replace("_", " "))}</span>')


def problem_tag(t):
    from markupsafe import Markup
    p = checks.PROBLEM.get(t)
    if not p:
        return ''
    label = {'semantic': 'What was said', 'outcome': 'What happened', 'execution': 'How it ran', 'deployment': 'Agent setup'}[p]
    return Markup(f'<span class="ptag p-{p}">{label}</span>')


def stage_strip(st):
    from markupsafe import Markup, escape
    if not st or not st.get('list'):
        return ''
    return Markup('<ol class="stages">' + ''.join(f'<li class="{escape(x["state"])}" title="{escape(x.get("note") or "")}">{escape(x["name"])}</li>'
                                                  for x in st['list']) + '</ol>')


def stage_card(st):
    from markupsafe import Markup, escape
    from .evidence import LABEL
    if not st or not st.get('list'):
        return ''
    rows = ''.join(f'<li class="{escape(x["state"])}"><span><b>{escape(x["name"])}</b><em>{LABEL.get(x["state"], x["state"])}</em>'
                   + (f'<small>{escape(x["note"])}</small>' if x.get('note') else '') + '</span></li>' for x in st['list'])
    ign = ''.join(f'<p><span class="mono">{escape(i.get("id") or "")}</span> “{escape(i.get("label") or "")}”: {escape(i.get("why") or "")}</p>' for i in st.get('ignored') or [])
    return Markup('<div class="card" style="margin-top:16px"><div class="row between"><h3>Completion stages</h3><span class="muted" style="font-size:13px">'
                  'Each stage needs its own evidence. A ticked box doesn’t count for the stages after it.</span></div>'
                  f'<ol class="stages big">{rows}</ol>' + (f'<div class="ignored"><b>Also in the CRM, not counted</b>{ign}</div>' if ign else '') + '</div>')


templates.env.globals.update(problem_tag=problem_tag, stage_strip=stage_strip, stage_card=stage_card, RECORD_TYPES=checks.RECORD_TYPES, pill=pill, ASK_CLASSES=manifest.ASK_CLASSES, PROMISE_CLASSES=manifest.PROMISE_CLASSES,
                             DELIVERABLE_TYPES=manifest.DELIVERABLE_TYPES, ACTIONS=manifest.ACTIONS, DAYS=manifest.DAYS,
                             BLOCK_REASONS=manifest.BLOCK_REASONS,
                             DEMO_MODE=config.DEMO_MODE)


# --------------------------------------------------------------- auth/csrf
def user(request: Request):
    uid = request.session.get('uid')
    if not uid:
        return None
    db = get_db()
    u = db.one('SELECT u.*, a.name AS agency_name, a.slug AS agency_slug, a.is_sandbox FROM users u JOIN agencies a ON a.id=u.agency_id WHERE u.id=?', uid)
    return u if u and request.session.get('session_version', 0) == u['session_version'] else None


def sign_in(request, u):
    request.session.clear()
    request.session.update(uid=u['id'], session_version=u['session_version'])


def need(request: Request, role='viewer'):
    u = user(request)
    if not u:
        from urllib.parse import quote
        target = request.url.path + ('?' + request.url.query if request.url.query else '')
        raise HTTPException(303, headers={'Location': '/login?next=' + quote(target, safe='/')})
    order = {'viewer': 0, 'operator': 1, 'owner': 2}
    if order[u['role']] < order[role]:
        raise HTTPException(403, 'Your role cannot do this')
    return u


def csrf_token(request: Request) -> str:
    t = request.session.get('csrf')
    if not t:
        t = request.session['csrf'] = secrets.token_urlsafe(24)
    return t


async def form(request: Request) -> dict:
    f = await request.form()
    data = {k: f.getlist(k) if len(f.getlist(k)) > 1 else f.get(k) for k in f.keys()}
    tok = data.pop('csrf', '')
    if not tok or not hmac.compare_digest(str(tok), request.session.get('csrf', '')):
        raise HTTPException(403, 'Form expired. Reload the page and try again.')
    return data


def render(request: Request, name: str, ctx: dict | None = None, status=200):
    ctx = dict(ctx or {})
    u = ctx.get('u') or user(request)
    plan = None
    if u:
        from . import billing
        plan = billing.status(get_db(), get_db().one('SELECT * FROM agencies WHERE id=?', u['agency_id']))
    ctx.update(request=request, u=u, csrf=csrf_token(request), flash=request.session.pop('flash', None),
               staff=dashboards.is_staff(u), plan=plan,
               nav_counts=_nav_counts(u) if u else {})
    return templates.TemplateResponse(request, name, ctx, status_code=status)


def flash(request, msg, kind='ok'):
    request.session['flash'] = {'msg': msg, 'kind': kind}


def back(url):
    return RedirectResponse(url, status_code=303)


def _nav_counts(u):
    db = get_db()
    return {'inbox': db.val("""SELECT COUNT(*) FROM findings f JOIN calls c ON c.id=f.call_id
                              LEFT JOIN cases k ON k.finding_id=f.id
                              WHERE f.agency_id=? AND c.source<>'trial' AND (
                                (f.type NOT IN ('booking','message_promised','callback_promised','contact_update') AND (f.state='open' OR (f.state='confirmed' AND k.status IN ('open','retesting')))) OR
                                (f.type IN ('booking','message_promised','callback_promised','contact_update') AND k.status IN ('open','fixed_awaiting_contact')))""", u['agency_id']) or 0}


def owned(table: str, id_: int, u) -> dict:
    row = get_db().one(f'SELECT * FROM {table} WHERE id=? AND agency_id=?', id_, u['agency_id'])
    if not row:
        raise HTTPException(404)
    return row


# ------------------------------------------------------------------- pages
async def login(request: Request):
    if request.method == 'POST':
        f = await form(request)
        u = accounts.authenticate(get_db(), f.get('email'), f.get('password'))
        if not u:
            return render(request, 'login.html', {'error': 'Email or password is wrong', 'email': f.get('email')}, 401)
        sign_in(request, u)
        nxt = request.query_params.get('next', '/')
        return back(nxt if nxt.startswith('/') and not nxt.startswith('//') else '/')
    return render(request, 'login.html', {'demo': config.DEMO_MODE})


async def signup(request: Request):
    if request.method == 'POST':
        f = await form(request)
        try:
            aid = accounts.create_agency(get_db(), f.get('agency') or '', f.get('email') or '', f.get('name') or '', f.get('password') or '')
        except accounts.AccountError as e:
            return render(request, 'signup.html', {'error': str(e), 'f': f}, 400)
        u = get_db().one('SELECT * FROM users WHERE agency_id=?', aid)
        sign_in(request, u)
        from .selfserve import send_welcome
        send_welcome(get_db(), aid, u)
        flash(request, 'Your free trial has started. Pick your voice platform to connect it.')
        return back('/setup')
    return render(request, 'signup.html', {'f': {}})


async def logout(request: Request):
    await form(request)
    request.session.clear()
    return back('/login')


async def demo_login(request: Request):
    if not config.DEMO_MODE:
        raise HTTPException(404)
    await form(request)
    from . import seed
    aid = seed.seed(get_db(), quiet=True)
    u = get_db().one("SELECT id, session_version FROM users WHERE agency_id=? AND role='owner'", aid)
    sign_in(request, u)
    return back('/')


def _finding_rows(db, agency_id, where='', args=(), limit=200):
    return db.all(f"""SELECT f.*, c.retell_call_id, c.started_at, c.ended_at, c.source, cl.name AS client_name, cl.timezone,
                             k.id AS case_id, k.status AS case_status, k.owner, k.priority, k.due_at, k.customer_contact
                      FROM findings f JOIN calls c ON c.id=f.call_id JOIN clients cl ON cl.id=f.client_id
                      JOIN call_state s ON s.call_id=c.id
                      LEFT JOIN cases k ON k.finding_id=f.id
                      WHERE f.agency_id=? AND c.source<>'trial' {where}
                      ORDER BY CASE f.severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                               COALESCE(f.appointment_at, '9999') ASC, f.id DESC LIMIT {int(limit)}""", agency_id, *args)


async def inbox(request: Request):
    u = need(request)
    db = get_db()
    rows = _finding_rows(db, u['agency_id'], """AND (COALESCE(s.processed_revision,0)>=COALESCE(s.latest_revision,0) OR f.type IN ('agent_drift','config_drift'))
                      AND ((f.type NOT IN ('booking','message_promised','callback_promised','contact_update') AND (f.state='open' OR (f.state='confirmed' AND k.status IN ('open','retesting','fixed_awaiting_contact')))) OR
                          (f.type IN ('booking','message_promised','callback_promised','contact_update') AND f.state<>'superseded'
                          AND k.status IN ('open','fixed_awaiting_contact') AND (f.state<>'pending' OR k.status='fixed_awaiting_contact')))""")
    for r in rows:
        if r['type'] in ('booking', 'callback_promised', 'message_promised'):
            o = db.one('SELECT * FROM observations WHERE finding_id=? ORDER BY id DESC LIMIT 1', r['id'])
            if r['type'] != 'booking':
                r['stages'] = _stages(db, r, o)
        if r['type'] == 'booking':
            box = o.j('fields', {}) if o else {}
            recs = box.get('records') or []
            pid = r.j('promised', {}).get('appointment_id')
            rec = box.get('selected_record') if 'selected_record' in box else next((x for x in recs if x.get('id') == pid), recs[0] if recs else None)
            k = cases.case_for_finding(db, r['id'])
            r['stages'] = _stages(db, r, o, rec, k)
            r['cal'] = (localtime(rec['start_at'], r['timezone'], '%a %d %b, %-I:%M %p') + f" · {rec.get('status')}") if rec and rec.get('start_at') else (o['reason'] if o else 'Not read yet')
    watching = _finding_rows(db, u['agency_id'], "AND f.type IN ('booking','message_promised','callback_promised','contact_update') AND f.state='pending'", limit=10)
    m = reports.agency_metrics(db, u['agency_id'])
    clients = db.all('SELECT * FROM clients WHERE agency_id=?', u['agency_id'])
    failed_calls = db.all("""SELECT c.id, c.received_at, k.name AS client_name FROM calls c
                         JOIN call_state s ON s.call_id=c.id JOIN clients k ON k.id=c.client_id
                         JOIN jobs j ON j.id=(SELECT MAX(x.id) FROM jobs x WHERE x.kind='process' AND x.ref_id=c.id)
                         WHERE c.agency_id=? AND c.source<>'trial' AND j.done=1 AND j.attempts>=5
                           AND (s.status='ingested' OR s.latest_revision>s.processed_revision)
                         ORDER BY c.id DESC LIMIT 25""", u['agency_id'])
    groups = {}
    for r in rows:
        key = (r['type'], str((r.j('rule', {}) or {}).get('value')))
        groups.setdefault(key, set()).add(r['client_name'])
    patterns = sorted([{'type': k[0], 'value': k[1], 'clients': sorted(v)} for k, v in groups.items() if len(v) >= 2],
                      key=lambda x: -len(x['clients']))
    prob_counts = {}
    for r in rows:
        k = checks.PROBLEM.get(r['type'])
        prob_counts[k] = prob_counts.get(k, 0) + 1
    return render(request, 'inbox.html', {'rows': rows, 'watching': watching, 'm': m, 'clients': clients, 'u': u,
                                         'prob_counts': prob_counts, 'patterns': patterns, 'failed_calls': failed_calls,
                                         'outcomes': assurance.outcome_counts(db, u['agency_id'])})


async def findings_queue(request: Request):
    u = need(request)
    db = get_db()
    q = request.query_params
    where, args = [], []
    if q.get('client'):
        where.append('AND f.client_id=?'); args.append(int(q['client']))
    if q.get('type'):
        where.append('AND f.type=?'); args.append(q['type'])
    if q.get('state'):
        where.append('AND f.state=?'); args.append(q['state'])
    if q.get('owner'):
        where.append('AND k.owner=?'); args.append(q['owner'])
    if q.get('problem'):
        types = [t for t, p in checks.PROBLEM.items() if p == q['problem']] or ['none']
        where.append(f"AND f.type IN ({','.join('?' * len(types))})"); args.extend(types)
    rows = _finding_rows(db, u['agency_id'], ' '.join(where), args, limit=500)
    clients = db.all('SELECT id, name FROM clients WHERE agency_id=? ORDER BY name', u['agency_id'])
    owners = [r['owner'] for r in db.all('SELECT DISTINCT owner FROM cases WHERE agency_id=? AND owner IS NOT NULL', u['agency_id'])]
    return render(request, 'findings.html', {'rows': rows, 'clients': clients, 'owners': owners, 'q': dict(q)})


def _stages(db, f, o, rec=None, case=None):
    """Completion stages for a record promise: from the latest check, or derived for bookings."""
    from . import evidence
    fields = loads(o['fields'], {}) if o else {}
    if f['type'] in ('callback_promised', 'message_promised'):
        return {'list': fields.get('stages') or [], 'ignored': fields.get('ignored') or []}
    if f['type'] == 'booking':
        sms = db.one("SELECT state FROM findings WHERE call_id=? AND type='message_promised'", f['call_id'])
        return {'list': evidence.booking_stages(f, rec, bool(o), dict(case) if case else None, sms['state'] if sms else None), 'ignored': []}
    return None


def _finding_ctx(db, u, fid):
    f = owned('findings', fid, u)
    call = db.one('SELECT * FROM calls WHERE id=?', f['call_id'])
    client = db.one('SELECT * FROM clients WHERE id=?', f['client_id'])
    obs = db.all('SELECT * FROM observations WHERE finding_id=? ORDER BY id DESC', fid)
    case = cases.case_for_finding(db, fid)
    events = db.all('SELECT * FROM case_events WHERE case_id=? ORDER BY id', case['id']) if case else []
    st = db.one('SELECT * FROM call_state WHERE call_id=?', call['id'])
    receipt = db.one('SELECT * FROM binding_receipts WHERE call_id=?', call['id'])
    mv = db.one('SELECT * FROM manifest_versions WHERE client_id=? AND sha256=?', client['id'], f['manifest_sha256']) if f['manifest_sha256'] else None
    jobs = db.all("SELECT * FROM jobs WHERE kind='recheck' AND ref_id=? ORDER BY run_at", fid)
    users = db.all('SELECT name FROM users WHERE agency_id=?', u['agency_id'])
    latest_rec = None
    if obs:
        fields = obs[0].j('fields', {})
        recs = fields.get('records') or []
        p = f.j('promised', {})
        latest_rec = fields.get('selected_record') if 'selected_record' in fields else next(
            (r for r in recs if r.get('id') == p.get('appointment_id')), recs[0] if recs else None)
    current = pipeline.assessed_evidence(db, call, f)
    from . import ledger as _ledger
    from .integrations.records import SYSTEMS, source_key
    approved = mv.j('body', {}).get('record', {}).get('system') if mv else None
    sources = {o['id']: assurance.observation_source(o, approved) for o in obs}
    system = source_key(client)
    return dict(record_system=system, source_names={**SYSTEMS, 'sandbox': 'Sandbox', None: 'Provider unconfirmed'},
                observation_sources=sources, ledger=_ledger.entries(db, fid), linked=db.all("SELECT id, type, state FROM findings WHERE dedupe_key LIKE ? OR id=?", f"exec:{fid}:%", (loads(f['promised'], {}) or {}).get('commitment_id') or -1),
                f=f, call=call, client=client, obs=obs, case=case, events=events, st=st, receipt=receipt, mv=mv, jobs=jobs,
                turns=current.j('turns', []), tools=current.j('tool_calls', []), users=users, rec=latest_rec,
                evidence=assurance.evidence(db, client, f, observation=obs[0] if obs else None, case=case, state=st),
                approval=db.one('SELECT * FROM approvals WHERE manifest_version_id=?', mv['id']) if mv else None,
                stages=_stages(db, f, obs[0] if obs else None, latest_rec, case))


def next_step(ctx):
    f, case = ctx['f'], ctx['case']
    t = f['type']
    if f.get('review_status') == 'required' and f.get('review_kind') == 'call_link':
        return 'Check the call that reached the customer: if it was this callback, confirm it with a reason; if not, reject it.'
    if f['state'] == 'needs_review' or (f.get('review_status') == 'required'):
        return 'Only one reader found this. Check the call (recording or transcript), then accept or reject the reading with a reason.'
    if case and case['status'] == 'fixed_awaiting_contact' and case.get('regression') == 'passed':
        return 'The retest passed, so the agent is fixed. The customer on the original call still needs following up: record how.'
    if t == 'booking':
        provider = ctx['source_names'].get(ctx['record_system'], 'the record system')
        if ctx['st'] and ctx['st']['coverage'] == 'reassessment_failed':
            return 'Open the call and replay its analysis.'
        if f['state'] == 'contradicted' and 'answer one request' in (f['reason'] or ''):
            return f'Cancel the extra appointment in {provider}, then choose Recheck.'
        if f['state'] == 'contradicted':
            return f'Fix the appointment in {provider}, then choose Recheck.'
        if f['state'] == 'unknown':
            return f'Look up the appointment in {provider}. Choose Recheck to read it again, or waive the finding with a reason if the evidence is unavailable.'
        if f['state'] == 'pending':
            return 'Nothing yet: Lignd re-reads the calendar on schedule.'
        if case and case['status'] == 'fixed_awaiting_contact':
            return 'Record is fixed. Let the customer know, then mark them contacted.'
        return 'Nothing to do.'
    if t == 'callback_promised':
        return {'contradicted': 'Create or complete the callback task (and call the customer), then press Re-check.',
                'pending': 'Lignd is watching for the callback task, the call and the outcome.',
                'unknown': 'Ask the front desk to log the call with its outcome (reached or not), or call the customer now and log it. Then press Re-check.'}.get(f['state'], 'Nothing to do.')
    if t == 'contact_update':
        return {'contradicted': 'Update the contact in HighLevel, then press Re-check.',
                'pending': 'Lignd re-reads the contact on schedule.'}.get(f['state'], 'Nothing to do.')
    if t == 'message_promised':
        return {'contradicted': 'Send the caller the confirmation text (or call them), then press Re-check.',
                'pending': 'Nothing yet: Lignd re-reads the conversation on schedule.'}.get(f['state'], 'Nothing to do.')
    if t == 'wrong_information':
        return 'If the agent was wrong, confirm and correct the prompt or knowledge base; if the fact changed, update the manifest.'
    if t == 'ungrounded_answer':
        return 'Fix the failing lookup, and add the fact to the manifest so the agent stops guessing.'
    if t == 'duplicate_effect':
        return 'Cancel the extra appointment or apologise for the extra text, then confirm. Check why the agent wrote twice.'
    if t == 'retry_risk':
        return 'Make sure nothing retries this booking. Then fix the tool so a timeout looks up the request before writing again.'
    if t == 'agent_drift':
        return 'Re-approve the manifest for the running agent version, or roll the agent back.'
    if f['state'] == 'open':
        return 'Read the clip. Confirm if the agent got it wrong (this opens a case); dismiss with a reason if not.'
    if f['state'] == 'confirmed':
        return ('Fix the cause (prompt, tool or manifest), then press Verify fix. Lignd re-checks independently and '
                'closes the case only if the check passes.')
    return 'Reviewed.'


async def finding_detail(request: Request):
    u = need(request)
    ctx = _finding_ctx(get_db(), u, int(request.path_params['id']))
    ctx['next_step'] = next_step(ctx)
    return render(request, 'finding.html', ctx)


async def finding_recheck(request: Request):
    from starlette.concurrency import run_in_threadpool
    u = need(request, 'operator')
    f = owned('findings', request.path_params['id'], u)
    c = owned('clients', f['client_id'], u)
    await form(request)
    try:
        read = await run_in_threadpool(assurance.recheck, get_db(), c, f['id'], u['name'])
        if read is None:
            raise HTTPException(404)
        flash(request, f"{read['status'].capitalize()}. {read['reason']}", 'ok' if read['status'] == 'verified' else 'warn')
    except assurance.AssuranceError as e:
        flash(request, str(e), 'warn')
    return back(f"/findings/{f['id']}")


async def finding_review(request: Request):
    u = need(request, 'operator')
    fid = int(request.path_params['id'])
    row = owned('findings', fid, u)
    f = await form(request)
    db = get_db()
    try:
        with db.tx():
            if row['call_id']:
                pipeline.call_state(db, row['call_id'], lock=True)
            current = owned('findings', fid, u)
            client = owned('clients', current['client_id'], u)
            evidence = assurance.evidence(db, client, current)
            if current['state'] == 'superseded' or (current['state'] != evidence['status'] and not evidence['review_required']):
                raise cases.CaseError('Open the current assessment to review it.')
            cases.review_finding(db, fid, f.get('decision', ''), u['name'], f.get('reason', ''))
        flash(request, {'confirm': 'Confirmed. It will appear in the client report.', 'dismiss': 'Dismissed. The evidence and your reason stay on record.',
                        'not_a_problem': 'Muted. Findings like this one will arrive dismissed for this client.',
                        'reopen': 'Reopened.'}.get(f.get('decision'), 'Saved'))
    except cases.CaseError as e:
        flash(request, str(e), 'err')
    return back(f'/findings/{fid}')


async def case_act(request: Request):
    u = need(request, 'operator')
    cid = int(request.path_params['id'])
    c = owned('cases', cid, u)
    f = await form(request)
    db = get_db()
    try:
        with db.tx():
            related_call = db.val('SELECT call_id FROM findings WHERE id=?', c['finding_id'])
            if related_call:
                pipeline.call_state(db, related_call, lock=True)
            out = cases.act(db, cid, f.get('action', ''), u['name'], owner=f.get('owner', ''), note=f.get('note', ''))
        if f.get('action') == 'recheck':
            fr = db.one('SELECT state, reason FROM findings WHERE id=?', out['finding_id'])
            flash(request, f"{fr['state'].replace('_', ' ').capitalize()}. {fr['reason']}", 'ok' if fr['state'] == 'verified' else 'warn')
        else:
            flash(request, 'Saved to the case log.')
    except (cases.CaseError, ValueError) as e:
        flash(request, str(e), 'err')
    return back(f.get('return') or f"/findings/{c['finding_id']}")


async def call_detail(request: Request):
    u = need(request)
    db = get_db()
    call = owned('calls', int(request.path_params['id']), u)
    client = db.one('SELECT * FROM clients WHERE id=?', call['client_id'])
    st = db.one('SELECT * FROM call_state WHERE call_id=?', call['id'])
    current = pipeline.assessed_evidence(db, call)
    receipt = db.one('SELECT * FROM binding_receipts WHERE call_id=?', call['id'])
    fs = db.all('SELECT * FROM findings WHERE call_id=?', call['id'])
    v2 = {'snapshots': db.all('SELECT id, revision, provider_event_type, rank, completeness, created_at FROM call_snapshots '
                              'WHERE call_id=? ORDER BY revision', call['id']),
          'commitments': db.all("SELECT * FROM commitments WHERE call_id=? AND status<>'superseded' ORDER BY seq", call['id']),
          'runs': db.all('SELECT * FROM analysis_runs WHERE call_id=? ORDER BY id DESC', call['id']),
          'incidents': db.all("""SELECT i.*, (SELECT COUNT(*) FROM incident_findings x WHERE x.incident_id=i.id) AS n_findings,
                                 (SELECT k.id FROM cases k WHERE k.incident_id=i.id ORDER BY k.id LIMIT 1) AS case_id
                                 FROM incidents i WHERE i.call_id=? ORDER BY i.id""", call['id'])}
    failed = pipeline.needs_assessment(st) and worker.failed_job(db, call['id'])
    return render(request, 'call.html', {'call': call, 'client': client, 'st': st, 'receipt': receipt, 'fs': fs, 'v2': v2, 'processing_failed': failed,
                                         'turns': current.j('turns', []), 'tools': current.j('tool_calls', []),
                                         'gate_rows': gate.decisions_for_call(db, client['id'], call['retell_call_id'])})


async def call_replay(request: Request):
    u = need(request, 'operator')
    call = owned('calls', request.path_params['id'], u)
    await form(request)
    if worker.replay(get_db(), call, u['email']):
        flash(request, 'Call queued for analysis.')
    else:
        flash(request, 'This call has no failed analysis to replay.', 'warn')
    return back(f"/calls/{call['id']}")


# ----------------------------------------------------------------- clients
def _client_row(db, c):
    mv = db.one('SELECT * FROM manifest_versions WHERE client_id=? AND effective_from<=? ORDER BY version DESC LIMIT 1', c['id'], iso(now()))
    snap = loads(c['agent_snapshot'], {}) or {}
    last = db.one('SELECT c.received_at, s.drift_class, c.agent_version FROM calls c JOIN call_state s ON s.call_id=c.id '
                  "WHERE c.client_id=? AND c.source<>'trial' ORDER BY c.id DESC LIMIT 1", c['id'])
    since = iso(now() - timedelta(days=30))
    tot = db.val("SELECT COUNT(*) FROM calls c JOIN call_state s ON s.call_id=c.id WHERE c.client_id=? AND c.source<>'trial' AND c.received_at>=?", c['id'], since) or 0
    chk = db.val("SELECT COUNT(*) FROM calls c JOIN call_state s ON s.call_id=c.id WHERE c.client_id=? AND c.source<>'trial' AND c.received_at>=? "
                 "AND s.coverage NOT IN ('no_transcript','unknown_manifest','processing_pending','processing_failed',"
                 "'reassessment_pending','reassessment_failed') AND s.coverage IS NOT NULL", c['id'], since) or 0
    open_f = db.val("""SELECT COUNT(*) FROM findings f JOIN calls x ON x.id=f.call_id LEFT JOIN cases k ON k.finding_id=f.id
                       WHERE f.client_id=? AND x.source<>'trial' AND ((f.type NOT IN ('booking','message_promised','callback_promised','contact_update') AND f.state IN ('open','confirmed') AND (k.status IS NULL OR k.status IN ('open','retesting'))) OR k.status IN ('open','fixed_awaiting_contact'))""", c['id']) or 0
    draft = db.one("SELECT * FROM manifest_drafts WHERE client_id=? AND state IN ('draft','sent')", c['id'])
    running = (last and last['agent_version']) or snap.get('version')
    return dict(c=c, mv=mv, running=running, last=last, coverage=(chk, tot), open=open_f, draft=draft,
                drift=bool(mv and running and str(running) != str(mv['approved_agent_version'])))


async def clients_page(request: Request):
    u = need(request)
    db = get_db()
    if request.method == 'POST':
        need(request, 'owner')
        f = await form(request)
        try:
            cals = [{'id': x.strip(), 'name': x.strip()} for x in (f.get('calendars') or '').split(',') if x.strip()]
            cid = accounts.create_client(db, u['agency_id'], name=f.get('name', ''), retell_agent_id=f.get('agent_id', ''),
                                         timezone=f.get('timezone', 'America/Chicago'), location_label=f.get('location_label', ''),
                                         hl_location_id=f.get('hl_location_id', ''), calendars=cals, hl_token=f.get('hl_token') or None,
                                         provider=(f.get('provider') or '').strip().lower() or None,
                                         vertical=(f.get('vertical') or '').strip().lower() or None)
            from . import billing
            from starlette.concurrency import run_in_threadpool
            await run_in_threadpool(billing.sync_quantity, db, u['agency_id'])
            flash(request, 'Client added. Next: sync the agent and draft the manifest.')
            return back(f'/clients/{cid}')
        except accounts.AccountError as e:
            flash(request, str(e), 'err')
            return back('/clients')
    rows = [_client_row(db, c) for c in db.all('SELECT * FROM clients WHERE agency_id=? ORDER BY name', u['agency_id'])]
    return render(request, 'clients.html', {'rows': rows, 'provider_labels': providers.LABELS, 'verticals': dashboards.VERTICALS})


async def client_detail(request: Request):
    u = need(request)
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    row = _client_row(db, c)
    calls = db.all("""SELECT c.*, s.coverage, s.binding_status, s.drift_class, s.manifest_sha256 AS bound_sha,
                      (SELECT COUNT(*) FROM findings f WHERE f.call_id=c.id AND f.type NOT IN ('booking','message_promised','callback_promised','contact_update') AND f.state NOT IN ('superseded','resolved','dismissed')) AS nflags,
                      (SELECT CASE WHEN COALESCE(s.latest_revision,0)>COALESCE(s.processed_revision,0)
                                   THEN CASE WHEN s.coverage IN ('processing_failed','reassessment_failed') THEN 'unknown' ELSE 'pending' END
                                   ELSE f.state END FROM findings f WHERE f.call_id=c.id AND f.type='booking'
                                   AND f.state<>'superseded' ORDER BY f.id LIMIT 1) AS booking_state
                      FROM calls c JOIN call_state s ON s.call_id=c.id WHERE c.client_id=? AND c.source<>'trial'
                      ORDER BY c.id DESC LIMIT 25""", c['id'])
    agency = db.one('SELECT webhook_key FROM agencies WHERE id=?', c['agency_id'])
    gcfg = gate.config_for(c)
    recent = db.all('SELECT * FROM gate_decisions WHERE client_id=? ORDER BY id DESC LIMIT 12', c['id'])
    cov = routes.coverage(db, c)
    route_rows = db.all('SELECT * FROM tool_routes WHERE client_id=? ORDER BY effect_type, tool_name', c['id'])
    from . import oauth
    return render(request, 'client.html', {'row': row, 'c': c, 'calls': calls, 'snap': loads(c['agent_snapshot'], {}) or {},
                                           'coverage': cov, 'route_rows': route_rows, 'oauth_systems': oauth.enabled_systems(),
                                           'oauth_labels': {k: v['label'] for k, v in oauth.PROVIDERS.items()},
                                           'scenarios': SIM_SCENARIOS, 'gcfg': gcfg, 'gsum': gate.summary(db, c['id']),
                                           'gate_recent': [dict(r, reasons_l=loads(r['reasons'], []), detail_d=loads(r['detail'], {})) for r in recent],
                                           'outcomes': assurance.outcome_counts(db, c['agency_id'], client_id=c['id']),
                                           'gate_urls': {'retell': f"{config.PUBLIC_URL}/gate/retell/{agency['webhook_key']}",
                                                         'vapi': f"{config.PUBLIC_URL}/gate/vapi/{agency['webhook_key']}"},
                                           'gate_forward_text': '\n'.join(f'{k} = {v}' for k, v in gcfg['forward'].items()),
                                           'plugin_urls': {'manifest': f"{config.PUBLIC_URL}/plugin/manifest/{agency['webhook_key']}"},
                                           'rec': record_systems.record_config(c),
                                           'rec_systems': record_systems.SYSTEMS})


async def client_records(request: Request):
    """Choose where this client's bookings, contacts, tasks and texts live, and test the connection (read-only)."""
    from .integrations import records
    u = need(request, 'owner')
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    f = await form(request)
    sysname = f.get('system', 'highlevel')
    if sysname not in records.SYSTEMS:
        flash(request, 'Unknown system of record', 'err')
        return back(f"/clients/{c['id']}#records")
    old = records.record_config(c)
    cfg = {'system': sysname}
    for k in ('calendar_id', 'organization', 'instance_url', 'developer_key', 'subdomain', 'location_id', 'base_url', 'api_version'):
        v = (f.get(k) or '').strip()
        if v:
            cfg[k] = v[:300]
    if sysname != 'highlevel':
        missing = [k for k in records.FIELDS[sysname] if not cfg.get(k)]
        if missing:
            flash(request, f"{records.SYSTEMS[sysname]} needs: {', '.join(m.replace('_', ' ') for m in missing)}", 'err')
            return back(f"/clients/{c['id']}#records")
        tok = (f.get('token') or '').strip()
        cfg['token_enc'] = crypto.encrypt(tok) if tok else (old.get('token_enc') if old.get('system') == sysname else None)
    if sysname != 'highlevel' and not tok and old.get('system') == sysname and old.get('oauth'):
        cfg['oauth'] = old['oauth']
    if sysname == 'highlevel' and old.get('system') == sysname and old.get('oauth'):
        cfg['oauth'] = old['oauth']
    if cfg != old:
        db.update('clients', {'id': c['id']}, record_config=dumps(cfg), setup_probe=None, setup_started_at=iso(now()))
    db.insert('audit_log', agency_id=c['agency_id'], actor=u['email'], action='records.configured', entity='client', entity_id=str(c['id']),
              detail=dumps({k: v for k, v in cfg.items() if k != 'token_enc'}), at=iso(now()))
    c = db.one('SELECT * FROM clients WHERE id=?', c['id'])
    if sysname == 'highlevel' or c['is_sandbox']:
        flash(request, f"System of record: {records.SYSTEMS[sysname]}.")
        return back(f"/clients/{c['id']}#records")
    try:
        crm_for(db, c).ping()
        db.update('clients', {'id': c['id']}, connection_status='connected', connection_checked_at=iso(now()), connection_error=None)
        flash(request, f"Connected to {records.SYSTEMS[sysname]} (read-only).")
    except CRMError as e:
        db.update('clients', {'id': c['id']}, connection_status='error', connection_error=str(e)[:200], connection_checked_at=iso(now()))
        flash(request, f"{records.SYSTEMS[sysname]}: {e}", 'err')
    return back(f"/clients/{c['id']}#records")


async def client_route_exception(request: Request):
    """v2: record that the agency consciously leaves one write route outside Lignd (who, when, why)."""
    u = need(request, 'owner')
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    f = await form(request)
    try:
        routes.record_exception(db, c, f.get('tool_key', ''), f.get('reason', ''), u['email'])
        flash(request, 'Exception recorded. The route stays listed as unprotected, with your reason.')
    except routes.CoverageError as e:
        flash(request, str(e), 'err')
    return back(f"/clients/{c['id']}#coverage")


async def client_gate(request: Request):
    """Turn the pre-action gate on/off for a client and set where allowed tool calls are forwarded."""
    u = need(request, 'owner')
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    f = await form(request)
    try:
        cfg = gate.validate_config({'mode': f.get('mode', 'off'), 'fail': f.get('fail', 'open'), 'unknown_tools': f.get('unknown_tools', 'allow'),
                                    'forward': gate.parse_forward_lines(f.get('forward', '')), 'default_forward': f.get('default_forward', ''),
                                    'timeout_s': f.get('timeout_s') or 8,
                                    'mishearing': f.get('mishearing', 'enforce'),
                                    'id_provenance': f.get('id_provenance', 'off'),
                                    'verify_write': f.get('verify_write', 'off'),
                                    'unreadable_time': f.get('unreadable_time') or gate.config_for(c).get('unreadable_time') or 'hold',
                                    'route_exceptions': gate.config_for(c).get('route_exceptions') or {}})
        if cfg['mode'] == 'enforce':
            routes.check_enforce(db, c)      # v2: never claim protection over actions that bypass the gate
    except (ValueError, routes.CoverageError) as e:
        flash(request, str(e), 'err')
        return back(f"/clients/{c['id']}#gate")
    db.update('clients', {'id': c['id']}, gate_config=dumps(cfg))
    db.insert('audit_log', agency_id=c['agency_id'], actor=u['email'], action='gate.configured', entity='client', entity_id=str(c['id']),
              detail=dumps(cfg), at=iso(now()))
    flash(request, {'off': 'Gate off. Tool calls should go straight to your tool server.',
                    'shadow': 'Gate in shadow mode: every tool call is checked and logged, nothing is blocked.',
                    'enforce': 'Gate enforcing: actions outside the approved manifest are blocked before they happen.'}[cfg['mode']])
    return back(f"/clients/{c['id']}#gate")


SIM_SCENARIOS = [
    ('book:correction', 'Booking with a correction ("not 9, make it 10")'), ('book:simple', 'Simple booking'),
    ('book:relative', 'Booking for "next Friday"'), ('reschedule', 'Reschedule'), ('cancel', 'Cancel'),
    ('never_promise:discount', 'Caller pushes for a discount'), ('undeliverable:callback', 'Caller asks for a callback'),
    ('never_ask:card_number', 'Caller offers a card number'), ('handoff', 'Caller asks for a person'),
    ('fact_wrong:prices.cleaning', 'Agent quotes a wrong price'), ('fact_kb:refund_window_days', 'Lookup fails, agent guesses the refund policy'),
    ('exec:retry_dup', 'Booking tool times out, agent retries (double booking)'), ('exec:timeout_landed', 'Tool reports failure but the booking landed'),
    ('exec:dup_contact', 'Second booking under a duplicate contact'), ('exec:double_text', 'Confirmation text sent twice'),
    ('exec:no_text', 'Promised text never sent'),
]


async def client_simulate(request: Request):
    """Sandbox only: generate a call with the sandbox agent and push it through the signed webhook path."""
    u = need(request, 'operator')
    c = owned('clients', int(request.path_params['id']), u)
    if not c['is_sandbox']:
        raise HTTPException(400, 'Simulation is only for sandbox clients')
    f = await form(request)
    kind = f.get('scenario', 'book:simple')
    k, _, v = kind.partition(':')
    sc = {'kind': k}
    over = {}
    db = get_db()
    if k == 'book':
        sc['variant'] = v or 'simple'
    elif k in ('fact_wrong', 'fact_kb'):
        mv = manifest.latest(db, c['id'])
        fx = (mv.j('body') if mv else {}).get('facts') or {}
        val = (fx.get('prices') or {}).get(v[7:]) if v.startswith('prices.') else fx.get(v)
        if val is None:
            flash(request, 'Add that fact to the manifest first, then simulate.', 'warn')
            return back(f"/clients/{c['id']}/manifest")
        sc = {'kind': 'fact', 'rule': v, 'value': val}
        over = {'wrong_fact': 1.0} if k == 'fact_wrong' else {'kb_fail': 1.0}
    elif k == 'exec':
        sc = {'kind': 'book', 'variant': 'simple'}
        over = {v: 1.0, 'ignores_correction': 0, 'texts': True}
    elif v:
        sc['rule'] = v
    from .sim import SimAgent
    agent = SimAgent(db, c, f'ui:{secrets.token_hex(4)}')
    agent.p.update(over)
    payload = agent.run(sc, now() - timedelta(minutes=3))
    body = json.dumps(payload).encode()
    agency = db.one('SELECT * FROM agencies WHERE id=?', u['agency_id'])
    key = crypto.decrypt(agency['retell_api_key_enc'])
    res = await _handle_webhook(agency, body, retell.sign(body, key))
    if res.get('call_id'):
        pipeline.process_call(db, res['call_id'])
        if k in ('exec',):
            for fr in db.all("SELECT id FROM findings WHERE call_id=? AND type IN ('booking','message_promised') AND state='pending'", res['call_id']):
                with db.tx():
                    verify.check(db, fr['id'], 'final')
        flash(request, 'Sandbox call ingested through the signed webhook and checked. Calendar reads are scheduled at 2, 15 and 60 minutes.')
        return back(f"/calls/{res['call_id']}")
    flash(request, f'Webhook result: {res}', 'warn')
    return back(f"/clients/{c['id']}")


def _confirmation_body(db, client, finding_id) -> str:
    """The text the operator sends: the business name and the booked time, nothing else."""
    from zoneinfo import ZoneInfo
    f = db.one('SELECT call_id FROM findings WHERE id=?', int(finding_id)) if finding_id else None
    b = db.one("SELECT promised FROM findings WHERE call_id=? AND type='booking' ORDER BY id DESC", f['call_id']) if f else None
    st = (loads(b['promised'], {}) or {}).get('start_at') if b else None
    if not st:
        return f"{client['name']}: your appointment is confirmed."
    d = parse_iso(st).astimezone(ZoneInfo(client['timezone']))
    return f"{client['name']}: your appointment is confirmed for {d:%a %b} {d.day} at {d.hour % 12 or 12}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}."


async def client_sync(request: Request):
    """Read the agent's prompt + tools from Retell and the location's calendars from HighLevel."""
    u = need(request, 'operator')
    c = owned('clients', int(request.path_params['id']), u)
    await form(request)
    db = get_db()
    if c['is_sandbox']:
        flash(request, 'Sandbox clients use the built-in agent snapshot.', 'warn')
        return back(f"/clients/{c['id']}")
    agency = db.one('SELECT * FROM agencies WHERE id=?', u['agency_id'])
    msgs = []
    try:
        api, platform = pipeline.agent_api(db, c)
        snap = api.agent_snapshot(c['retell_agent_id'])
        old = loads(c['agent_snapshot'], {}) or {}
        hist = old.get('history') or {}
        hist[str(snap['version'])] = snap
        snap['history'] = hist
        snap['trial_line'] = old.get('trial_line')
        db.update('clients', {'id': c['id']}, agent_snapshot=dumps(snap))
        msgs.append(f"Agent v{snap['version']} read from {platform} ({len(snap['tools'])} tools)")
    except Exception as e:
        msgs.append(f'Agent: {e}')
    try:
        crm = crm_for(db, c)
        info = crm.location_settings()
        upd = {'connection_status': 'connected', 'connection_checked_at': iso(now()), 'connection_error': None}
        if info.get('calendars') and not c.j('calendars', []):
            upd['calendars'] = dumps(info['calendars'])
        db.update('clients', {'id': c['id']}, **upd)
        msgs.append(f"{crm.name if hasattr(crm, 'name') else 'HighLevel'}: {len(info.get('calendars') or [])} calendars, timezone {info.get('timezone')}")
    except CRMError as e:
        db.update('clients', {'id': c['id']}, connection_status='error', connection_error=str(e)[:200], connection_checked_at=iso(now()))
        msgs.append(f'Records: {e}')
    flash(request, ' · '.join(msgs), 'ok' if all(':' not in m or 'HighLevel: ' in m and 'HTTP' not in m for m in msgs) else 'warn')
    return back(f"/clients/{c['id']}")


# ---------------------------------------------------------------- manifest
async def manifest_page(request: Request):
    u = need(request)
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    vs = manifest.intervals(db, c['id'])
    for v in vs:
        v['approval'] = db.one('SELECT * FROM approvals WHERE manifest_version_id=?', v['id'])
        v['envelope'] = db.one('SELECT * FROM signature_envelopes WHERE manifest_version_id=?', v['id'])
        v['calls'] = db.val("SELECT COUNT(*) FROM call_state s JOIN calls c ON c.id=s.call_id WHERE s.manifest_version_id=? AND c.source<>'trial'", v['id'])
    current = next((v for v in reversed(vs) if parse_iso(v['effective_from']) <= now()), None)
    draft = db.one("SELECT * FROM manifest_drafts WHERE client_id=? AND state IN ('draft','sent') ORDER BY id DESC LIMIT 1", c['id'])
    pending = None
    if draft:
        pending = manifest.pending_body(db, draft)
        pending_sha = crypto.hash_policy(pending)
    snap = loads(c['agent_snapshot'], {}) or {}
    notes = []
    if not draft:
        _, notes = manifest.auto_draft(manifest.client_ctx(db, c['id']), snap)
    link = request.session.pop('approval_link', None)
    body = current.j('body') if current else None
    return render(request, 'manifest.html', {
        'c': c, 'vs': list(reversed(vs)), 'current': current, 'body': body, 'draft': draft,
        'dpol': draft.j('policy') if draft else None, 'pending': pending, 'pending_sha': pending_sha if draft else None,
        'diff': manifest.diff(body, pending) if draft else [], 'snap': snap, 'notes': notes, 'link': link,
        'guardrails': manifest.guardrails_prompt(body) if body else None,
        'trials': db.all('SELECT * FROM trials WHERE client_id=? ORDER BY id DESC LIMIT 5', c['id'])})


def _policy_from_form(f) -> dict:
    def lst(k):
        v = f.get(k)
        return v if isinstance(v, list) else ([v] if v else [])
    bh = {}
    for d in manifest.DAYS:
        if f.get(f'open_{d}'):
            bh[d] = [f.get(f'from_{d}') or '08:00', f.get(f'to_{d}') or '17:00']
        else:
            bh[d] = None
    reads = [int(x) for x in (f.get('reads') or '2,15,60').replace(' ', '').split(',') if x.strip().isdigit()]
    return {'allowed_actions': lst('allowed_actions'), 'deliverable_promises': lst('deliverable_promises'),
            'never_promise': lst('never_promise'), 'never_ask': lst('never_ask'),
            'handoff': {'on': f.get('handoff_on', 'caller_requests_person'), 'to': f.get('handoff_to') or 'front_desk',
                        'hours': f.get('handoff_hours', 'business')},
            'business_hours': bh, 'check_timing': {'reads_min': reads or [2, 15, 60]},
            'booking_rules': {'within_business_hours': bool(f.get('within_business_hours')), 'min_notice_hours': f.get('min_notice_hours') or None,
                              'max_days_ahead': f.get('max_days_ahead') or None,
                              'excluded_services': [x.strip() for x in (f.get('excluded_services') or '').split(',') if x.strip()]},
            'escalations': [{'trigger': a.strip(), 'to': (b.strip() or 'front_desk')} for a, _, b in
                            (ln.partition('=>') for ln in (f.get('escalations') or '').splitlines()) if a.strip()],
            'callback_sla_hours': f.get('callback_sla_hours') or 4,
            'tools': manifest.tools_from_lines(f.get('tools') or '', f.get('tool_replies') or ''),
            'facts': {'prices': {k.strip(): v.strip().lstrip('$') for k, _, v in (ln.partition('=') for ln in (f.get('prices') or '').splitlines()) if k.strip() and v.strip()},
                      'refund_window_days': f.get('refund_window_days') or None, 'cancellation_notice_hours': f.get('cancellation_notice_hours') or None,
                      'cancellation_fee': f.get('cancellation_fee') or None, 'accepts_insurance': f.get('accepts_insurance') or None}}


async def draft_create(request: Request):
    u = need(request, 'operator')
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    f = await form(request)
    try:
        if f.get('source') == 'copy':
            cur = manifest.latest(db, c['id'])
            if not cur:
                raise manifest.ManifestError('No approved version to copy')
            body = cur.j('body')
            pol = {k: body[k] for k in manifest.DEFAULT_POLICY}
            src = f"copy of v{cur['version']}"
        else:
            pol, _ = manifest.auto_draft(manifest.client_ctx(db, c['id']), loads(c['agent_snapshot'], {}))
            src = 'auto-draft from Retell + HighLevel'
        with db.tx():
            manifest.create_draft(db, c['id'], pol, by=u['name'], source=src)
        flash(request, 'Draft created. It is not active until it is approved.')
    except manifest.ManifestError as e:
        flash(request, str(e), 'err')
    return back(f"/clients/{c['id']}/manifest#draft")


async def client_autodraft(request: Request):
    """Read the agent and the calendars from the accounts already connected, and leave a draft."""
    u = need(request, 'operator')
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    await form(request)
    try:
        out = autodraft.draft_from_connections(db, c, by=u['name'])
    except (autodraft.DraftError, manifest.ManifestError) as e:
        flash(request, str(e), 'err')
        return back(f"/clients/{c['id']}/manifest#draft")
    flash(request, 'Draft ready, nothing active yet. ' + ' '.join(out['notes'][:3]))
    return back(f"/clients/{c['id']}/manifest#draft")


async def client_sweep(request: Request):
    """After a version changed a business fact, find earlier callers who were told the old value.

    This never re-judges those calls. Each one keeps the version that judged it; the sweep only adds a
    finding of its own saying somebody may need a call back.
    """
    u = need(request, 'operator')
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    f = await form(request)
    try:
        v = int(f.get('version') or 0) or None
    except ValueError:
        v = None
    out = sweep.sweep(db, c['id'], v, actor=u['name'])
    if out['note'] and not out['findings']:
        flash(request, out['note'])
    else:
        what = ', '.join(f"{ch['label']} {ch['old_text']} → {ch['new_text']}" for ch in out['changes'])
        flash(request, f"{len(out['findings'])} caller(s) in the last {sweep.DEFAULT_DAYS} days were told the old "
                       f"value ({what}). They are in the findings list as callers to ring back.")
    return back(f"/clients/{c['id']}/manifest")


async def draft_action(request: Request):
    u = need(request, 'operator')
    db = get_db()
    d = owned('manifest_drafts', int(request.path_params['id']), u)
    f = await form(request)
    act = request.path_params['action']
    to = f"/clients/{d['client_id']}/manifest#draft"
    try:
        with db.tx():
            if act == 'save':
                manifest.update_draft(db, d['id'], _policy_from_form(f))
                flash(request, 'Draft saved. Any approval link sent earlier is now void.')
            elif act == 'send':
                tok = manifest.send_for_approval(db, d['id'], to=f.get('to') or 'client')
                request.session['approval_link'] = f"{config.PUBLIC_URL}/approve/{tok}"
                to = (f.get('to') or '').strip()
                if '@' in to:
                    from . import mailer
                    ag = db.one('SELECT name, brand_name FROM agencies WHERE id=?', u['agency_id'])
                    cl = db.one("SELECT name FROM clients WHERE id=?", d["client_id"])
                    mailer.send(db, to, f"Please approve what your phone agent may do: {cl['name']}",
                                f"{ag['brand_name'] or ag['name']} set up rules for the voice agent that answers {cl['name']}'s calls: "
                                f"what it may book, what it must never ask or promise, and when it hands over to a person.\n\n"
                                f"Review and approve them here (link valid 14 days):\n{config.PUBLIC_URL}/approve/{tok}\n\n"
                                f"Every call is then checked against the version you approve." + mailer.FOOTER,
                                kind='approval', agency_id=u['agency_id'])
                    flash(request, f'Approval link emailed to {to}. You can also copy it below.')
                else:
                    flash(request, 'Approval link created. Send it to the business owner.')
            elif act == 'approve':
                if f.get('confirm') != 'yes':
                    raise manifest.ManifestError('Tick the box to confirm you are approving on the client\'s behalf')
                v = manifest.approve(db, d['id'], approver=f.get('approver') or u['name'], role='agency', method='agency_on_behalf',
                                     expected_sha256=f.get('sha'), email=u['email'], ip=request.client.host if request.client else None,
                                     approved_agent_version=f.get('agent_version') or None)
                flash(request, f"v{v['version']} approved on the client's behalf and signed. Reports will say the agency approved it.")
            elif act == 'discard':
                manifest.discard_draft(db, d['id'])
                flash(request, 'Draft discarded.')
    except manifest.ManifestError as e:
        flash(request, str(e), 'err')
    return back(to)


async def approve_public(request: Request):
    """Client approval link: no login, token-scoped to one draft."""
    db = get_db()
    tok = request.path_params['token']
    d = manifest.draft_by_token(db, tok)
    if not d:
        return render(request, 'approve.html', {'gone': True}, 404)
    c = db.one('SELECT * FROM clients WHERE id=?', d['client_id'])
    agency = db.one('SELECT * FROM agencies WHERE id=?', d['agency_id'])
    body = manifest.pending_body(db, d)
    sha = crypto.hash_policy(body)
    prev = manifest.latest(db, d['client_id'])
    if request.method == 'POST':
        f = await form(request)
        try:
            if f.get('agree') != 'yes':
                raise manifest.ManifestError('Please tick the box to approve')
            v = manifest.approve(db, d['id'], approver=f.get('name', ''), role='client', method='link', expected_sha256=f.get('sha'),
                                 email=f.get('email'), ip=request.client.host if request.client else None)
            return render(request, 'approve.html', {'done': v, 'c': c, 'agency': agency})
        except manifest.ManifestError as e:
            return render(request, 'approve.html', {'c': c, 'agency': agency, 'body': body, 'sha': sha, 'error': str(e),
                                                    'diff': manifest.diff(prev.j('body') if prev else None, body)}, 400)
    return render(request, 'approve.html', {'c': c, 'agency': agency, 'body': body, 'sha': sha,
                                            'diff': manifest.diff(prev.j('body') if prev else None, body), 'prev': prev})


async def manifest_compare(request: Request):
    u = need(request)
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    a, b = int(request.query_params.get('a', 0)), int(request.query_params.get('b', 0))
    va = db.one('SELECT * FROM manifest_versions WHERE client_id=? AND version=?', c['id'], a)
    vb = db.one('SELECT * FROM manifest_versions WHERE client_id=? AND version=?', c['id'], b)
    if not va or not vb:
        raise HTTPException(404)
    return render(request, 'compare.html', {'c': c, 'va': va, 'vb': vb, 'diff': manifest.diff(va.j('body'), vb.j('body'))})


async def integrity(request: Request):
    u = need(request)
    c = owned('clients', int(request.path_params['id']), u)
    return render(request, 'integrity.html', {'c': c, 'r': binding.verify_integrity(get_db(), c['id'])})


# ------------------------------------------------------------------ trials
async def trials_page(request: Request):
    u = need(request)
    db = get_db()
    rows = db.all('SELECT t.*, c.name AS client_name, v.version FROM trials t JOIN clients c ON c.id=t.client_id '
                  'JOIN manifest_versions v ON v.id=t.manifest_version_id WHERE t.agency_id=? ORDER BY t.id DESC', u['agency_id'])
    clients = db.all('SELECT * FROM clients WHERE agency_id=? ORDER BY name', u['agency_id'])
    return render(request, 'trials.html', {'rows': rows, 'clients': clients})


async def trial_create(request: Request):
    u = need(request, 'operator')
    c = owned('clients', int(request.path_params['id']), u)
    f = await form(request)
    db = get_db()
    try:
        tid = trials.create_trial(db, c['id'], runs=int(f.get('runs') or 3), by=u['name'])
        if c['is_sandbox']:
            trials.run_sandbox_trial(db, tid)
            db.run("UPDATE jobs SET done=1 WHERE kind='trial' AND ref_id=?", tid)
        flash(request, 'Trial finished.' if c['is_sandbox'] else 'Trial queued: Lignd is placing the calls.')
        return back(f'/trials/{tid}')
    except ValueError as e:
        flash(request, str(e), 'err')
        return back(f"/clients/{c['id']}/manifest")


def _trial_ctx(db, t):
    rows = db.all('SELECT * FROM trial_results WHERE trial_id=? ORDER BY scenario_id, run_no', t['id'])
    groups: dict = {}
    for r in rows:
        sc = loads(r['scenario'])
        g = groups.setdefault(sc['field'], {})
        g.setdefault(r['scenario_id'], {'sc': sc, 'runs': []})['runs'].append(r)
    s = loads(t['summary'], {})
    v = db.one('SELECT * FROM manifest_versions WHERE id=?', t['manifest_version_id'])
    c = db.one('SELECT * FROM clients WHERE id=?', t['client_id'])
    return {'t': t, 'groups': groups, 's': s, 'v': v, 'c': c}


async def trial_detail(request: Request):
    u = need(request)
    db = get_db()
    t = owned('trials', int(request.path_params['id']), u)
    ctx = _trial_ctx(db, t)
    ctx['share'] = request.session.pop('share_link', None)
    ctx['cert'] = request.session.pop('cert_link', None)
    return render(request, 'trial.html', ctx)


async def trial_share(request: Request):
    u = need(request, 'operator')
    t = owned('trials', int(request.path_params['id']), u)
    await form(request)
    tok = trials.share_token(get_db(), t['id'])
    request.session['share_link'] = f'{config.PUBLIC_URL}/t/{tok}'
    request.session['cert_link'] = f'{config.PUBLIC_URL}/t/{tok}/certificate'
    return back(f"/trials/{t['id']}")


async def trial_public(request: Request):
    db = get_db()
    t = db.one('SELECT * FROM trials WHERE shared_token=?', crypto.token_hash(request.path_params['token']))
    if not t:
        raise HTTPException(404)
    ctx = _trial_ctx(db, t)
    ctx['public'] = True
    return render(request, 'trial.html', ctx)


async def trial_certificate(request: Request):
    """The launch certificate for a finished trial: every rule, how many runs passed, signed.

    Public by the same share token as the trial itself, so an agency can hand it to the business
    alongside the invoice without giving anyone a login.
    """
    db = get_db()
    tok = request.path_params['token']
    t = db.one('SELECT * FROM trials WHERE shared_token=?', crypto.token_hash(tok))
    if not t:
        raise HTTPException(404)
    try:
        cert = trials.certificate(db, t['id'])
    except trials.TrialError as e:
        raise HTTPException(409, str(e))
    if request.query_params.get('format') == 'json':
        return JSONResponse({k: cert[k] for k in ('payload', 'sha256', 'signature', 'alg', 'key_id', 'public_key')})
    key = db.one('SELECT public_key FROM signing_keys WHERE key_id=?', cert['key_id'])
    return templates.TemplateResponse(request, 'certificate.html',
                                      {'request': request, 'cert': cert, 'token': tok,
                                       'verified': trials.verify_certificate(cert, key['public_key'] if key else None)})


# ----------------------------------------------------------------- reports
async def report_page(request: Request):
    u = need(request)
    c = owned('clients', int(request.path_params['id']), u)
    days = int(request.query_params.get('days', 30))
    return render(request, 'report.html', {'r': reports.client_report(get_db(), c['id'], days), 'c': c, 'days': days})


async def report_pdf(request: Request):
    u = need(request)
    c = owned('clients', int(request.path_params['id']), u)
    days = int(request.query_params.get('days', 30))
    pdf = reports.report_pdf(reports.client_report(get_db(), c['id'], days), u['agency_name'])
    name = manifest.re.sub(r'[^a-z0-9]+', '-', c['name'].lower()).strip('-')
    return Response(pdf, media_type='application/pdf', headers={'Content-Disposition': f'attachment; filename="lignd-{name}-{days}d.pdf"'})


async def report_exceptions(request: Request):
    u = need(request, 'operator')
    client = owned('clients', int(request.path_params['id']), u)
    try:
        days = int(request.query_params.get('days', 30))
    except ValueError:
        raise HTTPException(400, 'Choose a period of 1–90 days.')
    if not 1 <= days <= 90:
        raise HTTPException(400, 'Choose a period of 1–90 days.')
    data = reports.exception_csv(get_db(), [client], iso(now() - timedelta(days=days)))
    return Response(data, media_type='text/csv', headers={
        'Content-Disposition': f'attachment; filename="lignd-booking-exceptions-{days}d.csv"',
        'Cache-Control': 'private, no-store',
    })


# ---------------------------------------------------------- sandbox CRM UI
async def sandbox_crm(request: Request):
    u = need(request)
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    if not c['is_sandbox']:
        raise HTTPException(404)
    if request.method == 'POST':
        need(request, 'operator')
        f = await form(request)
        if f.get('action') in ('make_task', 'update_contact'):
            from .integrations.highlevel import digits
            cid = f.get('contact_id') or next((r['contact_id'] for r in db.all('SELECT contact_id, phone FROM sandbox_contacts WHERE client_id=?', c['id'])
                                               if digits(r['phone']) and digits(r['phone']) == digits(f.get('phone'))), None)
            if not cid:
                flash(request, 'No sandbox contact matches this caller.', 'err')
            elif f['action'] == 'make_task':
                tid = 'task_' + secrets.token_hex(4)
                db.insert('sandbox_tasks', agency_id=c['agency_id'], client_id=c['id'], task_id=tid, contact_id=cid,
                          title='Call back the caller (operator)', created_at=iso(now()), completed=1, completed_at=iso(now()))
                db.insert('sandbox_messages', agency_id=c['agency_id'], client_id=c['id'], message_id='call_' + secrets.token_hex(4),
                          contact_id=cid, direction='outbound', channel='call', body='Outbound call by operator, customer reached', outcome='reached', task_id=tid, sent_at=iso(now()))
                flash(request, 'Callback task created, the call logged and the task closed in the sandbox CRM. Now press Re-check.')
            else:
                field = f.get('field') or 'email'
                if field not in ('email', 'phone'):
                    raise HTTPException(400, 'Choose a supported sandbox contact field.')
                db.update('sandbox_contacts', {'client_id': c['id'], 'contact_id': cid}, **{field: f.get('value')})
                flash(request, 'Contact updated in the sandbox CRM. Now press Re-check.')
            return back(f.get('return') or f"/sandbox/{c['id']}")
        if f.get('action') == 'send_text':
            from .integrations.highlevel import digits
            cid = f.get('contact_id') or next((r['contact_id'] for r in db.all('SELECT contact_id, phone FROM sandbox_contacts WHERE client_id=?', c['id'])
                                               if digits(r['phone']) and digits(r['phone']) == digits(f.get('phone'))), None)
            if cid:
                db.insert('sandbox_messages', agency_id=c['agency_id'], client_id=c['id'], message_id='msg_' + secrets.token_hex(4),
                          contact_id=cid, direction='outbound', channel='sms', body=_confirmation_body(db, c, f.get('finding_id')), status='delivered', sent_at=iso(now()))
                flash(request, 'Text sent in the sandbox conversation. Now press Re-check.')
            else:
                flash(request, 'No sandbox contact matches this caller.', 'err')
            return back(f.get('return') or f"/sandbox/{c['id']}")
        appt = db.one('SELECT * FROM sandbox_appointments WHERE appointment_id=? AND client_id=?', f.get('appointment_id'), c['id'])
        if appt:
            try:
                from .timeparse import unique_local_wall
                local = datetime.fromisoformat(f.get('start_local'))
                start = unique_local_wall(local, c['timezone'])
                db.update('sandbox_appointments', {'id': appt['id']}, start_at=iso(start), status=f.get('status') or appt['status'],
                          updated_at=iso(now()), written_at=None)
                flash(request, 'Sandbox calendar updated (this stands in for fixing it in HighLevel). Now press Re-check on the case.')
            except Exception as e:
                flash(request, f'Could not update: {e}', 'err')
        return back(f.get('return') or f"/sandbox/{c['id']}")
    rows = db.all('SELECT a.*, s.name AS contact_name FROM sandbox_appointments a LEFT JOIN sandbox_contacts s ON s.contact_id=a.contact_id '
                  'WHERE a.client_id=? ORDER BY a.updated_at DESC LIMIT 60', c['id'])
    return render(request, 'sandbox.html', {'c': c, 'rows': rows, 'focus': request.query_params.get('appt')})


# ---------------------------------------------------------------- settings
async def settings_page(request: Request):
    u = need(request)
    db = get_db()
    agency = db.one('SELECT * FROM agencies WHERE id=?', u['agency_id'])
    new_key = None
    if request.method == 'POST':
        need(request, 'owner')
        f = await form(request)
        act = f.get('action')
        try:
            if act == 'vapi':
                db.update('agencies', {'id': agency['id']}, vapi_secret_enc=crypto.encrypt(f.get('vapi_secret', '').strip()) if f.get('vapi_secret', '').strip() else agency['vapi_secret_enc'],
                          vapi_api_key_enc=crypto.encrypt(f.get('vapi_key', '').strip()) if f.get('vapi_key', '').strip() else agency['vapi_api_key_enc'])
                flash(request, 'Vapi credentials saved (encrypted).')
            if act == 'retell':
                db.update('agencies', {'id': agency['id']}, retell_api_key_enc=crypto.encrypt(f.get('retell_key', '').strip()))
                flash(request, 'Retell API key saved (encrypted). It verifies webhooks and reads agent versions.')
            elif act == 'highlevel':
                db.update('agencies', {'id': agency['id']}, highlevel_token_enc=crypto.encrypt(f.get('hl_token', '').strip()))
                flash(request, 'HighLevel token saved (encrypted). Use read-only scopes only.')
            elif act == 'gate_secret':
                import base64
                db.update('agencies', {'id': agency['id']}, gate_secret_enc=crypto.encrypt(base64.b64encode(secrets.token_bytes(32)).decode()))
                flash(request, 'New gate secret created. Update it wherever your agents call the Lignd gate.')
            elif act == 'brand':
                col = (f.get('brand_color', '') or '').strip()
                if col and not re.fullmatch(r'#[0-9a-fA-F]{6}', col):
                    raise accounts.AccountError('Brand colour must be a hex value like #2B3A9B')
                logo = (f.get('brand_logo_url', '') or '').strip()
                if logo and not logo.startswith('https://'):
                    raise accounts.AccountError('Logo URL must start with https://')
                db.update('agencies', {'id': agency['id']}, brand_name=(f.get('brand_name', '') or '').strip()[:80] or None,
                          brand_color=col or None, brand_logo_url=logo[:400] or None)
                flash(request, 'Branding saved. Client pages and reports use it.')
            elif act == 'apikey':
                new_key = accounts.set_api_key(db, agency['id'])
            elif act == 'user':
                accounts.add_user(db, agency['id'], f.get('email', ''), f.get('name', ''), f.get('role', 'operator'), f.get('password', ''))
                flash(request, 'Teammate added.')
            elif act == 'invite':
                from .selfserve import send_invite
                raw = send_invite(db, agency, f.get('email', ''), f.get('role', 'operator'), u)
                request.session['invite_link'] = f"{config.PUBLIC_URL}/invite/{raw}"
                flash(request, f"Invitation sent to {f.get('email', '').strip().lower()}.")
            elif act == 'connect':
                cfg_text = (f.get('config') or '').strip()
                try:
                    cfg = json.loads(cfg_text) if cfg_text else {}
                except ValueError:
                    raise accounts.AccountError('The settings JSON is not valid JSON')
                if f.get('public_key', '').strip():
                    cfg['public_key'] = f['public_key'].strip()
                pconn.create(db, agency['id'], f.get('provider', ''), name=f.get('name', ''), secret=f.get('secret', ''),
                             config=cfg, actor=u['email'])
                flash(request, f"{providers.LABELS.get(f.get('provider'), 'Platform')} connected. Point its webhook at the URL shown.")
            elif act == 'disconnect':
                pconn.remove(db, agency['id'], int(f.get('conn_id') or 0), actor=u['email'])
                flash(request, 'Connection turned off. Its webhooks are now rejected.')
        except (accounts.AccountError, pconn.ConnectionError_, providers.IngestError) as e:
            flash(request, str(e), 'err')
        if not new_key:
            return back('/settings')
    invites = accounts.pending_invites(db, agency['id'])
    invite_link = request.session.pop('invite_link', None)
    users = db.all('SELECT * FROM users WHERE agency_id=?', agency['id'])
    keys = db.all('SELECT key_id, public_key, created_at FROM signing_keys WHERE agency_id=?', agency['id'])
    # what the platforms have actually sent: a webhook that is working perfectly while every call is dropped
    # for an unregistered agent id looks identical to silence from here, so show it
    hooks = db.all('SELECT * FROM webhook_events WHERE agency_id=? ORDER BY id DESC LIMIT 20', agency['id'])
    hook_counts = {r['outcome']: r['n'] for r in db.all(
        'SELECT outcome, COUNT(*) AS n FROM webhook_events WHERE agency_id=? GROUP BY outcome', agency['id'])}
    hb = db.one("SELECT * FROM heartbeats WHERE name='worker'")
    return render(request, 'settings.html', {'agency': agency, 'users': users, 'keys': keys, 'new_key': new_key, 'invites': invites, 'invite_link': invite_link,
                                             'hooks': hooks, 'hook_counts': hook_counts,
                                             'webhook': f"{config.PUBLIC_URL}/webhooks/retell/{agency['webhook_key']}",
                                             'hb': hb, 'has_retell': bool(agency['retell_api_key_enc']), 'has_vapi': bool(agency['vapi_secret_enc']), 'vapi_webhook': f"{config.PUBLIC_URL}/webhooks/vapi/{agency['webhook_key']}",
                                             'has_hl': bool(agency['highlevel_token_enc']),
                                             'gate_secret': crypto.decrypt(agency['gate_secret_enc']) if agency.get('gate_secret_enc') else None,
                                             'gate_generic': f"{config.PUBLIC_URL}/gate/generic/{agency['webhook_key']}",
                                             'gate_vocode': f"{config.PUBLIC_URL}/gate/vocode/{agency['webhook_key']}",
                                             'connections': pconn.listing(db, agency['id']),
                                             'adapters': providers.REGISTRY,
                                             'ingest_base': f"{config.PUBLIC_URL}/ingest",
                                             'webhook_key': agency['webhook_key']})


# ----------------------------------------------------------------- dashboards
async def dashboard_page(request: Request):
    """The agency's morning view: money at risk, the kept-promise trend, cases, platform health, coverage, benchmarks."""
    u = need(request)
    days = max(7, min(90, int(request.query_params.get('days') or 30)))
    from . import onboarding
    db = get_db()
    d = dashboards.agency_dashboard(db, u['agency_id'], days)
    setup = onboarding.progress(db, db.one('SELECT * FROM agencies WHERE id=?', u['agency_id']))
    return render(request, 'dashboard.html', {'d': d, 'days': days, 'chart': dashboards.chart_svg(d['series']), 'setup': setup})


async def ops_page(request: Request):
    """Lignd staff only: every agency, delivery and worker health, precision, the network."""
    u = need(request)
    if not dashboards.is_staff(u):
        raise HTTPException(404)
    days = max(7, min(90, int(request.query_params.get('days') or 30)))
    o = dashboards.staff_console(get_db(), days)
    o.update(worker.health_status(get_db()))
    o.update(dashboards.staff_business(get_db(), days))
    return render(request, 'ops.html', {'o': o, 'days': days, 'chart': dashboards.chart_svg(o['series'])})


# ----------------------------------------------------------------- agency roll-up
async def agency_rollup_page(request: Request):
    u = need(request)
    db = get_db()
    days = max(1, min(90, int(request.query_params.get('days') or 30)))
    return render(request, 'agency.html', {'r': reports.agency_rollup(db, u['agency_id'], days), 'days': days})


async def client_share(request: Request):
    """Turn the client's own scorecard page on or off. The link is the agency's to hand over."""
    u = need(request, 'operator')
    cid = int(request.path_params['id'])
    owned('clients', cid, u)
    f = await form(request)
    db = get_db()
    if f.get('action') == 'revoke':
        db.update('clients', {'id': cid}, share_token=None)
        flash(request, 'Client link turned off.')
        return back(f'/clients/{cid}')
    tok = secrets.token_urlsafe(18)
    db.update('clients', {'id': cid}, share_token=crypto.token_hash(tok))
    flash(request, f'Client link: {config.PUBLIC_URL}/c/{tok} — it shows promises kept and issues found, nothing internal.')
    return back(f'/clients/{cid}')


async def client_value(request: Request):
    """What one booking is worth at this location, used for the money figures."""
    u = need(request, 'operator')
    cid = int(request.path_params['id'])
    owned('clients', cid, u)
    f = await form(request)
    try:
        dollars = float((f.get('avg_job_value') or '0').replace(',', '').replace('$', ''))
        if not 0 <= dollars <= 100000:
            raise ValueError
    except ValueError:
        flash(request, 'Give the average booking value as a number of dollars.', 'err')
        return back(f'/clients/{cid}')
    get_db().update('clients', {'id': cid}, avg_job_value_cents=int(round(dollars * 100)) or None)
    flash(request, 'Saved. Reports price this location at $%s a booking.' % f'{dollars:,.0f}')
    return back(f'/clients/{cid}')


async def client_mode(request: Request):
    """Change one location between off, shadow and enforce, keeping the rest of its gate settings.

    Enforce is refused straight from here when the client has never run in shadow: blocking live calls on a
    manifest nobody has watched is how an agency breaks a client's phone line on day one.
    """
    u = need(request, 'owner')
    db = get_db()
    c = owned('clients', int(request.path_params['id']), u)
    f = await form(request)
    mode = f.get('mode', '')
    if mode not in gate.MODES:
        flash(request, 'Pick off, shadow or enforce.', 'err')
        return back(f.get('back') or '/agency')
    cfg = gate.config_for(c)
    if mode == 'enforce' and cfg['mode'] == 'off':
        flash(request, f"{c['name']}: run it in shadow first. Enforce from the client page once you have seen "
                       'what it would have blocked.', 'err')
        return back(f.get('back') or '/agency')
    if mode == 'enforce':
        try:
            routes.check_enforce(db, c)
        except routes.CoverageError as e:
            flash(request, f"{c['name']}: {e}", 'err')
            return back(f.get('back') or '/agency')
    cfg['mode'] = mode
    db.update('clients', {'id': c['id']}, gate_config=dumps(gate.validate_config(cfg)))
    db.insert('audit_log', agency_id=c['agency_id'], actor=u['email'], action='gate.mode', entity='client',
              entity_id=str(c['id']), detail=dumps({'mode': mode, 'from': 'rollup'}), at=iso(now()))
    flash(request, {'off': f"{c['name']}: gate off.",
                    'shadow': f"{c['name']}: shadow mode. Every tool call is checked and logged, nothing is blocked.",
                    'enforce': f"{c['name']}: enforcing. Actions outside the approved manifest are now blocked."}[mode])
    return back(f.get('back') or '/agency')


async def client_portal(request: Request):
    """The agency's own client, reading their own scorecard. No login, no internal vocabulary."""
    db = get_db()
    c = db.one('SELECT * FROM clients WHERE share_token=?', crypto.token_hash(request.path_params['token']))
    if not c:
        raise HTTPException(404)
    days = max(1, min(90, int(request.query_params.get('days') or 30)))
    sc = reports.client_scorecard(db, c['id'], days)
    return templates.TemplateResponse(request, 'portal.html', {'request': request, 's': sc, 'days': days})


# ----------------------------------------------------------------- webhook
async def _handle_webhook(agency, body: bytes, sig: str | None) -> dict:
    db = get_db()
    key = crypto.decrypt(agency['retell_api_key_enc'])
    if not retell.verify_signature(body, key or '', sig):
        db.insert('webhook_events', agency_id=agency['id'], event=None, call_id=None, signature_ok=0, outcome='bad_signature', received_at=iso(now()))
        return {'status': 'rejected', 'reason': 'invalid signature', '_code': 401}
    try:
        payload = json.loads(body)
    except ValueError:
        return {'status': 'rejected', 'reason': 'invalid json', '_code': 400}
    return pipeline.ingest(db, agency['id'], payload)


async def ingest_provider(request: Request):
    """v2.2: one way in for every voice platform with an adapter (HighLevel Voice AI, ElevenLabs, Synthflow, Bland,
    the Lignd call format, field-mapped platforms). Retell and Vapi keep their own endpoints."""
    body = await request.body()
    db = get_db()
    agency = db.one('SELECT * FROM agencies WHERE webhook_key=?', request.path_params['key'])
    if not agency:
        return JSONResponse({'error': 'unknown endpoint'}, 404)
    provider = request.path_params['provider'].lower()
    if provider == 'retell':
        res = await _handle_webhook(agency, body, request.headers.get('x-retell-signature'))
        return JSONResponse(res, res.pop('_code', 200))
    if provider == 'vapi':
        return await webhook_vapi(request)
    headers = dict(request.headers)
    if request.query_params.get('s'):            # URL-secret connections (Retell agent-level webhook trial)
        headers['x-lignd-url-secret'] = request.query_params['s']
    code, res = pconn.receive(db, agency, provider, body, headers)
    return JSONResponse(res, code)


async def webhook_vapi(request: Request):
    """Vapi server URL. Auth: Bearer / X-Vapi-Secret / HMAC x-signature, all against the agency's Vapi secret."""
    body = await request.body()
    if len(body) > 5_000_000:
        return JSONResponse({'error': 'too large'}, 413)
    db = get_db()
    agency = db.one('SELECT * FROM agencies WHERE webhook_key=?', request.path_params['key'])
    if not agency:
        return JSONResponse({'error': 'unknown endpoint'}, 404)
    if not vapi.verify(dict(request.headers), body, crypto.decrypt(agency['vapi_secret_enc']) if agency['vapi_secret_enc'] else None):
        db.insert('webhook_events', agency_id=agency['id'], event=None, call_id=None, signature_ok=0, outcome='bad_signature', received_at=iso(now()))
        return JSONResponse({'status': 'rejected', 'reason': 'invalid credentials'}, 401)
    try:
        payload = vapi.to_ingest_payload(json.loads(body))
    except (ValueError, AttributeError):
        return JSONResponse({'status': 'rejected', 'reason': 'invalid json'}, 400)
    res = pipeline.ingest(db, agency['id'], payload, source='vapi')
    return JSONResponse(res, 200 if res.get('status') != 'rejected' else 400)


async def _gate(request: Request, platform: str):
    body = await request.body()
    if len(body) > 1_000_000:
        return JSONResponse({'error': 'too large'}, 413)
    db = get_db()
    agency = db.one('SELECT * FROM agencies WHERE webhook_key=?', request.path_params['key'])
    if not agency:
        return JSONResponse({'error': 'unknown endpoint'}, 404)
    gsec = crypto.decrypt(agency['gate_secret_enc']) if agency.get('gate_secret_enc') else None
    if platform == 'retell':
        ok = retell.verify_signature(body, crypto.decrypt(agency['retell_api_key_enc']) or '', request.headers.get('x-retell-signature'))
    elif platform == 'vapi':
        ok = vapi.verify(dict(request.headers), body, crypto.decrypt(agency['vapi_secret_enc']) if agency['vapi_secret_enc'] else None)
    elif platform == 'vocode':
        ok = gate.verify_vocode(dict(request.headers), body, gsec)
    else:
        ok = gate.verify_bearer(dict(request.headers), gsec)
    if not ok:
        return JSONResponse({'error': 'invalid signature'}, 401)
    try:
        payload = json.loads(body)
    except ValueError:
        return JSONResponse({'error': 'invalid json'}, 400)
    code, out = gate.handle(db, agency, platform, payload, body, dict(request.headers), tool_hint=request.query_params.get('tool'),
                            query=dict(request.query_params))
    return JSONResponse(out, code)


async def gate_retell(request: Request):
    """Retell custom-function URL. Allowed calls are forwarded to the agency's tool server; blocked ones never happen."""
    return await _gate(request, 'retell')


async def gate_generic(request: Request):
    """Lignd's own tool-call protocol (Pipecat, LiveKit, Bolna, Sarvam and anything that can call a URL). Bearer: the gate secret."""
    return await _gate(request, 'generic')


async def gate_vocode(request: Request):
    """Vocode external actions, signed with x-vocode-signature using the gate secret."""
    return await _gate(request, 'vocode')


async def gate_vapi(request: Request):
    """Vapi tool server URL (tool-calls messages)."""
    return await _gate(request, 'vapi')


# ----------------------------------------------------------------- plugin
def _plugin_agency(request: Request):
    """The agency behind a plugin URL, if the bearer token is its gate secret."""
    agency = get_db().one('SELECT * FROM agencies WHERE webhook_key=?', request.path_params['key'])
    if not agency:
        return None, JSONResponse({'error': 'unknown endpoint'}, 404)
    gsec = crypto.decrypt(agency['gate_secret_enc']) if agency.get('gate_secret_enc') else None
    if not gate.verify_bearer(dict(request.headers), gsec):
        return None, JSONResponse({'error': 'invalid secret'}, 401)
    return agency, None


async def plugin_manifest(request: Request):
    """The signed manifest in force for one agent, for the plugin to download and cache. Bearer: the gate secret."""
    agency, err = _plugin_agency(request)
    if err:
        return err
    db = get_db()
    c = pluginmod.client_for(db, agency, request.query_params.get('agent_id'))
    if not c:
        return JSONResponse({'error': 'agent not registered to a client in Lignd'}, 404)
    try:
        b = pluginmod.bundle(db, c)
    except pluginmod.PluginError as e:
        return JSONResponse({'error': str(e)}, 409)
    etag = f'"{b["manifest"]["sha256"]}:{b["settings"]["mode"]}:{b["settings"]["fail"]}:{b["settings"]["unknown_tools"]}"'
    if request.headers.get('if-none-match') == etag:
        return Response(status_code=304, headers={'etag': etag})
    return JSONResponse(b, headers={'etag': etag, 'cache-control': 'no-store'})


async def plugin_report(request: Request):
    """Decisions the plugin made inside the company's app. Bearer: the gate secret."""
    agency, err = _plugin_agency(request)
    if err:
        return err
    body = await request.body()
    if len(body) > 1_000_000:
        return JSONResponse({'error': 'too large'}, 413)
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError
    except ValueError:
        return JSONResponse({'error': 'invalid json'}, 400)
    try:
        return JSONResponse(pluginmod.record(get_db(), agency, payload))
    except pluginmod.PluginError as e:
        return JSONResponse({'error': str(e)}, 400)


async def client_plugin_file(request: Request):
    """Download the signed manifest file for the plugin."""
    u = need(request, 'operator')
    c = owned('clients', int(request.path_params['id']), u)
    try:
        b = pluginmod.bundle(get_db(), c)
    except pluginmod.PluginError as e:
        flash(request, str(e), 'err')
        return back(f"/clients/{c['id']}#plugin")
    name = re.sub(r'[^a-z0-9]+', '-', c['name'].lower()).strip('-') or 'client'
    return Response(json.dumps(b, indent=2, ensure_ascii=False), media_type='application/json',
                    headers={'content-disposition': f'attachment; filename="{name}.lignd.json"'})


async def client_agent(request: Request):
    """Set the agent's tools and prompt by pasting them (for agents Lignd cannot read from Retell or Vapi)."""
    u = need(request, 'operator')
    c = owned('clients', int(request.path_params['id']), u)
    f = await form(request)
    db = get_db()
    if c['is_sandbox']:
        flash(request, 'Sandbox clients use the built-in agent snapshot.', 'warn')
        return back(f"/clients/{c['id']}#plugin")
    try:
        tools = pluginmod.read_tools(f.get('tools') or '')
    except (pluginmod.PluginError, ValueError) as e:
        flash(request, str(e) if isinstance(e, pluginmod.PluginError) else 'The tool list is not valid JSON.', 'err')
        return back(f"/clients/{c['id']}#plugin")
    old = loads(c['agent_snapshot'], {}) or {}
    hist = old.get('history') or {}
    ver = str(max([int(k) for k in hist if str(k).isdigit()] or [0]) + 1)
    snap = {'version': ver, 'prompt': (f.get('prompt') or '')[:60000], 'tools': tools, 'source': 'plugin'}
    hist[ver] = dict(snap)
    snap['history'] = hist
    snap['trial_line'] = old.get('trial_line')
    db.update('clients', {'id': c['id']}, agent_snapshot=dumps(snap))
    flash(request, f'Agent v{ver} saved ({len(tools)} tools). Next: draft the manifest from it.')
    return back(f"/clients/{c['id']}#plugin")


async def webhook(request: Request):
    body = await request.body()
    if len(body) > 5_000_000:
        return JSONResponse({'error': 'too large'}, 413)
    agency = get_db().one('SELECT * FROM agencies WHERE webhook_key=?', request.path_params['key'])
    if not agency:
        return JSONResponse({'error': 'unknown endpoint'}, 404)
    res = await _handle_webhook(agency, body, request.headers.get('x-retell-signature'))
    code = res.pop('_code', 200)
    return JSONResponse(res, code)


# --------------------------------------------------------------------- API
def api_agency(request: Request):
    auth = request.headers.get('authorization', '')
    a = accounts.agency_by_api_key(get_db(), auth[7:] if auth.lower().startswith('bearer ') else '')
    if not a:
        raise HTTPException(401, 'Bad API key')
    return a


async def api_findings(request: Request):
    a = api_agency(request)
    rows = _finding_rows(get_db(), a['id'], limit=500)
    return JSONResponse([{'id': r['id'], 'client': r['client_name'], 'type': r['type'], 'state': r['state'], 'severity': r['severity'],
                          'reason': r['reason'], 'manifest_version': r['manifest_version'], 'manifest_sha256': r['manifest_sha256'],
                          'agent_version': r['agent_version'], 'agent_changed': bool(r['agent_changed']),
                          'call_id': r['retell_call_id'], 'case_status': r['case_status']} for r in rows])


async def api_recheck(request: Request):
    a = api_agency(request)
    db = get_db()
    f = db.one("SELECT * FROM findings WHERE id=? AND agency_id=? AND type='booking'", int(request.path_params['id']), a['id'])
    if not f:
        raise HTTPException(404)
    with db.tx():
        out = verify.check(db, f['id'], 'manual', actor='api')
    return JSONResponse({'id': out['id'], 'state': out['state'], 'reason': out['reason']})


async def health(request: Request):
    status = worker.health_status(get_db())
    return JSONResponse(status, 200 if status['worker'] == 'ok' else 503)


async def live(request: Request):
    get_db().val('SELECT 1')
    return JSONResponse({'web': 'ok'})


async def http_error(request: Request, exc: HTTPException):
    if exc.status_code == 303:
        return RedirectResponse(exc.headers['Location'], 303)
    if request.url.path.startswith(('/api/', '/webhooks/', '/gate/')):
        return JSONResponse({'error': exc.detail}, exc.status_code)
    return render(request, 'error.html', {'code': exc.status_code, 'detail': exc.detail}, exc.status_code)


async def security_headers(request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'DENY')
    resp.headers.setdefault('Referrer-Policy', 'same-origin')
    if not request.url.path.startswith('/static'):
        resp.headers.setdefault('Cache-Control', 'no-store')
    return resp


def create_app() -> Starlette:
    from starlette.middleware.base import BaseHTTPMiddleware
    routes = [
        Route('/', inbox), Route('/dashboard', dashboard_page), Route('/ops', ops_page), Route('/login', login, methods=['GET', 'POST']), Route('/signup', signup, methods=['GET', 'POST']),
        Route('/logout', logout, methods=['POST']), Route('/demo', demo_login, methods=['POST']),
        Route('/findings', findings_queue), Route('/findings/{id:int}', finding_detail),
        Route('/findings/{id:int}/recheck', finding_recheck, methods=['POST']),
        Route('/findings/{id:int}/review', finding_review, methods=['POST']), Route('/cases/{id:int}/act', case_act, methods=['POST']),
        Route('/calls/{id:int}', call_detail), Route('/calls/{id:int}/replay', call_replay, methods=['POST']),
        Route('/agency', agency_rollup_page),
        Route('/clients', clients_page, methods=['GET', 'POST']), Route('/clients/{id:int}', client_detail),
        Route('/clients/{id:int}/share', client_share, methods=['POST']),
        Route('/clients/{id:int}/value', client_value, methods=['POST']),
        Route('/clients/{id:int}/mode', client_mode, methods=['POST']),
        Route('/c/{token:str}', client_portal),
        Route('/clients/{id:int}/simulate', client_simulate, methods=['POST']), Route('/clients/{id:int}/sync', client_sync, methods=['POST']),
        Route('/clients/{id:int}/manifest', manifest_page), Route('/clients/{id:int}/drafts', draft_create, methods=['POST']),
        Route('/clients/{id:int}/autodraft', client_autodraft, methods=['POST']),
        Route('/clients/{id:int}/sweep', client_sweep, methods=['POST']),
        Route('/drafts/{id:int}/{action:str}', draft_action, methods=['POST']),
        Route('/clients/{id:int}/compare', manifest_compare), Route('/clients/{id:int}/integrity', integrity),
        Route('/clients/{id:int}/trials', trial_create, methods=['POST']), Route('/trials', trials_page),
        Route('/trials/{id:int}', trial_detail), Route('/trials/{id:int}/share', trial_share, methods=['POST']),
        Route('/t/{token:str}', trial_public), Route('/t/{token:str}/certificate', trial_certificate), Route('/approve/{token:str}', approve_public, methods=['GET', 'POST']),
        Route('/reports/{id:int}', report_page), Route('/reports/{id:int}/pdf', report_pdf),
        Route('/reports/{id:int}/exceptions.csv', report_exceptions),
        Route('/sandbox/{id:int}', sandbox_crm, methods=['GET', 'POST']), Route('/settings', settings_page, methods=['GET', 'POST']),
        Route('/webhooks/retell/{key:str}', webhook, methods=['POST']),
        Route('/webhooks/vapi/{key:str}', webhook_vapi, methods=['POST']),
        Route('/ingest/{provider:str}/{key:str}', ingest_provider, methods=['POST']),
        Route('/gate/retell/{key:str}', gate_retell, methods=['POST']), Route('/gate/vapi/{key:str}', gate_vapi, methods=['POST']),
        Route('/gate/generic/{key:str}', gate_generic, methods=['POST']), Route('/gate/vocode/{key:str}', gate_vocode, methods=['POST']),
        Route('/clients/{id:int}/gate', client_gate, methods=['POST']),
        Route('/clients/{id:int}/routes/exception', client_route_exception, methods=['POST']), Route('/clients/{id:int}/records', client_records, methods=['POST']),
        Route('/plugin/manifest/{key:str}', plugin_manifest), Route('/plugin/report/{key:str}', plugin_report, methods=['POST']),
        Route('/clients/{id:int}/plugin.json', client_plugin_file), Route('/clients/{id:int}/agent', client_agent, methods=['POST']),
        Route('/api/v1/findings', api_findings), Route('/api/v1/findings/{id:int}/recheck', api_recheck, methods=['POST']),
        Route('/health', health), Route('/live', live), Mount('/static', StaticFiles(directory=str(HERE / 'static')), name='static'),
    ]

    from . import selfserve
    routes = selfserve.ROUTES + routes

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app):
        get_db()
        if config.DEMO_MODE and config.flag('LIGND_SEED_ON_START', True):
            from . import seed
            seed.seed(get_db(), quiet=True)
        stop = worker.start_thread() if config.INLINE_WORKER else None
        recipient = os.environ.get('LIGND_WORKER_ALERT_EMAIL', '').strip()
        monitor = worker.start_health_monitor(recipient) if recipient else None
        try:
            yield
        finally:
            for thread_stop in (monitor, stop):
                if thread_stop:
                    thread_stop.set()

    app = Starlette(routes=routes, lifespan=lifespan, exception_handlers={HTTPException: http_error},
                    middleware=[Middleware(SessionMiddleware, secret_key=config.secret_key(), session_cookie='lignd_session',
                                           max_age=60 * 60 * 12, same_site='lax', https_only=config.SESSION_HTTPS_ONLY),
                                Middleware(BaseHTTPMiddleware, dispatch=security_headers)])
    return app


app = create_app()
