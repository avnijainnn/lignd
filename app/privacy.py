"""Data handling for anything that leaves Lignd (Architecture v2, privacy and data governance).

Three rules:
  1. Storage keeps what verification needs. Pipeline redaction removes common card number, one-time code and SSN
     patterns. The stored provider payload is redacted, encrypted in webhook_inbox and purged after the client's
     retention period (purge_raw_payloads). The separate call evidence and observations remain in the audit trail.
  2. An outside model sees only redacted text. Phone numbers, email addresses, street addresses and the
     storage-level identifiers are replaced with typed placeholders before the request is built. Dates,
     times, prices and service names are kept, because they are what the model is asked to read.
  3. Each client decides. clients.external_models is 'redacted' (default), 'off' (rules only, nothing sent)
     or 'full' (send unredacted text; only for a client that has agreed to it in writing).

What this module cannot do: reliably remove personal names from free speech. A caller who says "this is
Maria Lopez" keeps that in the redacted text. Clients that cannot accept that should use 'off'.
"""
from __future__ import annotations

import re
from datetime import timedelta

from .db import Database, iso, now

MODES = ('redacted', 'off', 'full')
DEFAULT_RETENTION_DAYS = 30

EMAIL = re.compile(r'\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b')
# 7+ digits with the usual separators; deliberately does not match clock times ("10:30") or prices ("$89")
PHONE = re.compile(r'(?<![\w$])(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)')
STREET = re.compile(r'\b\d{1,6}\s+(?:[A-Z][a-z]+\s){1,3}(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|Drive|Dr|Court|Ct|Way|Place|Pl)\b\.?')
ZIP = re.compile(r'\b\d{5}(?:-\d{4})\b')


def redact_external(text: str) -> str:
    """Text as an outside model may see it."""
    from .pipeline import redact
    s = redact(str(text or ''))
    s = EMAIL.sub('[email]', s)
    s = STREET.sub('[address]', s)
    s = PHONE.sub('[phone]', s)
    return ZIP.sub('[zip]', s)


def redact_turns(turns: list[dict]) -> list[dict]:
    return [dict(t, text=redact_external(t.get('text', ''))) for t in turns or []]


def external_mode(client: dict | None) -> str:
    m = ((client or {}).get('external_models') or 'redacted').lower()
    return m if m in MODES else 'redacted'


def purge_raw_payloads(db: Database, *, default_days: int = DEFAULT_RETENTION_DAYS) -> int:
    """Drop encrypted raw payloads older than each client's retention period. The hash, ids and state stay,
    so dedupe and the audit trail survive; the provider's raw body does not."""
    n = 0
    rows = db.all("""SELECT w.id, w.received_at, c.retention_days FROM webhook_inbox w
                     LEFT JOIN calls k ON k.id=w.call_id LEFT JOIN clients c ON c.id=k.client_id
                     WHERE w.payload_enc IS NOT NULL""")
    for r in rows:
        days = r['retention_days'] or default_days
        if r['received_at'] and r['received_at'] < iso(now() - timedelta(days=days)):
            db.update('webhook_inbox', {'id': r['id']}, payload_enc=None, purged_at=iso(now()))
            n += 1
    return n
