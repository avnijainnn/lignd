"""Durable job runner on the jobs table: call processing, timed calendar
re-reads (2 / 15 / 60 min) and trial runs. Run as `python -m app.worker`, or
in-process (LIGND_INLINE_WORKER=true)."""
from __future__ import annotations

import os
import socket
import threading
import time
import traceback
import uuid
from datetime import timedelta

from . import pipeline, trials, verify
from .db import Database, Row, dumps, get_db, iso, now, parse_iso


LEASE = {'trial': timedelta(minutes=30)}
DEFAULT_LEASE = timedelta(minutes=5)

# PostgreSQL: one statement; SKIP LOCKED means two workers never select the same row, and the lease token written in
# the same statement is what later completion must match.
PG_CLAIM_SQL = """UPDATE jobs SET lease=%s,
       locked_until=CASE WHEN kind='trial' THEN %s ELSE %s END
 WHERE id IN (SELECT id FROM jobs
               WHERE done=0 AND run_at<=%s AND (locked_until IS NULL OR locked_until<%s)
               ORDER BY run_at LIMIT %s FOR UPDATE SKIP LOCKED)
RETURNING *"""
COMPLETE_SQL = 'UPDATE jobs SET done=1, locked_until=NULL WHERE id=? AND lease=? AND done=0'


def claim(db: Database, limit=20, worker: str | None = None) -> list[dict]:
    """Atomically lease up to `limit` due jobs to this worker. A job is leased to at most one worker at a time; a
    lease that expires (worker died) can be claimed again, and the old worker can no longer complete it."""
    token = f"{worker or socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:12]}"
    t = now()
    until, until_trial = iso(t + DEFAULT_LEASE), iso(t + LEASE['trial'])
    if db.kind == 'postgres':
        with db.tx():
            rows = db.conn.execute(PG_CLAIM_SQL, (token, until_trial, until, iso(t), iso(t), limit)).fetchall()
        return [Row(dict(r)) for r in rows]
    out = []
    with db.tx():   # BEGIN IMMEDIATE: one writer at a time across processes
        for r in db.all('SELECT * FROM jobs WHERE done=0 AND run_at<=? AND (locked_until IS NULL OR locked_until<?) ORDER BY run_at LIMIT ?',
                        iso(t), iso(t), limit):
            cur = db.run('UPDATE jobs SET lease=?, locked_until=? WHERE id=? AND done=0 AND (locked_until IS NULL OR locked_until<?)',
                         token, until_trial if r['kind'] == 'trial' else until, r['id'], iso(t))
            if cur.rowcount == 1:
                out.append(Row({**r, 'lease': token}))
    return out


def still_mine(db: Database, j: dict) -> bool:
    lock = ' FOR UPDATE' if db.kind == 'postgres' else ''
    return bool(db.one('SELECT id FROM jobs WHERE id=? AND lease=? AND done=0' + lock, j['id'], j['lease']))


def complete(db: Database, j: dict) -> bool:
    """Mark done only if this worker still holds the lease."""
    return db.run(COMPLETE_SQL, j['id'], j['lease']).rowcount == 1


def _lock_read_call(db, j):
    if j['kind'] == 'recheck':
        call_id = db.val('SELECT call_id FROM findings WHERE id=?', j['ref_id'])
        if call_id:
            pipeline.call_state(db, call_id, lock=True)


def run_job(db: Database, j: dict):
    if j['kind'] == 'process':
        pipeline.process_call(db, j['ref_id'])
        trials.evaluate_trial_call(db, j['ref_id'])
    elif j['kind'] == 'recheck':
        with db.tx():
            verify.check(db, j['ref_id'], j['stage'])
    elif j['kind'] == 'trial':
        t = db.one('SELECT mode FROM trials WHERE id=?', j['ref_id'])
        if t['mode'] == 'phone':
            from . import phonetest
            phonetest.run_live(db, j['ref_id'])
        else:
            (trials.run_sandbox_trial if t['mode'] == 'sandbox' else trials.run_live_trial)(db, j['ref_id'])


