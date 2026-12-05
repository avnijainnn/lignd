"""Self-serve screens: setup wizard, phone test, billing, password reset, invitations, Connect buttons, test line.

Kept apart from web.py so the agency-facing onboarding flow reads in one place. Uses web.py's helpers (session
user, CSRF-checked forms, render, flash) and is mounted ahead of web.py's routes.
"""
from __future__ import annotations

import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

from . import accounts, assurance, billing, config, crypto, dashboards, mailer, oauth, onboarding, phonetest, providers
from .db import dumps, get_db, iso, now
from .providers import connections as pconn
from .web import back, flash, form, need, owned, render, sign_in, user

TIMEZONES = ['America/New_York', 'America/Chicago', 'America/Denver', 'America/Phoenix', 'America/Los_Angeles',
             'America/Anchorage', 'Pacific/Honolulu', 'America/Toronto', 'America/Vancouver', 'Europe/London',
             'Europe/Dublin', 'Europe/Berlin', 'Australia/Sydney', 'Asia/Kolkata', 'Asia/Dubai', 'UTC']


def _agency(u):
    return get_db().one('SELECT * FROM agencies WHERE id=?', u['agency_id'])


# ----------------------------------------------------------------- setup wizard
async def setup_home(request: Request):
    u = need(request)
    db = get_db()
    a = _agency(u)
    return render(request, 'setup.html', {'view': 'home', 'agency': a, 'platforms': onboarding.PLATFORMS, 'order': onboarding.ORDER,
                                          'progress': onboarding.progress(db, a), 'phone_live': phonetest.live_ready()})


async def setup_platform(request: Request):
    u = need(request)
    db = get_db()
    a = _agency(u)
    p = request.path_params['platform']
    if p not in onboarding.PLATFORMS:
        raise HTTPException(404)
    if request.method == 'POST':
        need(request, 'owner')
        f = await form(request)
        try:
            onboarding.connect(db, a, p, secret=f.get('secret', ''), actor=u['email'])
            flash(request, f"{onboarding.PLATFORMS[p]['label']} connected. Now make a test call.")
        except (pconn.ConnectionError_, providers.IngestError) as e:
            flash(request, str(e), 'err')
        return back(f'/setup/platform/{p}')
    a = _agency(u)
    cur = onboarding.current(db, a, p)
    info = onboarding.PLATFORMS[p]
    url = onboarding.endpoint(a, p, (cur or {}).get('secret'))
    secret = (cur or {}).get('secret') if info['secret'] == 'lignd' else None
    steps = [s.format(url=url, secret=secret or '(created when you press Connect)', days=onboarding.trial_link_days()) for s in info['steps']]
    return render(request, 'setup.html', {'view': 'platform', 'agency': a, 'p': p, 'info': info, 'cur': cur, 'url': url,
                                          'secret': secret, 'steps': steps, 'delivery': onboarding.delivery(db, a['id']),
                                          'progress': onboarding.progress(db, a)})


async def setup_client(request: Request):
    u = need(request)
    db = get_db()
    a = _agency(u)
    platform = a.get('platform') or 'retell'
    client_provider = 'retell' if platform == 'retell_url' else platform
    if request.method == 'POST':
        need(request, 'operator')
        f = await form(request)
        try:
            cid = accounts.create_client(db, a['id'], name=f.get('name', ''), retell_agent_id=f.get('agent_id', ''),
                                         timezone=f.get('timezone') or 'America/New_York', provider=client_provider,
                                         vertical=f.get('vertical') or None, calendars=[])
            await run_in_threadpool(billing.sync_quantity, db, a['id'])
            flash(request, 'Client added. Make a test call to the agent.')
            return back(f'/setup/waiting?client_id={cid}')
        except accounts.AccountError as e:
            flash(request, str(e), 'err')
            return back('/setup/client')
    d = onboarding.delivery(db, a['id'])
    adapter = providers.REGISTRY.get(platform)
    hint = adapter.agent_id_hint if adapter else {'retell': 'Retell agent ID (agent_…)', 'vapi': 'Vapi assistant ID'}.get(platform, 'Agent ID')
    return render(request, 'setup.html', {'view': 'client', 'agency': a, 'hint': hint, 'prefill': d['unknown_agent'] or '',
                                          'timezones': TIMEZONES, 'verticals': dashboards.VERTICALS,
                                          'progress': onboarding.progress(db, a), 'platform_label': onboarding.PLATFORMS.get(platform, {}).get('label', platform)})


