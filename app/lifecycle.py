"""Hourly housekeeping run by the worker: trial reminders, and a nudge for agencies stuck in setup.

Each email is sent at most once per agency (the outbox is the record of what was sent).
"""
from __future__ import annotations

from datetime import timedelta

from . import billing, mailer, onboarding
from .db import Database, iso, now, parse_iso


def _sent(db: Database, agency_id: int, kind: str) -> bool:
    return bool(db.one('SELECT 1 FROM outbox WHERE agency_id=? AND kind=?', agency_id, kind))


def _owner(db, agency_id):
    return db.one("SELECT * FROM users WHERE agency_id=? AND role='owner' ORDER BY id LIMIT 1", agency_id)


def _claim(db: Database, minutes: int = 50) -> bool:
    """Only one worker process runs the sweep per hour: whoever moves the heartbeat forward first."""
    t = iso(now())
    if not db.one("SELECT 1 FROM heartbeats WHERE name='lifecycle'"):
        try:
            db.insert('heartbeats', name='lifecycle', at=t)
            return True
        except Exception:
            return False
    return db.run("UPDATE heartbeats SET at=? WHERE name='lifecycle' AND at<?", t, iso(now() - timedelta(minutes=minutes))).rowcount == 1


def sweep(db: Database, *, force: bool = False) -> dict:
    out = {'trial_ending': 0, 'trial_ended': 0, 'setup_nudge': 0}
    if not force and not _claim(db):
        return out
    for a in db.all("SELECT * FROM agencies WHERE COALESCE(is_sandbox,0)=0 AND trial_ends_at IS NOT NULL"):
        st = billing.status(db, a)
        owner = _owner(db, a['id'])
        if not owner:
            continue
        ends = parse_iso(a['trial_ends_at'])
        if st['state'] == 'trial' and ends - now() <= timedelta(days=3) and not _sent(db, a['id'], 'trial_ending'):
            mailer.send(db, owner['email'], f"Your Lignd trial ends in {st['days_left']} day{'s' if st['days_left'] != 1 else ''}",
                        f"Hi {owner['name']},\n\nYour free trial ends on {a['trial_ends_at'][:10]}. To keep every call checked, "
                        f"subscribe here ({billing.price_per_location()} per location per month): {mailer.link('/billing')}" + mailer.FOOTER,
                        kind='trial_ending', agency_id=a['id'])
            out['trial_ending'] += 1
        if st['state'] == 'expired' and not _sent(db, a['id'], 'trial_ended'):
            mailer.send(db, owner['email'], 'Your Lignd trial has ended: calls are no longer being checked',
                        f"Hi {owner['name']},\n\nYour trial ended, so new calls are received but not checked. Everything you set up "
                        f"is kept. Subscribe to resume: {mailer.link('/billing')}" + mailer.FOOTER,
                        kind='trial_ended', agency_id=a['id'])
            out['trial_ended'] += 1
        created = parse_iso(a['created_at'])
        if st['state'] == 'trial' and now() - created >= timedelta(days=2) and not a.get('onboarded_at') \
                and not _sent(db, a['id'], 'setup_nudge'):
            nxt = onboarding.progress(db, a)['next']
            mailer.send(db, owner['email'], 'Stuck connecting? Two ways to see Lignd work today',
                        f"Hi {owner['name']},\n\nNo calls have reached Lignd yet. Your next step: {nxt['title'] if nxt else 'make a test call'} "
                        f"({mailer.link(nxt['href'] if nxt else '/setup')}).\n\nNo keys or webhook access yet? Run a phone test with only "
                        f"your agent's number: {mailer.link('/try')}" + mailer.FOOTER,
                        kind='setup_nudge', agency_id=a['id'])
            out['setup_nudge'] += 1
    return out
