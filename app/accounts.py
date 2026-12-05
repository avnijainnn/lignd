"""Agencies, users and clients."""
from __future__ import annotations

from zoneinfo import ZoneInfo

from . import crypto
from .db import Database, dumps, iso, now, slugify
from .manifest import get_signing_key


class AccountError(ValueError):
    pass


def create_agency(db: Database, name: str, owner_email: str, owner_name: str, password: str, *, sandbox=False) -> int:
    if len(password) < 10:
        raise AccountError('Use a password of at least 10 characters')
    if not name.strip():
        raise AccountError('Enter your agency name')
    email = owner_email.strip().lower()
    if '@' not in email:
        raise AccountError('Enter a valid work email')
    if db.one('SELECT 1 FROM users WHERE email=?', email):
        raise AccountError('That email already has an account')
    base = slugify(name)
    slug, n = base, 1
    while db.one('SELECT 1 FROM agencies WHERE slug=?', slug):
        n += 1
        slug = f'{base}-{n}'
    with db.tx():
        from . import billing
        aid = db.insert('agencies', name=name.strip()[:120], slug=slug, webhook_key=crypto.token()[:32],
                        is_sandbox=1 if sandbox else 0, created_at=iso(now()), plan='sandbox' if sandbox else 'trial',
                        trial_ends_at=None if sandbox else iso(now() + billing.trial_length()), billing_email=email)
        db.insert('users', agency_id=aid, email=email, name=owner_name.strip()[:80] or email, role='owner',
                  pw_hash=crypto.hash_password(password), created_at=iso(now()))
        get_signing_key(db, aid)
    return aid


def add_user(db: Database, agency_id: int, email: str, name: str, role: str, password: str):
    if role not in ('owner', 'operator', 'viewer'):
        raise AccountError('Unknown role')
    if db.one('SELECT 1 FROM users WHERE email=?', email.strip().lower()):
        raise AccountError('That email already has an account')
    db.insert('users', agency_id=agency_id, email=email.strip().lower(), name=name.strip()[:80], role=role,
              pw_hash=crypto.hash_password(password), created_at=iso(now()))


def authenticate(db: Database, email: str, password: str):
    u = db.one('SELECT * FROM users WHERE email=?', (email or '').strip().lower())
    if u and crypto.check_password(password or '', u['pw_hash']):
        return u
    return None


def create_client(db: Database, agency_id: int, *, name: str, retell_agent_id: str, timezone: str, location_label='',
                  hl_location_id='', calendars=None, hl_token: str | None = None, sandbox=False, snapshot=None,
                  provider: str | None = None, vertical: str | None = None) -> int:
    if not name.strip() or not retell_agent_id.strip():
        raise AccountError('Client name and Retell agent ID are required')
    try:
        ZoneInfo(timezone)
    except Exception:
        raise AccountError('Unknown IANA timezone (e.g. America/Chicago)')
    if db.one('SELECT 1 FROM clients WHERE agency_id=? AND retell_agent_id=?', agency_id, retell_agent_id.strip()):
        raise AccountError('That Retell agent is already registered to a client')
    cals = calendars or []
    from .providers import ALL_PROVIDERS
    if provider is not None and provider not in ALL_PROVIDERS + ('plugin', 'phone_test'):
        raise AccountError('Unknown voice platform: ' + str(provider))
    from .dashboards import VERTICALS
    if vertical is not None and vertical not in VERTICALS:
        raise AccountError('Unknown business type')
    return db.insert('clients', provider=provider, vertical=vertical, agency_id=agency_id, name=name.strip()[:120], location_label=location_label[:120],
                     hl_location_id=hl_location_id.strip() or None, retell_agent_id=retell_agent_id.strip(), timezone=timezone,
                     calendars=dumps(cals), hl_token_enc=crypto.encrypt(hl_token) if hl_token else None,
                     connection_status='sandbox' if sandbox else 'not_tested', agent_snapshot=dumps(snapshot) if snapshot else None,
                     is_sandbox=1 if sandbox else 0, created_at=iso(now()))


def set_api_key(db: Database, agency_id: int) -> str:
    k = 'lignd_' + crypto.token()
    db.update('agencies', {'id': agency_id}, api_key_hash=crypto.token_hash(k))
    return k


def agency_by_api_key(db: Database, key: str):
    return db.one('SELECT * FROM agencies WHERE api_key_hash=?', crypto.token_hash(key)) if key else None