def _setup_client(request, choices, u):
    selected = request.query_params.get('client_id')
    if selected is not None:
        if not selected.isascii() or not selected.isdigit() or len(selected) > 16:
            raise HTTPException(404)
        c = owned('clients', int(selected), u)
        if c['provider'] == 'phone_test':
            raise HTTPException(404)
        return c
    return choices[0] if choices else None


async def setup_waiting(request: Request):
    u = need(request)
    db = get_db()
    a = _agency(u)
    choices = onboarding.setup_clients(db, a['id'])
    c = _setup_client(request, choices, u)
    if not c:
        return back('/setup/client')
    target = f"/setup/waiting?client_id={c['id']}"
    if request.method == 'POST':
        need(request, 'operator')
        fields = await form(request)
        if fields.get('action') in ('save', 'save_google'):
            need(request, 'owner')
            tz = str(fields.get('timezone') or '').strip()
            try:
                ZoneInfo(tz)
            except (ValueError, ZoneInfoNotFoundError):
                flash(request, 'Choose a valid IANA timezone.', 'err')
                return back(target)
            old = c.j('record_config', {}) or {'system': 'highlevel'}
            secret = str(fields.get('hl_token') or '').strip()
            location = c['hl_location_id']
            updates = {}
            if fields['action'] == 'save_google':
                calendar = str(fields.get('google_calendar_id') or '').strip()
                if c['is_sandbox'] or not re.fullmatch(r'[A-Za-z0-9_+@.\-]{1,300}', calendar):
                    flash(request, 'Enter a valid Google Calendar ID.', 'err')
                    return back(target)
                calendars = [calendar]
                cfg = dict(old) if old.get('system') == 'google_calendar' else {'system': 'google_calendar'}
                cfg['calendar_id'] = calendar
            else:
                location = str(fields.get('hl_location_id') or '').strip() or None
                calendars = list(dict.fromkeys(v for v in re.split(r'[,\s]+', str(fields.get('calendars') or '').strip()) if v))
                if len(calendars) > 100 or any(not re.fullmatch(r'[A-Za-z0-9_\-]{1,128}', v)
                                               for v in calendars + ([location] if location else [])):
                    flash(request, 'Enter valid HighLevel location and calendar IDs.', 'err')
                    return back(target)
                cfg = dict(old) if old.get('system') == 'highlevel' else {'system': 'highlevel'}
                if secret:
                    updates['hl_token_enc'] = crypto.encrypt(secret)
            if (location, sorted(calendars), tz, cfg) != (c['hl_location_id'], sorted(onboarding.calendar_ids(c)), c['timezone'], old) or updates:
                existing = {i['id']: i for i in c.j('calendars', []) if isinstance(i, dict) and i.get('id')}
                for i in (c.j('setup_probe', {}) or {}).get('available_calendars', []):
                    existing.setdefault(i['id'], i)
                with db.tx():
                    db.update('clients', {'id': c['id']}, hl_location_id=location, record_config=dumps(cfg),
                              calendars=dumps([existing.get(v, {'id': v}) for v in calendars]), timezone=tz, **updates,
                              setup_probe=None, setup_started_at=iso(now()), connection_status='not_tested',
                              connection_checked_at=None, connection_error=None)
                    db.insert('audit_log', agency_id=c['agency_id'], actor=u['email'], action='setup.scope_updated',
                              entity='client', entity_id=str(c['id']), detail=dumps({'location': location, 'calendars': calendars,
                              'timezone': tz, 'system': cfg['system']}), at=iso(now()))
                flash(request, 'Saved the client connection.')
        elif fields.get('action') == 'probe':
            await run_in_threadpool(onboarding.client_diagnostic, db, c, probe=True)
        else:
            raise HTTPException(400, 'Choose a setup action.')
        return back(target)
    return render(request, 'setup.html', {'view': 'waiting', 'agency': a, 'selected': c, 'choices': choices,
                                          'diagnostic': onboarding.client_diagnostic(db, c), 'google_oauth': oauth.available('google')})


