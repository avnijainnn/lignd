"""'Connect' buttons for record systems: sign in and approve read-only access instead of pasting a token.

Supported: Google Calendar, HubSpot, Salesforce, HighLevel. Each needs an OAuth app registered once by Lignd (see
DEPLOY.md) with the redirect URI   <LIGND_PUBLIC_URL>/oauth/callback/<provider>   and its id and secret in:

    LIGND_OAUTH_GOOGLE_CLIENT_ID / _SECRET
    LIGND_OAUTH_HUBSPOT_CLIENT_ID / _SECRET
    LIGND_OAUTH_SALESFORCE_CLIENT_ID / _SECRET   (LIGND_OAUTH_SALESFORCE_LOGIN_URL for sandboxes)
    LIGND_OAUTH_HIGHLEVEL_CLIENT_ID / _SECRET

A provider without its id and secret simply shows the paste-a-token form, as before. Calendly, Cal.com, Open
Dental and NexHealth only issue API keys, so they always use the form.

Tokens are stored encrypted in the client's record settings, with the refresh token, and refreshed shortly before
they expire (ensure_fresh, called before every read). Only read scopes are requested.
"""
from __future__ import annotations

import hmac
import json
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from . import config, crypto
from . import http as httpx
from .db import Database, dumps, iso, now, parse_iso

PROVIDERS = {
    'google': {
        'label': 'Google Calendar', 'system': 'google_calendar',
        'auth': 'https://accounts.google.com/o/oauth2/v2/auth', 'token': 'https://oauth2.googleapis.com/token',
        'scope': 'https://www.googleapis.com/auth/calendar.events.readonly https://www.googleapis.com/auth/calendar.readonly',
        'extra': {'access_type': 'offline', 'prompt': 'consent', 'include_granted_scopes': 'true'},
    },
    'hubspot': {
        'label': 'HubSpot', 'system': 'hubspot',
        'auth': 'https://app.hubspot.com/oauth/authorize', 'token': 'https://api.hubapi.com/oauth/v1/token',
        'scope': 'oauth crm.objects.contacts.read crm.objects.appointments.read',
        'optional_scope': 'crm.objects.deals.read',
        'extra': {},
    },
    'salesforce': {
        'label': 'Salesforce', 'system': 'salesforce',
        'auth': '{login}/services/oauth2/authorize', 'token': '{login}/services/oauth2/token',
        'scope': 'api refresh_token', 'extra': {'prompt': 'consent'},
    },
    'highlevel': {
        'label': 'HighLevel', 'system': 'highlevel',
        'auth': 'https://marketplace.gohighlevel.com/oauth/chooselocation', 'token': 'https://services.leadconnectorhq.com/oauth/token',
        'scope': ('calendars.readonly calendars/events.readonly contacts.readonly conversations.readonly '
                  'conversations/message.readonly locations.readonly'),
        'extra': {}, 'token_form': {'user_type': 'Location'},
    },
}
# which button goes with which system of record
FOR_SYSTEM = {v['system']: k for k, v in PROVIDERS.items()}


class OAuthError(ValueError):
    pass


def _env(provider: str, what: str) -> str:
    return config.env(f'LIGND_OAUTH_{provider.upper()}_{what}', '')


def available(provider: str) -> bool:
    return provider in PROVIDERS and bool(_env(provider, 'CLIENT_ID') and _env(provider, 'CLIENT_SECRET'))


def enabled_systems() -> dict:
    """{system_of_record: provider} for every Connect button this server can show."""
    return {v['system']: k for k, v in PROVIDERS.items() if available(k)}


def _url(provider: str, kind: str) -> str:
    login = (_env('salesforce', 'LOGIN_URL') or 'https://login.salesforce.com').rstrip('/')
    return PROVIDERS[provider][kind].format(login=login)


def redirect_uri(provider: str) -> str:
    return f'{config.PUBLIC_URL}/oauth/callback/{provider}'


def _sign(data: str) -> str:
    return hmac.new(config.secret_key().encode(), data.encode(), 'sha256').hexdigest()[:32]


STATE_TTL_S = 3600


def make_state(client_id: int, provider: str, user_id: int) -> str:
    nonce = f'{int(now().timestamp())}-{secrets.token_urlsafe(9)}'
    body = f'{client_id}.{provider}.{user_id}.{nonce}'
    return f'{body}.{_sign(body)}'


def read_state(state: str, provider: str) -> tuple[int, int]:
    try:
        cid, prov, uid, nonce, sig = (state or '').split('.')
    except ValueError:
        raise OAuthError('The sign-in link was not valid. Start again from the client page.')
    if prov != provider or not hmac.compare_digest(sig, _sign(f'{cid}.{prov}.{uid}.{nonce}')):
        raise OAuthError('The sign-in link was not valid. Start again from the client page.')
    try:
        issued = int(nonce.split('-', 1)[0])
    except ValueError:
        raise OAuthError('The sign-in link was not valid. Start again from the client page.')
    if now().timestamp() - issued > STATE_TTL_S:
        raise OAuthError('The sign-in took too long and expired. Start again from the client page.')
    return int(cid), int(uid)