# ------------------------------------------------------------- v3: reset and invites
from datetime import timedelta  # noqa: E402

TOKEN_TTL = {'reset': timedelta(hours=2), 'invite': timedelta(days=7)}


def _issue(db: Database, purpose: str, agency_id: int, email: str, *, user_id=None, role=None, by='') -> str:
    raw = crypto.token()
    db.insert('auth_tokens', purpose=purpose, token_hash=crypto.token_hash(raw), agency_id=agency_id, user_id=user_id,
              email=email, role=role, expires_at=iso(now() + TOKEN_TTL[purpose]), created_by=by or None, created_at=iso(now()))
    return raw


def token_row(db: Database, purpose: str, raw: str):
    if not raw:
        return None
    r = db.one('SELECT * FROM auth_tokens WHERE purpose=? AND token_hash=?', purpose, crypto.token_hash(raw))
    if not r or r['used_at'] or r['expires_at'] < iso(now()):
        return None
    return r


def request_reset(db: Database, email: str) -> str | None:
    """A reset link for this email, or None if there is no such user. The caller shows the same message either way."""
    u = db.one('SELECT * FROM users WHERE email=?', (email or '').strip().lower())
    if not u:
        return None
    recent = db.val("SELECT COUNT(*) FROM auth_tokens WHERE purpose='reset' AND user_id=? AND created_at>?", u['id'],
                    iso(now() - timedelta(hours=1))) or 0
    if recent >= 3:             # stop the form being used to flood someone's inbox; the page says the same either way
        return None
    return _issue(db, 'reset', u['agency_id'], u['email'], user_id=u['id'])


def reset_password(db: Database, raw: str, password: str) -> dict:
    if len(password or '') < 10:
        raise AccountError('Use a password of at least 10 characters')
    with db.tx():
        r = token_row(db, 'reset', raw)
        if not r:
            raise AccountError('This reset link has expired or was already used. Ask for a new one.')
        db.one('SELECT id FROM users WHERE id=?' + (' FOR UPDATE' if db.kind == 'postgres' else ''), r['user_id'])
        if not token_row(db, 'reset', raw):
            raise AccountError('This reset link has expired or was already used. Ask for a new one.')
        db.run('UPDATE users SET pw_hash=?, session_version=session_version+1 WHERE id=?',
               crypto.hash_password(password), r['user_id'])
        db.run("UPDATE auth_tokens SET used_at=? WHERE user_id=? AND purpose='reset' AND used_at IS NULL", iso(now()), r['user_id'])
        db.run('DELETE FROM assurance_tokens WHERE user_id=?', r['user_id'])
    return db.one('SELECT * FROM users WHERE id=?', r['user_id'])


def invite(db: Database, agency_id: int, email: str, role: str, by: str) -> str:
    email = (email or '').strip().lower()
    if '@' not in email:
        raise AccountError('Enter a valid email')
    if role not in ('owner', 'operator', 'viewer'):
        raise AccountError('Unknown role')
    if db.one('SELECT 1 FROM users WHERE email=?', email):
        raise AccountError('That email already has an account')
    return _issue(db, 'invite', agency_id, email, role=role, by=by)


def accept_invite(db: Database, raw: str, name: str, password: str) -> dict:
    if len(password or '') < 10:
        raise AccountError('Use a password of at least 10 characters')
    with db.tx():
        r = token_row(db, 'invite', raw)
        if not r:
            raise AccountError('This invitation has expired or was already used. Ask your agency owner for a new one.')
        if db.one('SELECT 1 FROM users WHERE email=?', r['email']):
            raise AccountError('That email already has an account. Sign in instead.')
        uid = db.insert('users', agency_id=r['agency_id'], email=r['email'], name=(name or '').strip()[:80] or r['email'],
                        role=r['role'] or 'operator', pw_hash=crypto.hash_password(password), created_at=iso(now()))
        db.update('auth_tokens', {'id': r['id']}, used_at=iso(now()))
    return db.one('SELECT * FROM users WHERE id=?', uid)


def pending_invites(db: Database, agency_id: int) -> list:
    return db.all("SELECT * FROM auth_tokens WHERE purpose='invite' AND agency_id=? AND used_at IS NULL AND expires_at>? ORDER BY id DESC",
                  agency_id, iso(now()))