async def setup_status(request: Request):
    u = need(request)
    if 'client_id' in request.query_params:
        c = _setup_client(request, [], u)
        return JSONResponse(onboarding.client_diagnostic(get_db(), c))
    d = onboarding.delivery(get_db(), u['agency_id'])
    return JSONResponse({'received': d['received'], 'call': d['call'], 'events': d['events'][:5], 'unknown_agent': d['unknown_agent']})


# ----------------------------------------------------------------- private assurance skill
async def assurance_access(request: Request):
    u = need(request, 'operator')
    db = get_db()
    c = owned('clients', request.path_params['id'], u)
    secret = None
    if request.method == 'POST':
        fields = await form(request)
        if fields.get('action') == 'issue':
            try:
                secret, _ = assurance.issue_token(db, c, u)
            except assurance.AssuranceError as e:
                raise HTTPException(403, str(e))
        elif fields.get('action') == 'revoke':
            assurance.revoke_token(db, c, u)
            flash(request, 'Private skill token revoked.')
            return back(f"/clients/{c['id']}/assurance")
        else:
            raise HTTPException(400, 'Choose a token action.')
    expiry = db.val('SELECT expires_at FROM assurance_tokens WHERE client_id=? AND user_id=? AND agency_id=? AND expires_at>?',
                    c['id'], u['id'], u['agency_id'], iso(now()))
    return render(request, 'assurance_access.html', {'c': c, 'secret': secret, 'expiry': expiry})


def _assurance_client(request):
    db = get_db()
    header = request.headers.get('authorization', '')
    scope = assurance.token_scope(db, header[7:] if header.lower().startswith('bearer ') else '')
    if not scope:
        raise HTTPException(401, 'A valid private skill token is required.')
    requested = request.path_params.get('id')
    if requested is not None and requested != scope['client_id']:
        raise HTTPException(404, 'Client not found.')
    client = db.one('SELECT * FROM clients WHERE id=? AND agency_id=?', scope['client_id'], scope['agency_id'])
    if not client:
        raise HTTPException(404, 'Client not found.')
    return db, client, scope


async def assurance_clients_api(request: Request):
    _, client, _ = _assurance_client(request)
    return JSONResponse({'clients': [{'id': client['id'], 'name': client['name'], 'sandbox': bool(client['is_sandbox'])}]})


async def assurance_setup_api(request: Request):
    db, client, _ = _assurance_client(request)
    result = await run_in_threadpool(onboarding.client_diagnostic, db, client, probe=request.method == 'POST')
    return JSONResponse(result)


async def assurance_audit_api(request: Request):
    db, client, _ = _assurance_client(request)
    q = request.query_params
    try:
        days, limit = int(q.get('days', '30')), int(q.get('limit', '25'))
        before = int(q['before_id']) if 'before_id' in q else None
        if before is not None and not 0 < before < 2 ** 63:
            raise ValueError()
        return JSONResponse(assurance.audit(db, client, days=days, limit=limit, before_id=before))
    except assurance.AssuranceError as e:
        raise HTTPException(400, str(e))
    except ValueError:
        raise HTTPException(400, 'Invalid period, page size or cursor.')