def _fail(db: Database, j: dict, e: Exception):
    att = j['attempts'] + 1
    with db.tx():
        _lock_read_call(db, j)
        if not still_mine(db, j):
            return
        if att >= 5:
            db.run('UPDATE jobs SET done=1, attempts=?, last_error=?, locked_until=NULL WHERE id=? AND lease=?',
                   att, f'{type(e).__name__}: {e}'[:300], j['id'], j['lease'])
            if j['kind'] == 'recheck':
                f = db.one('SELECT * FROM findings WHERE id=?', j['ref_id'])
                if f and f['state'] not in ('superseded', 'waived', 'dismissed'):
                    db.update('findings', {'id': f['id']}, state='unknown', reason='Recheck failed repeatedly', updated_at=iso(now()))
                    from . import cases
                    cases.on_finding_state(db, f['id'], f['state'], 'unknown')
            elif j['kind'] == 'process':
                st = pipeline.call_state(db, j['ref_id'], lock=True)
                if pipeline.needs_assessment(st) and not db.one(
                        "SELECT 1 FROM jobs WHERE kind='process' AND ref_id=? AND done=0", j['ref_id']):
                    failure = 'processing_failed' if st['status'] == 'ingested' else 'reassessment_failed'
                    db.update('call_state', {'call_id': j['ref_id']}, coverage=failure)
        else:
            db.run('UPDATE jobs SET attempts=?, last_error=?, locked_until=NULL, lease=NULL, run_at=? WHERE id=? AND lease=?',
                   att, f'{type(e).__name__}: {e}'[:300], iso(now() + timedelta(minutes=min(2 ** att, 30))), j['id'], j['lease'])


def failed_job(db, call_id):
    """Include exhausted jobs created before explicit call failure states existed."""
    return db.one("""SELECT id FROM jobs WHERE kind='process' AND ref_id=? AND done=1 AND attempts>=5
                     AND id=(SELECT MAX(id) FROM jobs WHERE kind='process' AND ref_id=?)""", call_id, call_id)


def replay(db, call, actor):
    job = failed_job(db, call['id'])
    if not job:
        return False
    with db.tx():
        # Lock in the same order as the processing worker.
        suffix = ' FOR UPDATE' if db.kind == 'postgres' else ''
        current = db.one('SELECT * FROM jobs WHERE id=?' + suffix, job['id'])
        state = pipeline.call_state(db, call['id'], lock=True)
        latest = failed_job(db, call['id'])
        if not current['done'] or not pipeline.needs_assessment(state) or not latest or latest['id'] != job['id']:
            return False
        db.update('jobs', {'id': job['id']}, done=0, attempts=0, lease=None, locked_until=None,
                  last_error=None, run_at=iso(now()))
        coverage = 'processing_pending' if state['status'] == 'ingested' else 'reassessment_pending'
        db.update('call_state', {'call_id': call['id']}, coverage=coverage)
        db.insert('audit_log', agency_id=call['agency_id'], actor=actor, action='call.replayed', entity='call',
                  entity_id=str(call['id']), detail=dumps({'job_id': job['id'], 'attempts': current['attempts'],
                  'revision': state['latest_revision']}), at=iso(now()))
        return True


def health_status(db):
    t = now()
    at = db.val("SELECT at FROM heartbeats WHERE name='worker'")
    age = max(0, (t - parse_iso(at)).total_seconds()) if at else None
    due = db.one('SELECT COUNT(*) AS count, MIN(run_at) AS oldest FROM jobs WHERE done=0 AND run_at<=?', iso(t))
    oldest_age = (t - parse_iso(due['oldest'])).total_seconds() if due['oldest'] else None
    worker_state = 'stale' if age is None or age >= 120 else 'backlogged' if oldest_age is not None and oldest_age >= 600 else 'ok'
    return {'web': 'ok', 'worker': worker_state, 'worker_age_s': age, 'due_jobs': due['count'],
            'oldest_due_s': oldest_age}


