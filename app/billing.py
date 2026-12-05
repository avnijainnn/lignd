"""Free trial, per-location subscription, and Stripe.

Every new agency gets LIGND_TRIAL_DAYS (default 14) with everything switched on. After that it needs an active
subscription, priced per monitored location (a client that is not sandbox data and not a phone test), or Lignd
staff can extend the trial or comp the account from the staff console.

When a trial has ended with no subscription, calls are still received and logged in webhook_events (so the agency can
see its platform is connected) but not stored or checked: pipeline.ingest answers {"status": "paused"}. Trial calls (Lignd's own test
calls) are never paused.

Stripe, without the SDK (plain HTTPS + form encoding):
    LIGND_STRIPE_SECRET_KEY      sk_live_... / sk_test_...
    LIGND_STRIPE_PRICE_ID        a recurring price, per unit (= per location) per month
    LIGND_STRIPE_WEBHOOK_SECRET  whsec_...  (endpoint: /billing/stripe-webhook)
    LIGND_PRICE_PER_LOCATION     display price in the app, e.g. 49  (Stripe's price is what is charged)
With no Stripe key the app still works: the billing page says payments are not set up on this server, and staff can
comp or extend accounts by hand.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import timedelta
from urllib.parse import urlencode

from . import config
from . import http as httpx
from .db import Database, dumps, iso, now, parse_iso

STRIPE_API = 'https://api.stripe.com/v1'
ACTIVE = ('active', 'trialing')                    # Stripe subscription statuses that allow checking
GRACE = ('past_due',)                              # still allowed, with a warning, while Stripe retries the card


class BillingError(ValueError):
    pass


def trial_length() -> timedelta:
    try:
        return timedelta(days=max(1, int(config.env('LIGND_TRIAL_DAYS', '14'))))
    except ValueError:
        return timedelta(days=14)


def price_per_location() -> int:
    try:
        return int(float(config.env('LIGND_PRICE_PER_LOCATION', '49')))
    except ValueError:
        return 49


def stripe_key() -> str:
    return config.env('LIGND_STRIPE_SECRET_KEY', '')


def stripe_ready() -> bool:
    return bool(stripe_key() and config.env('LIGND_STRIPE_PRICE_ID', ''))


def locations(db: Database, agency_id: int) -> int:
    """Billable locations: real clients, not sandbox data and not phone tests."""
    return db.val("SELECT COUNT(*) FROM clients WHERE agency_id=? AND COALESCE(is_sandbox,0)=0 AND COALESCE(provider,'')<>'phone_test'",
                  agency_id) or 0


def status(db: Database, agency) -> dict:
    """What the agency's plan allows right now, and what to tell it.

    state: sandbox | comped | active | past_due | trial | expired
    """
    a = agency if isinstance(agency, dict) or hasattr(agency, 'get') else db.one('SELECT * FROM agencies WHERE id=?', agency)
    plan, sub = a.get('plan') or 'trial', a.get('subscription_status')
    if a.get('is_sandbox') or plan == 'sandbox':
        return {'state': 'sandbox', 'allowed': True, 'label': 'Sandbox', 'days_left': None}
    if plan == 'comped':
        return {'state': 'comped', 'allowed': True, 'label': 'Complimentary', 'days_left': None}
    if sub in ACTIVE:
        return {'state': 'active', 'allowed': True, 'label': 'Subscribed', 'days_left': None}
    if sub in GRACE:
        return {'state': 'past_due', 'allowed': True, 'label': 'Payment failed: update your card', 'days_left': None}
    ends = parse_iso(a['trial_ends_at']) if a.get('trial_ends_at') else None
    if ends and ends > now():
        left = max(0, (ends - now()).days + (1 if (ends - now()).seconds else 0))
        return {'state': 'trial', 'allowed': True, 'label': f'Free trial: {left} day{"s" if left != 1 else ""} left',
                'days_left': left, 'ends_at': a['trial_ends_at']}
    return {'state': 'expired', 'allowed': False, 'label': 'Trial ended: calls are not being checked', 'days_left': 0,
            'ends_at': a.get('trial_ends_at')}


def processing_allowed(db: Database, agency_id: int, source: str = '') -> bool:
    if source == 'trial':
        return True
    a = db.one('SELECT * FROM agencies WHERE id=?', agency_id)
    return bool(a) and status(db, a)['allowed']


def extend_trial(db: Database, agency_id: int, days: int, actor: str):
    a = db.one('SELECT * FROM agencies WHERE id=?', agency_id)
    base = max(now(), parse_iso(a['trial_ends_at'])) if a.get('trial_ends_at') else now()
    db.update('agencies', {'id': agency_id}, trial_ends_at=iso(base + timedelta(days=days)),
              plan='trial' if a.get('plan') not in ('comped',) else a['plan'])
    _audit(db, agency_id, actor, 'billing.extend_trial', {'days': days})


def set_comped(db: Database, agency_id: int, on: bool, actor: str):
    db.update('agencies', {'id': agency_id}, plan='comped' if on else 'trial')
    _audit(db, agency_id, actor, 'billing.comp' if on else 'billing.uncomp', {})


def _audit(db, agency_id, actor, action, detail):
    db.insert('audit_log', agency_id=agency_id, actor=actor or 'lignd', action=action, entity='agency', entity_id=str(agency_id),
              detail=dumps(detail), at=iso(now()))


# ------------------------------------------------------------------ Stripe
def _flatten(d: dict, prefix='') -> list[tuple[str, str]]:
    out = []
    for k, v in d.items():
        key = f'{prefix}[{k}]' if prefix else k
        if isinstance(v, dict):
            out += _flatten(v, key)
        elif isinstance(v, list):
            for i, x in enumerate(v):
                out += _flatten(x, f'{key}[{i}]') if isinstance(x, dict) else [(f'{key}[{i}]', str(x))]
        elif v is not None:
            out.append((key, str(v).lower() if isinstance(v, bool) else str(v)))
    return out


def _stripe(method: str, path: str, data: dict | None = None) -> dict:
    if not stripe_key():
        raise BillingError('Payments are not set up on this server yet.')
    headers = {'Authorization': f'Bearer {stripe_key()}', 'Content-Type': 'application/x-www-form-urlencoded'}
    try:
        if method == 'GET':
            r = httpx.get(STRIPE_API + path, headers=headers, timeout=20)
            code, text = r.status_code, r.text
        else:
            code, text = httpx.post_raw(STRIPE_API + path, urlencode(_flatten(data or {})).encode(), headers, 20)
    except Exception as e:
        raise BillingError(f'Could not reach Stripe ({type(e).__name__}). Try again in a minute.')
    try:
        body = json.loads(text or '{}')
    except ValueError:
        body = {}
    if code >= 400:
        raise BillingError((body.get('error') or {}).get('message') or f'Stripe error {code}')
    return body


def checkout_url(db: Database, agency: dict, email: str) -> str:
    """A Stripe Checkout page for a per-location subscription. Quantity = current locations (at least 1)."""
    if not stripe_ready():
        raise BillingError('Payments are not set up on this server yet. Contact Lignd to subscribe.')
    qty = max(1, locations(db, agency['id']))
    data = {'mode': 'subscription', 'client_reference_id': str(agency['id']),
            'success_url': config.PUBLIC_URL + '/billing?done=1', 'cancel_url': config.PUBLIC_URL + '/billing',
            'line_items': [{'price': config.env('LIGND_STRIPE_PRICE_ID'), 'quantity': qty}],
            'allow_promotion_codes': True, 'metadata': {'agency_id': agency['id']},
            'subscription_data': {'metadata': {'agency_id': agency['id']}}}
    if agency.get('stripe_customer_id'):
        data['customer'] = agency['stripe_customer_id']
    else:
        data['customer_email'] = agency.get('billing_email') or email
    return _stripe('POST', '/checkout/sessions', data)['url']


def portal_url(agency: dict) -> str:
    if not agency.get('stripe_customer_id'):
        raise BillingError('No subscription yet.')
    return _stripe('POST', '/billing_portal/sessions', {'customer': agency['stripe_customer_id'],
                                                      'return_url': config.PUBLIC_URL + '/billing'})['url']


def sync_quantity(db: Database, agency_id: int) -> bool:
    """Keep the subscription's quantity equal to the number of locations. Best effort: never blocks adding a client."""
    a = db.one('SELECT * FROM agencies WHERE id=?', agency_id)
    if not (a and a.get('stripe_subscription_id') and stripe_ready() and a.get('subscription_status') in ACTIVE + GRACE):
        return False
    qty = max(1, locations(db, agency_id))
    if qty == (a.get('paid_locations') or 0):
        return True
    try:
        sub = _stripe('GET', f"/subscriptions/{a['stripe_subscription_id']}")
        item = sub['items']['data'][0]['id']
        _stripe('POST', f"/subscriptions/{a['stripe_subscription_id']}", {'items': [{'id': item, 'quantity': qty}],
                                                                         'proration_behavior': 'create_prorations'})
        db.update('agencies', {'id': agency_id}, paid_locations=qty)
        return True
    except (BillingError, KeyError, IndexError):
        return False