async def assurance_finding_api(request: Request):
    db, client, scope = _assurance_client(request)
    fid = request.path_params['finding_id']
    if not 0 < fid < 2 ** 63:
        raise HTTPException(404, 'Finding not found.')
    if request.method == 'POST':
        try:
            result = await run_in_threadpool(assurance.recheck, db, client, fid, f"{scope['name']} (skill)", external=True)
        except assurance.AssuranceError as e:
            raise HTTPException(409, str(e))
    else:
        f = assurance.finding(db, client, fid)
        result = assurance.evidence(db, client, f, external=True) if f else None
    if result is None:
        raise HTTPException(404, 'Finding not found.')
    return JSONResponse(result)


# ----------------------------------------------------------------- phone test
async def try_page(request: Request):
    u = need(request)
    db = get_db()
    a = _agency(u)
    err, f = None, {}
    if request.method == 'POST':
        need(request, 'operator')
        f = await form(request)
        for k in ('days',):
            if isinstance(f.get(k), str):
                f[k] = [f[k]]
        try:
            phonetest.start(db, a['id'], f, by=u['name'], staff=dashboards.is_staff(u))
            flash(request, 'Test started. Results appear below as each call finishes.' if phonetest.live_ready() else
                  'Test started against Lignd\'s simulated agent (the live test line is not configured on this server).')
            return back('/try')
        except (phonetest.PhoneTestError, accounts.AccountError) as e:
            err = str(e)
    tests = phonetest.listing(db, a['id'])
    return render(request, 'try.html', {'agency': a, 'tests': tests, 'error': err, 'f': f, 'live': phonetest.live_ready(),
                                        'timezones': TIMEZONES, 'verticals': dashboards.VERTICALS, 'days': ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']},
                  400 if err else 200)


async def testline_webhook(request: Request):
    code, res = phonetest.receive_testline(get_db(), await request.body(), request.headers.get('x-retell-signature'))
    return JSONResponse(res, code)


# ----------------------------------------------------------------- billing
async def billing_page(request: Request):
    u = need(request)
    db = get_db()
    a = _agency(u)
    st = billing.status(db, a)
    events = db.all('SELECT * FROM billing_events WHERE agency_id=? ORDER BY id DESC LIMIT 10', a['id'])
    return render(request, 'billing.html', {'agency': a, 'st': st, 'locations': billing.locations(db, a['id']),
                                            'price': billing.price_per_location(), 'ready': billing.stripe_ready(),
                                            'events': events, 'done': request.query_params.get('done')})


async def billing_checkout(request: Request):
    u = need(request, 'owner')
    await form(request)
    try:
        url = await run_in_threadpool(billing.checkout_url, get_db(), _agency(u), u['email'])
        return RedirectResponse(url, status_code=303)
    except billing.BillingError as e:
        flash(request, str(e), 'err')
        return back('/billing')


async def billing_portal(request: Request):
    u = need(request, 'owner')
    await form(request)
    try:
        url = await run_in_threadpool(billing.portal_url, _agency(u))
        return RedirectResponse(url, status_code=303)
    except billing.BillingError as e:
        flash(request, str(e), 'err')
        return back('/billing')


async def stripe_webhook(request: Request):
    raw = await request.body()
    if not billing.verify_webhook(raw, request.headers.get('stripe-signature')):
        return JSONResponse({'error': 'invalid signature'}, 400)
    try:
        ev = json.loads(raw)
    except ValueError:
        return JSONResponse({'error': 'invalid json'}, 400)
    return JSONResponse({'result': billing.handle_event(get_db(), ev)})


# ----------------------------------------------------------------- password reset, invitations
async def forgot(request: Request):
    sent = False
    if request.method == 'POST':
        f = await form(request)
        db = get_db()
        raw = accounts.request_reset(db, f.get('email', ''))
        if raw:
            u = db.one('SELECT * FROM users WHERE email=?', f.get('email', '').strip().lower())
            mailer.send(db, u['email'], 'Reset your Lignd password',
                        f"Hi {u['name']},\n\nUse this link to choose a new password. It works once, for 2 hours:\n"
                        f"{mailer.link('/reset/' + raw)}\n\nIf you did not ask for this, ignore this email." + mailer.FOOTER,
                        kind='reset', agency_id=u['agency_id'])
        sent = True
    return render(request, 'auth_simple.html', {'view': 'forgot', 'sent': sent})


async def reset(request: Request):
    raw = request.path_params['token']
    db = get_db()
    if request.method == 'POST':
        f = await form(request)
        try:
            u = accounts.reset_password(db, raw, f.get('password', ''))
            sign_in(request, u)
            flash(request, 'Password changed. You are signed in.')
            return back('/')
        except accounts.AccountError as e:
            return render(request, 'auth_simple.html', {'view': 'reset', 'error': str(e)}, 400)
    if not accounts.token_row(db, 'reset', raw):
        return render(request, 'auth_simple.html', {'view': 'reset', 'error': 'This reset link has expired or was already used.', 'dead': True}, 400)
    return render(request, 'auth_simple.html', {'view': 'reset'})


async def invite_accept(request: Request):
    raw = request.path_params['token']
    db = get_db()
    r = accounts.token_row(db, 'invite', raw)
    if request.method == 'POST':
        f = await form(request)
        try:
            u = accounts.accept_invite(db, raw, f.get('name', ''), f.get('password', ''))
            sign_in(request, u)
            flash(request, 'Welcome to Lignd.')
            return back('/')
        except accounts.AccountError as e:
            return render(request, 'auth_simple.html', {'view': 'invite', 'error': str(e), 'inv': r}, 400)
    if not r:
        return render(request, 'auth_simple.html', {'view': 'invite', 'error': 'This invitation has expired or was already used.', 'dead': True}, 400)
    agency = db.one('SELECT name FROM agencies WHERE id=?', r['agency_id'])
    return render(request, 'auth_simple.html', {'view': 'invite', 'inv': r, 'agency_name': agency['name']})


def send_invite(db, agency, email: str, role: str, by_user) -> str:
    raw = accounts.invite(db, agency['id'], email, role, by_user['email'])
    mailer.send(db, email, f"{by_user['name']} invited you to {agency['name']} on Lignd",
                f"{by_user['name']} added you to {agency['name']} on Lignd as {role}.\n\n"
                f"Accept the invitation and choose a password (link valid for 7 days):\n{mailer.link('/invite/' + raw)}" + mailer.FOOTER,
                kind='invite', agency_id=agency['id'])
    return raw


def send_welcome(db, agency_id: int, u) -> None:
    st = billing.status(db, agency_id)
    mailer.send(db, u['email'], 'Welcome to Lignd: three steps to your first checked call',
                f"Hi {u['name']},\n\nYour {billing.trial_length().days}-day free trial has started ({st['label']}).\n\n"
                f"1. Connect your voice platform: {mailer.link('/setup')}\n"
                f"2. Add one client business and make a test call.\n"
                f"3. Connect that business's calendar (read-only) so Lignd can check bookings landed.\n\n"
                f"No keys handy? Run a phone test with just your agent's number: {mailer.link('/try')}" + mailer.FOOTER,
                kind='welcome', agency_id=agency_id)


# ----------------------------------------------------------------- Connect buttons
async def connect_start(request: Request):
    u = need(request, 'owner')
    c = owned('clients', int(request.path_params['id']), u)
    p = request.path_params['provider']
    try:
        return RedirectResponse(oauth.authorize_url(p, oauth.make_state(c['id'], p, u['id'])), status_code=303)
    except oauth.OAuthError as e:
        flash(request, str(e), 'err')
        return back(f"/clients/{c['id']}#records")


async def connect_callback(request: Request):
    p = request.path_params['provider']
    if p not in oauth.PROVIDERS:
        raise HTTPException(404)
    u = need(request, 'owner')
    db = get_db()
    try:
        if request.query_params.get('error'):
            raise oauth.OAuthError(f"{oauth.PROVIDERS[p]['label']} sign-in was cancelled.")
        cid, uid = oauth.read_state(request.query_params.get('state', ''), p)
        if uid != u['id']:
            raise oauth.OAuthError('Sign in as the same Lignd user who started the connection.')
        c = owned('clients', cid, u)
        tok = await run_in_threadpool(oauth.exchange, p, request.query_params.get('code', ''))
        c = oauth.store(db, c, p, tok, u['email'])
    except oauth.OAuthError as e:
        flash(request, str(e), 'err')
        return back('/clients')
    from .integrations.highlevel import CRMError, crm_for
    try:
        await run_in_threadpool(lambda: crm_for(db, c).ping())
        db.update('clients', {'id': c['id']}, connection_status='connected', connection_checked_at=iso(now()), connection_error=None)
        flash(request, f"Connected to {oauth.PROVIDERS[p]['label']} (read-only).")
    except CRMError as e:
        db.update('clients', {'id': c['id']}, connection_status='error', connection_error=str(e)[:200], connection_checked_at=iso(now()))
        flash(request, f"Signed in, but the first read failed: {e}", 'err')
    if p == 'google':
        return back(f"/setup/waiting?client_id={c['id']}")
    return back(f"/clients/{c['id']}#records")


# ----------------------------------------------------------------- staff actions
async def ops_agency(request: Request):
    u = need(request)
    if not dashboards.is_staff(u):
        raise HTTPException(404)
    f = await form(request)
    aid = int(request.path_params['id'])
    db = get_db()
    if not db.one('SELECT 1 FROM agencies WHERE id=?', aid):
        raise HTTPException(404)
    act = f.get('action')
    if act == 'extend':
        billing.extend_trial(db, aid, int(f.get('days') or 14), u['email'])
        flash(request, 'Trial extended.')
    elif act == 'comp':
        billing.set_comped(db, aid, True, u['email'])
        flash(request, 'Account comped.')
    elif act == 'uncomp':
        billing.set_comped(db, aid, False, u['email'])
        flash(request, 'Comp removed; the account is back on trial or its subscription.')
    return back('/ops#accounts')


ROUTES = [
    Route('/setup', setup_home), Route('/setup/platform/{platform:str}', setup_platform, methods=['GET', 'POST']),
    Route('/setup/client', setup_client, methods=['GET', 'POST']), Route('/setup/waiting', setup_waiting, methods=['GET', 'POST']),
    Route('/setup/status.json', setup_status),
    Route('/clients/{id:int}/assurance', assurance_access, methods=['GET', 'POST']),
    Route('/api/v1/assurance/clients', assurance_clients_api),
    Route('/api/v1/assurance/clients/{id:int}/setup', assurance_setup_api, methods=['GET', 'POST']),
    Route('/api/v1/assurance/clients/{id:int}/appointments', assurance_audit_api),
    Route('/api/v1/assurance/clients/{id:int}/findings/{finding_id:int}', assurance_finding_api, methods=['GET', 'POST']),
    Route('/try', try_page, methods=['GET', 'POST']), Route('/webhooks/testline', testline_webhook, methods=['POST']),
    Route('/billing', billing_page), Route('/billing/checkout', billing_checkout, methods=['POST']),
    Route('/billing/portal', billing_portal, methods=['POST']), Route('/billing/stripe-webhook', stripe_webhook, methods=['POST']),
    Route('/forgot', forgot, methods=['GET', 'POST']), Route('/reset/{token:str}', reset, methods=['GET', 'POST']),
    Route('/invite/{token:str}', invite_accept, methods=['GET', 'POST']),
    Route('/clients/{id:int}/connect/{provider:str}', connect_start), Route('/oauth/callback/{provider:str}', connect_callback),
    Route('/ops/agencies/{id:int}', ops_agency, methods=['POST']),
]