def check_health_alert(db, recipient, *, started_at):
    from . import mailer

    status = health_status(db)
    if status['worker'] == 'ok':
        db.run("DELETE FROM heartbeats WHERE name='worker-alert'")
        return
    if (now() - started_at).total_seconds() < 120:
        return
    last = db.one("SELECT at, detail FROM heartbeats WHERE name='worker-alert'")
    if last:
        if last['at'] > iso(now() - timedelta(minutes=5)):
            return
        delivery = db.val("SELECT status FROM outbox WHERE kind='worker_alert' AND created_at>=? ORDER BY id DESC LIMIT 1", last['at'])
        if delivery in ('sent', 'logged'):
            return
    stamp = iso(now())
    if last:
        claimed = db.run("UPDATE heartbeats SET at=?, detail=? WHERE name='worker-alert' AND at=?",
                         stamp, status['worker'], last['at']).rowcount
    else:
        claimed = db.run("INSERT INTO heartbeats(name, at, detail) VALUES ('worker-alert',?,?) ON CONFLICT(name) DO NOTHING",
                         stamp, status['worker']).rowcount
    if claimed:
        mailer.send(db, recipient, 'LignD processing needs attention',
                    f"The worker is {status['worker']}. There are {status['due_jobs']} due jobs. "
                    f"Check worker logs and {mailer.link('/health')}.",
                    kind='worker_alert')


def start_health_monitor(recipient):
    started_at, stop = now(), threading.Event()

    def monitor():
        while not stop.is_set():
            try:
                check_health_alert(get_db(), recipient, started_at=started_at)
            except Exception:
                traceback.print_exc()
            stop.wait(15)

    threading.Thread(target=monitor, daemon=True, name='lignd-health-monitor').start()
    return stop


def _heartbeat(db, completed):
    db.run('INSERT INTO heartbeats(name, at, detail) VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET at=excluded.at, detail=excluded.detail',
           'worker', iso(now()), str(completed))


def tick(db: Database | None = None, worker: str | None = None) -> int:
    db = db or get_db()
    n = 0
    _heartbeat(db, n)
    for j in claim(db, worker=worker):
        try:
            if j['kind'] == 'trial':
                if not still_mine(db, j):
                    continue
                run_job(db, j)
                complete(db, j)
            elif j['kind'] == 'process':
                # v2: network and model calls (agent fetch, labeler, extractor) run with no transaction held;
                # only the persistence step below holds the write lock, and it re-checks the lease first.
                prepared = pipeline.prepare_call(db, j['ref_id'])
                with db.tx():
                    if not still_mine(db, j):
                        continue
                    if prepared is not None:
                        result = pipeline.process_call(db, j['ref_id'], prepared=prepared)
                        if result['status'] != 'skipped':
                            trials.evaluate_trial_call(db, j['ref_id'])
                    complete(db, j)
            else:
                # the work and the completion commit together, and only while this worker holds the lease
                with db.tx():
                    _lock_read_call(db, j)
                    if not still_mine(db, j):
                        continue
                    run_job(db, j)
                    complete(db, j)
        except Exception as e:
            traceback.print_exc()
            _fail(db, j, e)
        n += 1
        _heartbeat(db, n)
    _hourly_retention(db)
    return n


def _hourly_retention(db: Database):
    """v2: raw provider payloads are kept only for the client's retention period (privacy.purge_raw_payloads)."""
    from . import privacy
    last = db.val("SELECT at FROM heartbeats WHERE name='retention'")
    if last and last > iso(now() - timedelta(hours=1)):
        return
    try:
        with db.tx():
            purged = privacy.purge_raw_payloads(db)
            db.run('INSERT INTO heartbeats(name, at, detail) VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET at=excluded.at, detail=excluded.detail',
                   'retention', iso(now()), str(purged))
    except Exception:
        traceback.print_exc()


BATCH = 20


def loop(interval=3.0, stop: threading.Event | None = None):
    """Work through due jobs back to back; sleep only when a tick found less than a full batch (the queue is drained)."""
    db = get_db()
    last_sweep = 0.0
    while not (stop and stop.is_set()):
        n = 0
        try:
            n = tick(db)
        except Exception:
            traceback.print_exc()
        if time.time() - last_sweep > 3600:          # hourly: trial reminders and similar housekeeping
            last_sweep = time.time()
            try:
                from . import lifecycle
                lifecycle.sweep(db)
            except Exception:
                traceback.print_exc()
        if n < BATCH:
            time.sleep(interval)


def start_thread() -> threading.Event:
    stop = threading.Event()
    threading.Thread(target=loop, kwargs={'stop': stop}, daemon=True, name='lignd-worker').start()
    return stop


if __name__ == '__main__':
    print('Lignd worker running', flush=True)
    loop()