def verify_webhook(raw: bytes, header: str | None, secret: str | None = None, tolerance_s: int = 300) -> bool:
    """Stripe-Signature: t=<unix>,v1=<hex HMAC-SHA256 of "t.body">."""
    secret = secret if secret is not None else config.env('LIGND_STRIPE_WEBHOOK_SECRET', '')
    if not (secret and header):
        return False
    parts = {}
    for kv in header.split(','):
        k, _, v = kv.strip().partition('=')
        parts.setdefault(k, []).append(v)
    try:
        ts = int(parts.get('t', ['0'])[0])
    except ValueError:
        return False
    if abs(time.time() - ts) > tolerance_s:
        return False
    want = hmac.new(secret.encode(), f'{ts}.'.encode() + raw, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(want, v) for v in parts.get('v1', []))


def handle_event(db: Database, event: dict) -> str:
    """Apply one verified Stripe event. Idempotent on the event id."""
    eid, typ = event.get('id'), event.get('type') or ''
    obj = (event.get('data') or {}).get('object') or {}
    if eid and db.one('SELECT 1 FROM billing_events WHERE stripe_event_id=?', eid):
        return 'duplicate'
    meta = obj.get('metadata') or {}
    aid = meta.get('agency_id') or obj.get('client_reference_id')
    if not aid and obj.get('customer'):
        aid = db.val('SELECT id FROM agencies WHERE stripe_customer_id=?', obj['customer'])
    try:
        aid = int(aid) if aid else None
    except (TypeError, ValueError):
        aid = None
    outcome = 'ignored'
    if aid and db.one('SELECT 1 FROM agencies WHERE id=?', aid):
        if typ == 'checkout.session.completed':
            db.update('agencies', {'id': aid}, stripe_customer_id=obj.get('customer'), stripe_subscription_id=obj.get('subscription'),
                      subscription_status='active', plan='paid')
            outcome = 'subscribed'
        elif typ in ('customer.subscription.created', 'customer.subscription.updated', 'customer.subscription.deleted'):
            st = 'canceled' if typ.endswith('deleted') else obj.get('status')
            qty = None
            try:
                qty = obj['items']['data'][0]['quantity']
            except (KeyError, IndexError, TypeError):
                pass
            db.update('agencies', {'id': aid}, stripe_subscription_id=obj.get('id'), subscription_status=st,
                      stripe_customer_id=obj.get('customer'), paid_locations=qty,
                      plan='paid' if st in ACTIVE + GRACE else 'trial')
            outcome = f'subscription_{st}'
        elif typ == 'invoice.payment_failed':
            db.update('agencies', {'id': aid}, subscription_status='past_due')
            outcome = 'payment_failed'
        elif typ == 'invoice.paid':
            a = db.one('SELECT subscription_status FROM agencies WHERE id=?', aid)
            if a['subscription_status'] == 'past_due':
                db.update('agencies', {'id': aid}, subscription_status='active')
            outcome = 'paid'
    db.insert('billing_events', agency_id=aid, stripe_event_id=eid, type=typ[:80],
              detail=json.dumps({'outcome': outcome})[:2000], received_at=iso(now()))
    return outcome


def revenue(db: Database) -> dict:
    """For the staff console: accounts by state and monthly recurring revenue at the display price."""
    counts = {k: 0 for k in ('trial', 'expired', 'active', 'past_due', 'comped')}
    mrr = 0
    for a in db.all('SELECT * FROM agencies WHERE COALESCE(is_sandbox,0)=0'):
        st = status(db, a)['state']
        if st in counts:
            counts[st] += 1
        if st in ('active', 'past_due'):
            mrr += (a.get('paid_locations') or locations(db, a['id']) or 1) * price_per_location()
    return {'counts': counts, 'mrr': mrr, 'price': price_per_location()}
