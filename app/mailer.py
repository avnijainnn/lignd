"""Outgoing email: password resets, team invites, approval links, alerts, trial reminders.

Set LIGND_SMTP_URL to send for real, e.g.
    smtp://USER:PASSWORD@smtp.postmarkapp.com:587      (STARTTLS)
    smtps://USER:PASSWORD@smtp.sendgrid.net:465        (TLS from the start)
and LIGND_MAIL_FROM ("Lignd <hello@lignd.com>").

Every message is also written to the outbox table, so staff can see what went out (or would have, on a server with
no SMTP configured) in the staff console. Sending never raises into the request that triggered it: a mail failure is
recorded as status 'failed' with the error.
"""
from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import unquote, urlparse

from . import config
from .db import Database, iso, now


def smtp_url() -> str:
    return config.env('LIGND_SMTP_URL', '')


def mail_from() -> str:
    return config.env('LIGND_MAIL_FROM', 'Lignd <no-reply@lignd.local>')


def configured() -> bool:
    return bool(smtp_url())


def _send_smtp(to: str, subject: str, body: str):
    u = urlparse(smtp_url())
    host, port = u.hostname, u.port or (465 if u.scheme == 'smtps' else 587)
    msg = EmailMessage()
    msg['From'], msg['To'], msg['Subject'] = mail_from(), to, subject
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if u.scheme == 'smtps':
        s = smtplib.SMTP_SSL(host, port, context=ctx, timeout=15)
    else:
        s = smtplib.SMTP(host, port, timeout=15)
        s.starttls(context=ctx)
    try:
        if u.username:
            s.login(unquote(u.username), unquote(u.password or ''))
        s.send_message(msg)
    finally:
        s.quit()


def _deliver(outbox_id: int, to: str, subject: str, body: str):
    """Runs in a background thread: talk to the SMTP server, then record the result on the outbox row."""
    from .db import get_db
    status, err = 'sent', None
    try:
        _send_smtp(to, subject, body)
    except Exception as e:
        status, err = 'failed', f'{type(e).__name__}: {e}'[:300]
    import time
    for _ in range(10):        # the row may belong to a transaction that has not committed yet: wait for it
        try:
            if get_db().run('UPDATE outbox SET status=?, error=? WHERE id=?', status, err, outbox_id).rowcount:
                return
        except Exception:  # pragma: no cover - never crash the thread
            pass
        time.sleep(1)


def send(db: Database, to: str, subject: str, body: str, *, kind: str, agency_id: int | None = None) -> str:
    """Send (or log) one plain-text email. Returns the outbox status: sending | logged | failed.

    The SMTP conversation happens in a background thread, so a slow or unreachable mail server never holds up the
    request (or the webhook) that triggered the email. Call this after any database transaction has committed.
    """
    to = (to or '').strip()
    if not to or '@' not in to:
        return 'failed'
    status = 'sending' if configured() else 'logged'
    oid = db.insert('outbox', agency_id=agency_id, to_addr=to[:200], subject=subject[:200], body=body[:8000], kind=kind[:40],
                    status=status, error=None, created_at=iso(now()))
    if status == 'sending':
        import threading
        threading.Thread(target=_deliver, args=(oid, to, subject, body), daemon=True, name='lignd-mail').start()
    return status


FOOTER = '\n\n—\nLignd checks that your voice agents kept their promises.\n'


def link(path: str) -> str:
    return config.PUBLIC_URL + path