def authorize_url(provider: str, state: str) -> str:
    if not available(provider):
        raise OAuthError(f'{PROVIDERS.get(provider, {}).get("label", provider)} sign-in is not set up on this server. Paste a token instead.')
    p = PROVIDERS[provider]
    q = {'client_id': _env(provider, 'CLIENT_ID'), 'redirect_uri': redirect_uri(provider), 'response_type': 'code',
         'scope': p['scope'], 'state': state, **p['extra']}
    if p.get('optional_scope'):
        q['optional_scope'] = p['optional_scope']
    return _url(provider, 'auth') + '?' + urlencode(q)


def _token_request(provider: str, form: dict) -> dict:
    p = PROVIDERS[provider]
    body = {**form, 'client_id': _env(provider, 'CLIENT_ID'), 'client_secret': _env(provider, 'CLIENT_SECRET'), **p.get('token_form', {})}
    try:
        code, text = httpx.post_raw(_url(provider, 'token'), urlencode(body).encode(),
                                    {'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'}, 20)
    except Exception as e:
        raise OAuthError(f'Could not reach {p["label"]} ({type(e).__name__}).')
    try:
        j = json.loads(text or '{}')
    except ValueError:
        j = {}
    if code >= 400 or not j.get('access_token'):
        raise OAuthError(f'{p["label"]} refused the sign-in: {j.get("error_description") or j.get("error") or code}')
    return j


def exchange(provider: str, code: str) -> dict:
    return _token_request(provider, {'grant_type': 'authorization_code', 'code': code, 'redirect_uri': redirect_uri(provider)})


def _expiry(tok: dict) -> str:
    try:
        secs = int(tok.get('expires_in') or 3600)
    except (TypeError, ValueError):
        secs = 3600
    return iso(now() + timedelta(seconds=secs))


def store(db: Database, client: dict, provider: str, tok: dict, actor: str, *, refreshed: bool = False) -> dict:
    """Save the tokens on the client as its system of record. Returns the updated client row."""
    p = PROVIDERS[provider]
    from .integrations.records import record_config
    old = record_config(client)
    oauth = {'provider': provider, 'expires_at': _expiry(tok),
             'refresh_enc': crypto.encrypt(tok['refresh_token']) if tok.get('refresh_token') else
             (old.get('oauth') or {}).get('refresh_enc')}
    cfg = {'system': p['system'], 'oauth': oauth}
    if provider == 'google':
        cfg['calendar_id'] = old.get('calendar_id') if old.get('system') == 'google_calendar' and old.get('calendar_id') else 'primary'
    if provider == 'salesforce':
        cfg['instance_url'] = tok.get('instance_url') or old.get('instance_url')
    upd = {}
    if provider == 'highlevel':
        upd['hl_token_enc'] = crypto.encrypt(tok['access_token'])
        if tok.get('locationId'):
            upd['hl_location_id'] = tok['locationId']
    else:
        cfg['token_enc'] = crypto.encrypt(tok['access_token'])
    if not refreshed:
        upd.update(connection_status='not_tested', setup_probe=None, setup_started_at=iso(now()))
    db.update('clients', {'id': client['id']}, record_config=dumps(cfg), **upd)
    if refreshed:
        return db.one('SELECT * FROM clients WHERE id=?', client['id'])
    db.insert('audit_log', agency_id=client['agency_id'], actor=actor, action='records.oauth_connected', entity='client',
              entity_id=str(client['id']), detail=dumps({'provider': provider}), at=iso(now()))
    return db.one('SELECT * FROM clients WHERE id=?', client['id'])


def ensure_fresh(db: Database, client: dict) -> dict:
    """Refresh the access token if it expires within two minutes. Returns the (possibly updated) client row."""
    from .integrations.records import record_config
    cfg = record_config(client)
    o = cfg.get('oauth') or {}
    if not o.get('provider') or not o.get('refresh_enc') or not available(o['provider']):
        return client
    try:
        if o.get('expires_at') and parse_iso(o['expires_at']) > now() + timedelta(minutes=2):
            return client
    except (TypeError, ValueError):
        pass
    tok = _token_request(o['provider'], {'grant_type': 'refresh_token', 'refresh_token': crypto.decrypt(o['refresh_enc'])})
    if not tok.get('refresh_token'):
        tok['refresh_token'] = crypto.decrypt(o['refresh_enc'])     # Google and Salesforce keep the old one
    return store(db, client, o['provider'], tok, 'lignd:refresh', refreshed=True)
