"""Storage layer: SQLite for dev/demo, Postgres for production (psycopg 3).

Rules the schema enforces (spec, "Data model"):
  * every row carries agency_id; every query in services filters on it (tenant isolation)
  * evidence is never edited in place: approved manifest versions, signature envelopes,
    approvals, calls, observations, binding receipts and case events are append-only and
    protected by database triggers
  * the request (finding/commitment) is kept apart from the attempts to fulfil it (observations)
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import config

IMMUTABLE = ['ledger_entries', 'manifest_versions', 'signature_envelopes', 'approvals', 'calls', 'observations',
             'binding_receipts', 'case_events', 'trial_results', 'webhook_events', 'audit_log', 'gate_decisions',
             'call_snapshots', 'analysis_runs', 'commitment_revisions', 'incident_findings']

SCHEMA = """
CREATE TABLE IF NOT EXISTS agencies (
  id {pk}, name TEXT NOT NULL, slug TEXT UNIQUE NOT NULL, webhook_key TEXT UNIQUE NOT NULL,
  retell_api_key_enc TEXT, highlevel_token_enc TEXT, api_key_hash TEXT,
  plan TEXT DEFAULT 'trial', is_sandbox INTEGER DEFAULT 0, created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS users (
  id {pk}, agency_id INTEGER NOT NULL REFERENCES agencies(id), email TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'operator', pw_hash TEXT NOT NULL, created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS signing_keys (
  id {pk}, agency_id INTEGER NOT NULL REFERENCES agencies(id), key_id TEXT UNIQUE NOT NULL,
  public_key TEXT NOT NULL, private_key_enc TEXT NOT NULL, created_at TEXT NOT NULL, revoked_at TEXT);

CREATE TABLE IF NOT EXISTS clients (
  id {pk}, agency_id INTEGER NOT NULL REFERENCES agencies(id), name TEXT NOT NULL, location_label TEXT,
  hl_location_id TEXT, retell_agent_id TEXT NOT NULL, timezone TEXT NOT NULL,
  calendars TEXT NOT NULL DEFAULT '[]', hl_token_enc TEXT,
  connection_status TEXT NOT NULL DEFAULT 'not_tested', connection_checked_at TEXT, connection_error TEXT,
  agent_snapshot TEXT, is_sandbox INTEGER DEFAULT 0, created_at TEXT NOT NULL,
  UNIQUE(agency_id, retell_agent_id));

CREATE TABLE IF NOT EXISTS assurance_tokens (
  id {pk}, agency_id INTEGER NOT NULL REFERENCES agencies(id), client_id INTEGER NOT NULL REFERENCES clients(id),
  user_id INTEGER NOT NULL REFERENCES users(id), token_hash TEXT NOT NULL UNIQUE, expires_at TEXT NOT NULL,
  UNIQUE(client_id, user_id));

CREATE TABLE IF NOT EXISTS manifest_drafts (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL REFERENCES clients(id),
  base_version INTEGER, base_sha256 TEXT, policy TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'manual',
  state TEXT NOT NULL DEFAULT 'draft', approval_token_hash TEXT, approval_expires_at TEXT,
  sent_to TEXT, created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS manifest_versions (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL REFERENCES clients(id),
  version INTEGER NOT NULL, body TEXT NOT NULL, sha256 TEXT NOT NULL, prev_hash TEXT,
  approved_agent_version TEXT NOT NULL, agent_fingerprint TEXT, effective_from TEXT NOT NULL,
  draft_id INTEGER, created_at TEXT NOT NULL, UNIQUE(client_id, version), UNIQUE(client_id, sha256));

CREATE TABLE IF NOT EXISTS signature_envelopes (
  id {pk}, agency_id INTEGER NOT NULL, manifest_version_id INTEGER UNIQUE NOT NULL REFERENCES manifest_versions(id),
  manifest_sha256 TEXT NOT NULL, alg TEXT NOT NULL, signature TEXT NOT NULL, key_id TEXT NOT NULL, signed_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS approvals (
  id {pk}, agency_id INTEGER NOT NULL, manifest_version_id INTEGER UNIQUE NOT NULL REFERENCES manifest_versions(id),
  approved_sha256 TEXT NOT NULL, approver_name TEXT NOT NULL, approver_email TEXT, role TEXT NOT NULL,
  method TEXT NOT NULL, approved_at TEXT NOT NULL, ip TEXT);

CREATE TABLE IF NOT EXISTS calls (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL REFERENCES clients(id),
  retell_call_id TEXT NOT NULL, agent_id TEXT, agent_version TEXT NOT NULL, agent_fingerprint TEXT,
  started_at TEXT, ended_at TEXT, transcript TEXT NOT NULL, turns TEXT NOT NULL, tool_calls TEXT NOT NULL,
  meta TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'retell', trial_result_ref TEXT, received_at TEXT NOT NULL,
  provider TEXT NOT NULL DEFAULT 'retell', UNIQUE(agency_id, provider, retell_call_id));

CREATE TABLE IF NOT EXISTS call_state (
  call_id INTEGER PRIMARY KEY REFERENCES calls(id), agency_id INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'ingested', coverage TEXT, binding_receipt_id INTEGER,
  manifest_version_id INTEGER, manifest_sha256 TEXT, binding_status TEXT, drift_class TEXT,
  error TEXT, processed_at TEXT);

CREATE TABLE IF NOT EXISTS binding_receipts (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, call_id INTEGER UNIQUE NOT NULL,
  seq INTEGER NOT NULL, prev_receipt_hash TEXT, receipt_hash TEXT NOT NULL, payload TEXT NOT NULL,
  created_at TEXT NOT NULL, UNIQUE(client_id, seq));

CREATE TABLE IF NOT EXISTS findings (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, call_id INTEGER REFERENCES calls(id),
  type TEXT NOT NULL, severity TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL,
  rule TEXT NOT NULL DEFAULT '{{}}', span TEXT NOT NULL DEFAULT '{{}}', promised TEXT NOT NULL DEFAULT '{{}}',
  manifest_version INTEGER, manifest_sha256 TEXT, signature_key_id TEXT, agent_version TEXT,
  agent_changed INTEGER DEFAULT 0, boundary_note TEXT, dedupe_key TEXT UNIQUE,
  superseded_by INTEGER, dismissed_reason TEXT, reviewed_by TEXT, reviewed_at TEXT,
  appointment_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS observations (
  id {pk}, agency_id INTEGER NOT NULL, finding_id INTEGER NOT NULL REFERENCES findings(id),
  appointment_id TEXT, fields TEXT NOT NULL, verdict TEXT NOT NULL, reason TEXT NOT NULL,
  stage TEXT NOT NULL, source TEXT NOT NULL, read_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS cases (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, finding_id INTEGER UNIQUE NOT NULL REFERENCES findings(id),
  status TEXT NOT NULL DEFAULT 'open', priority TEXT NOT NULL DEFAULT 'P3', owner TEXT,
  due_at TEXT, customer_contact TEXT NOT NULL DEFAULT 'not_needed', fixed_at TEXT, closed_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS case_events (
  id {pk}, agency_id INTEGER NOT NULL, case_id INTEGER NOT NULL REFERENCES cases(id),
  actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS trials (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, manifest_version_id INTEGER NOT NULL,
  manifest_sha256 TEXT NOT NULL, agent_version TEXT NOT NULL, mode TEXT NOT NULL, runs_per_scenario INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued', summary TEXT NOT NULL DEFAULT '{{}}', shared_token TEXT,
  created_by TEXT, created_at TEXT NOT NULL, finished_at TEXT);

CREATE TABLE IF NOT EXISTS trial_results (
  id {pk}, agency_id INTEGER NOT NULL, trial_id INTEGER NOT NULL REFERENCES trials(id), scenario_id TEXT NOT NULL,
  scenario TEXT NOT NULL, run_no INTEGER NOT NULL, call_id INTEGER, verdict TEXT NOT NULL, reason TEXT NOT NULL,
  expected TEXT NOT NULL, actual TEXT NOT NULL, clip TEXT, at TEXT NOT NULL, UNIQUE(trial_id, scenario_id, run_no));

CREATE TABLE IF NOT EXISTS jobs (
  id {pk}, agency_id INTEGER NOT NULL, kind TEXT NOT NULL, ref_id INTEGER NOT NULL, stage TEXT NOT NULL,
  run_at TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT, locked_until TEXT, UNIQUE(kind, ref_id, stage));

CREATE TABLE IF NOT EXISTS webhook_events (
  id {pk}, agency_id INTEGER NOT NULL, event TEXT, call_id TEXT, signature_ok INTEGER NOT NULL,
  outcome TEXT NOT NULL, received_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS sandbox_appointments (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, appointment_id TEXT UNIQUE NOT NULL,
  contact_id TEXT NOT NULL, calendar_id TEXT NOT NULL, start_at TEXT NOT NULL, status TEXT NOT NULL,
  title TEXT, updated_at TEXT NOT NULL, written_at TEXT);

CREATE TABLE IF NOT EXISTS sandbox_contacts (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, contact_id TEXT UNIQUE NOT NULL,
  name TEXT, phone TEXT, location_id TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS sandbox_messages (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, message_id TEXT UNIQUE NOT NULL,
  contact_id TEXT NOT NULL, direction TEXT NOT NULL, channel TEXT NOT NULL, body TEXT, sent_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS sandbox_tasks (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, task_id TEXT UNIQUE NOT NULL, contact_id TEXT NOT NULL,
  title TEXT, created_at TEXT NOT NULL, due_at TEXT, completed INTEGER NOT NULL DEFAULT 0, completed_at TEXT);

CREATE TABLE IF NOT EXISTS ledger_entries (
  id {pk}, agency_id INTEGER NOT NULL, finding_id INTEGER NOT NULL REFERENCES findings(id), intent_key TEXT NOT NULL,
  kind TEXT NOT NULL, expected TEXT NOT NULL, effects TEXT NOT NULL, attempts INTEGER NOT NULL, tool_reported TEXT,
  verdict TEXT NOT NULL, note TEXT, stage TEXT NOT NULL, at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS audit_log (
  id {pk}, agency_id INTEGER NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, entity TEXT NOT NULL,
  entity_id TEXT, detail TEXT NOT NULL, at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS finding_suppressions (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL REFERENCES clients(id),
  category TEXT NOT NULL, pattern_sig TEXT NOT NULL, reason TEXT, created_by TEXT NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(client_id, pattern_sig));

CREATE TABLE IF NOT EXISTS heartbeats (name TEXT PRIMARY KEY, at TEXT NOT NULL, detail TEXT);

CREATE TABLE IF NOT EXISTS gate_decisions (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL REFERENCES clients(id), call_ref TEXT NOT NULL,
  platform TEXT NOT NULL, tool_call_id TEXT, tool_name TEXT NOT NULL, capability TEXT NOT NULL, args TEXT NOT NULL,
  decision TEXT NOT NULL, kind TEXT, reasons TEXT NOT NULL, rule TEXT NOT NULL DEFAULT '{{}}',
  manifest_version_id INTEGER, manifest_sha256 TEXT, detail TEXT NOT NULL DEFAULT '{{}}', at TEXT NOT NULL);

-- v2: every webhook delivery is received here first. A retry of the same event is a no-op, a new event for a
-- call that already exists becomes a newer call snapshot instead of being thrown away as a "duplicate".
CREATE TABLE IF NOT EXISTS webhook_inbox (
  id {pk}, agency_id INTEGER NOT NULL, provider TEXT NOT NULL, provider_call_id TEXT NOT NULL,
  provider_event_type TEXT NOT NULL, provider_event_id TEXT, payload_hash TEXT NOT NULL, payload_enc TEXT,
  provider_event_at TEXT, received_at TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'received',
  attempts INTEGER NOT NULL DEFAULT 0, call_id INTEGER, purged_at TEXT,
  UNIQUE(agency_id, provider, provider_call_id, provider_event_type, payload_hash));

-- v2: versioned, append-only views of one call. rank orders provider events (ended < analyzed) so an older
-- snapshot that arrives late never replaces a newer one.
CREATE TABLE IF NOT EXISTS call_snapshots (
  id {pk}, agency_id INTEGER NOT NULL, call_id INTEGER NOT NULL REFERENCES calls(id), revision INTEGER NOT NULL,
  provider_event_type TEXT NOT NULL, rank INTEGER NOT NULL, completeness TEXT NOT NULL, inbox_id INTEGER,
  transcript_sha256 TEXT NOT NULL, turns TEXT NOT NULL, tool_calls TEXT NOT NULL, analysis TEXT NOT NULL DEFAULT '{{}}',
  created_at TEXT NOT NULL, UNIQUE(call_id, revision));

-- v2: everything the agent agreed to do on a call. A call has zero, one or many.
CREATE TABLE IF NOT EXISTS commitments (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, call_id INTEGER NOT NULL REFERENCES calls(id),
  seq INTEGER NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL,
  requested_start TEXT, appointment_id TEXT, contact_id TEXT, calendar_id TEXT, tool_name TEXT, tool_ok INTEGER,
  finding_id INTEGER, detail TEXT NOT NULL DEFAULT '{{}}', created_at TEXT NOT NULL, UNIQUE(call_id, seq));

-- v2: exactly which rules, readers and evidence judged a call. Immutable, a re-run is a new row.
CREATE TABLE IF NOT EXISTS commitment_revisions (
  id {pk}, commitment_id INTEGER NOT NULL REFERENCES commitments(id), call_id INTEGER NOT NULL REFERENCES calls(id),
  analysis_run_id INTEGER, evidence TEXT NOT NULL, superseded_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS analysis_runs (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, call_id INTEGER NOT NULL REFERENCES calls(id),
  call_snapshot_id INTEGER, snapshot_revision INTEGER, manifest_version_id INTEGER, manifest_sha256 TEXT,
  policy_core_version TEXT NOT NULL, monitor_evaluator_version TEXT NOT NULL, labeler_provider TEXT,
  labeler_model TEXT, labeler_prompt_hash TEXT, extractor_version TEXT, external_model_used INTEGER NOT NULL DEFAULT 0,
  commitments INTEGER NOT NULL DEFAULT 0, findings_created INTEGER NOT NULL DEFAULT 0,
  started_at TEXT NOT NULL, completed_at TEXT NOT NULL);

-- v2: one underlying customer problem. Several findings can point at one incident, the case works the incident.
CREATE TABLE IF NOT EXISTS incidents (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, call_id INTEGER, commitment_id INTEGER,
  incident_key TEXT NOT NULL, incident_type TEXT NOT NULL, identity_confidence TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', estimated_value_cents INTEGER, opened_at TEXT NOT NULL, resolved_at TEXT,
  UNIQUE(agency_id, incident_key));

CREATE TABLE IF NOT EXISTS incident_findings (
  id {pk}, agency_id INTEGER NOT NULL, incident_id INTEGER NOT NULL REFERENCES incidents(id),
  finding_id INTEGER NOT NULL REFERENCES findings(id), linked_at TEXT NOT NULL, UNIQUE(incident_id, finding_id));

-- v2: every action the live agent can take, and whether Lignd actually sits in front of it.
CREATE TABLE IF NOT EXISTS tool_routes (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL REFERENCES clients(id),
  tool_key TEXT NOT NULL, tool_name TEXT, capability TEXT NOT NULL, effect_type TEXT NOT NULL,
  execution_type TEXT NOT NULL, destination TEXT, interception_status TEXT NOT NULL,
  exception_reason TEXT, exception_by TEXT, exception_at TEXT, discovered_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  UNIQUE(client_id, tool_key));

-- v2: durable identity and state for every write the gate forwards (reserved -> forwarding -> succeeded |
-- failed | outcome_unknown). An unknown outcome is reconciled with a read before anything is retried.
CREATE TABLE IF NOT EXISTS gate_operations (
  id {pk}, agency_id INTEGER NOT NULL, client_id INTEGER NOT NULL, call_ref TEXT NOT NULL, operation_key TEXT NOT NULL,
  tool_call_id TEXT, capability TEXT NOT NULL, target TEXT, request_hash TEXT NOT NULL, start_at TEXT,
  manifest_version_id INTEGER, state TEXT NOT NULL, downstream_reference TEXT, attempt_count INTEGER NOT NULL DEFAULT 0,
  last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(client_id, operation_key));

-- v2.2: one row per voice-platform account an agency connects (HighLevel Voice AI, ElevenLabs, Synthflow, Bland,
-- the Lignd call format, or a field-mapped platform). The secret verifies that platform's webhooks.
CREATE TABLE IF NOT EXISTS provider_connections (
  id {pk}, agency_id INTEGER NOT NULL REFERENCES agencies(id), provider TEXT NOT NULL, name TEXT NOT NULL,
  secret_enc TEXT, config TEXT NOT NULL DEFAULT '{{}}', enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, last_event_at TEXT, last_outcome TEXT, events INTEGER NOT NULL DEFAULT 0,
  UNIQUE(agency_id, provider, name));

CREATE TABLE IF NOT EXISTS outbox (
  id {pk}, agency_id INTEGER, to_addr TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, kind TEXT NOT NULL,
  status TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS auth_tokens (
  id {pk}, purpose TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL, agency_id INTEGER NOT NULL, user_id INTEGER,
  email TEXT NOT NULL, role TEXT, expires_at TEXT NOT NULL, used_at TEXT, created_by TEXT, created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS phone_tests (
  id {pk}, agency_id INTEGER NOT NULL REFERENCES agencies(id), client_id INTEGER NOT NULL, trial_id INTEGER,
  phone TEXT NOT NULL, business TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
  created_by TEXT, created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS billing_events (
  id {pk}, agency_id INTEGER, stripe_event_id TEXT UNIQUE, type TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{{}}',
  received_at TEXT NOT NULL);

CREATE INDEX IF NOT EXISTS ix_findings_agency_state ON findings(agency_id, state);
CREATE INDEX IF NOT EXISTS ix_calls_client ON calls(client_id, started_at);
CREATE INDEX IF NOT EXISTS ix_jobs_due ON jobs(done, run_at);
CREATE INDEX IF NOT EXISTS ix_mv_client ON manifest_versions(client_id, effective_from);
CREATE INDEX IF NOT EXISTS ix_gate_call ON gate_decisions(client_id, call_ref);
"""


_CLOCK: list = []   # frozen time for deterministic tests: [datetime]


def now() -> datetime:
    return _CLOCK[0] if _CLOCK else datetime.now(timezone.utc)


def freeze(dt: datetime | None):
    """Freeze now() at dt (None unfreezes). Every module calls db.now(), so this pins the whole app."""
    _CLOCK.clear()
    if dt is not None:
        _CLOCK.append(dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))


def advance(**kw):
    """Move a frozen clock forward (timedelta kwargs)."""
    if _CLOCK:
        _CLOCK[0] = _CLOCK[0] + timedelta(**kw)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace('Z', '+00:00'))


def dumps(v) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def loads(s, default=None):
    if s is None or s == '':
        return default
    return json.loads(s)


class Row(dict):
    """dict with attribute access; JSON columns decoded lazily with .j()."""
    __getattr__ = dict.get

    def j(self, key, default=None):
        v = self.get(key)
        return loads(v, default) if isinstance(v, str) else (v if v is not None else default)


class Database:
    def __init__(self, url: str):
        self.url = url
        self.kind = 'postgres' if url.startswith(('postgres://', 'postgresql://')) else 'sqlite'
        self._local = threading.local()
        self.write_lock = threading.RLock()

    # -- connections -----------------------------------------------------
    def _connect(self):
        if self.kind == 'sqlite':
            path = self.url.replace('sqlite:///', '', 1)
            conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('PRAGMA busy_timeout=30000')
            return conn
        try:
            import psycopg  # type: ignore
            from psycopg.rows import dict_row  # type: ignore
        except ImportError:   # no psycopg on this machine: the bundled libpq driver (tests, load tests)
            from . import pgshim as psycopg
            dict_row = None
        return psycopg.connect(self.url, autocommit=True, row_factory=dict_row)

    @property
    def conn(self):
        c = getattr(self._local, 'conn', None)
        if c is None:
            c = self._local.conn = self._connect()
            self._local.depth = 0
        return c

    def _sql(self, sql: str) -> str:
        if self.kind == 'postgres':
            sql = sql.replace('%', '%%').replace('?', '%s')
        return sql

    @contextmanager
    def tx(self):
        """Nestable transaction. SQLite uses BEGIN IMMEDIATE so writers serialize."""
        depth = getattr(self._local, 'depth', 0)
        c = self.conn
        if depth == 0:
            self.write_lock.acquire()
            c.execute('BEGIN IMMEDIATE' if self.kind == 'sqlite' else 'BEGIN')
        self._local.depth = depth + 1
        try:
            yield self
            self._local.depth -= 1
            if self._local.depth == 0:
                c.execute('COMMIT')
                self.write_lock.release()
        except BaseException:
            self._local.depth -= 1
            if self._local.depth == 0:
                try:
                    c.execute('ROLLBACK')
                finally:
                    self.write_lock.release()
            raise

    # -- queries ---------------------------------------------------------
    def all(self, sql: str, *args) -> list[Row]:
        cur = self.conn.execute(self._sql(sql), args)
        return [Row(dict(r)) for r in cur.fetchall()]

    def one(self, sql: str, *args) -> Row | None:
        cur = self.conn.execute(self._sql(sql), args)
        r = cur.fetchone()
        return Row(dict(r)) if r else None

    def val(self, sql: str, *args):
        r = self.one(sql, *args)
        return next(iter(r.values())) if r else None

    def run(self, sql: str, *args):
        return self.conn.execute(self._sql(sql), args)

    def insert(self, table: str, **cols) -> int:
        keys = list(cols)
        vals = [dumps(v) if isinstance(v, (dict, list)) else v for v in cols.values()]
        sql = f"INSERT INTO {table} ({','.join(keys)}) VALUES ({','.join('?' * len(keys))})"
        if self.kind == 'postgres':
            if table in ('call_state', 'heartbeats'):  # natural primary keys, no id column
                self.conn.execute(self._sql(sql), vals)
                return None
            r = self.conn.execute(self._sql(sql + ' RETURNING id'), vals).fetchone()
            return r['id']
        cur = self.conn.execute(sql, vals)
        return cur.lastrowid

    def update(self, table: str, where: dict, **cols):
        sets = ','.join(f'{k}=?' for k in cols)
        conds = ' AND '.join(f'{k}=?' for k in where)
        vals = [dumps(v) if isinstance(v, (dict, list)) else v for v in cols.values()] + list(where.values())
        return self.run(f'UPDATE {table} SET {sets} WHERE {conds}', *vals)

    # -- schema ----------------------------------------------------------
    def init(self):
        pk = 'INTEGER PRIMARY KEY AUTOINCREMENT' if self.kind == 'sqlite' else 'BIGSERIAL PRIMARY KEY'
        ddl = SCHEMA.format(pk=pk)
        if self.kind == 'postgres':
            ddl = ddl.replace('INTEGER PRIMARY KEY REFERENCES', 'BIGINT PRIMARY KEY REFERENCES')
        if self.kind == 'postgres':
            # web and worker processes start together: serialise schema creation across all of them
            self.run('SELECT pg_advisory_lock(7346121)')
        try:
            self._init_schema(ddl)
        finally:
            if self.kind == 'postgres':
                self.run('SELECT pg_advisory_unlock(7346121)')

    def _init_schema(self, ddl):
        for stmt in [s.strip() for s in ddl.split(';') if s.strip()]:
            self.run(stmt)
        self._ensure_column('sandbox_appointments', 'created_at', 'TEXT')
        self._ensure_column('sandbox_contacts', 'email', 'TEXT')
        self._ensure_column('cases', 'verification', 'TEXT')
        self._ensure_column('trials', 'only_scenarios', 'TEXT')
        self._ensure_column('agencies', 'vapi_secret_enc', 'TEXT')
        self._ensure_column('agencies', 'vapi_api_key_enc', 'TEXT')
        # review gate: results one reader produced are held until a person accepts them
        self._ensure_column('findings', 'review_status', 'TEXT')     # required | accepted | rejected
        self._ensure_column('findings', 'review_reason', 'TEXT')
        self._ensure_column('findings', 'held_state', 'TEXT')        # the verdict waiting for review
        self._ensure_column('findings', 'evidence_ids', 'TEXT')
        self._ensure_column('findings', 'reviewed_verdict', 'TEXT')
        self._ensure_column('findings', 'review_kind', 'TEXT')        # reading (one reader) | call_link (callback candidate call)
        self._ensure_column('sandbox_messages', 'task_id', 'TEXT')    # a call the CRM records against a task  # what the held result was when a person reviewed it      # records this finding has claimed (no reuse)
        self._ensure_column('sandbox_messages', 'status', 'TEXT')    # queued | sent | delivered | failed
        self._ensure_column('sandbox_messages', 'outcome', 'TEXT')   # calls: reached | no_answer | busy | voicemail | failed
        self._ensure_column('sandbox_tasks', 'body', 'TEXT')
        self._ensure_column('jobs', 'lease', 'TEXT')                 # worker lease token; completion must match it
        self._ensure_column('cases', 'regression', 'TEXT')           # retest outcome, kept apart from the incident
        self._ensure_column('clients', 'gate_config', 'TEXT')
        self._ensure_column('agencies', 'gate_secret_enc', 'TEXT')
        # the owner's view of a finding: the bucket, what it is worth, and the pattern a client can mute.
        # The summary and confidence are derived on read instead, so they cannot go stale as the state moves.
        self._ensure_column('findings', 'category', 'TEXT')
        self._ensure_column('findings', 'value_cents', 'INTEGER')
        self._ensure_column('findings', 'pattern_sig', 'TEXT')
        self._ensure_column('clients', 'avg_job_value_cents', 'INTEGER')
        self._ensure_column('clients', 'share_token', 'TEXT')
        self._ensure_column('agencies', 'brand_name', 'TEXT')
        self._ensure_column('agencies', 'brand_color', 'TEXT')
        self._ensure_column('agencies', 'brand_logo_url', 'TEXT')
        self._ensure_column('clients', 'record_config', 'TEXT')        # system of record: {system, token_enc, …}     # bearer secret for the generic gate, HMAC key for Vocode        # pre-action gate: mode, fail mode, forward URLs
        self.run('CREATE INDEX IF NOT EXISTS ix_findings_client_cat ON findings(client_id, category, state)')
        # ---- v2 (Architecture v2): additive, so a v1 database upgrades in place ----
        self._ensure_column('calls', 'provider', "TEXT NOT NULL DEFAULT 'retell'")
        self.run('CREATE INDEX IF NOT EXISTS ix_calls_provider_id ON calls(agency_id, provider, retell_call_id)')
        self._ensure_column('clients', 'provider', 'TEXT')                 # retell | vapi | plugin; NULL = legacy guess
        self._ensure_column('clients', 'external_models', 'TEXT')          # NULL/'redacted' (default) | 'off' | 'full'
        self._ensure_column('clients', 'retention_days', 'INTEGER')        # raw webhook payload retention
        self._ensure_column('clients', 'vertical', 'TEXT')                 # dashboards.VERTICALS: benchmark group
        self._ensure_column('clients', 'setup_started_at', 'TEXT')
        self._ensure_column('clients', 'setup_probe', 'TEXT')
        self._ensure_column('users', 'session_version', 'INTEGER NOT NULL DEFAULT 0')
        self._ensure_column('users', 'staff_enabled', 'INTEGER NOT NULL DEFAULT 0')
        self._ensure_column('call_state', 'latest_revision', 'INTEGER')
        self._ensure_column('call_state', 'processed_revision', 'INTEGER')
        self._ensure_column('call_state', 'analysis_run_id', 'INTEGER')
        self._ensure_column('findings', 'commitment_id', 'INTEGER')
        self._ensure_column('findings', 'incident_id', 'INTEGER')
        self._ensure_column('findings', 'analysis_run_id', 'INTEGER')
        self._ensure_column('findings', 'prior_state', 'TEXT')
        self._ensure_column('cases', 'incident_id', 'INTEGER')
        self._ensure_column('observations', 'evidence_grade', 'TEXT')     # see verify.EVIDENCE_GRADES
        self._ensure_column('observations', 'source_updated_at', 'TEXT')
        with self.tx():
            self.run("""INSERT INTO jobs(agency_id,kind,ref_id,stage,run_at)
                        SELECT agency_id,'process',call_id,'revision-' || CAST(latest_revision AS TEXT),?
                        FROM call_state WHERE coverage='newer_snapshot_after_processing'
                          AND latest_revision>COALESCE(processed_revision,0)
                        ON CONFLICT(kind,ref_id,stage) DO NOTHING""", iso(now()))
            self.run("UPDATE call_state SET coverage='reassessment_pending' WHERE coverage='newer_snapshot_after_processing' "
                     "AND latest_revision>COALESCE(processed_revision,0)")
        self.run('CREATE INDEX IF NOT EXISTS ix_commitments_call ON commitments(call_id)')
        self.run('CREATE INDEX IF NOT EXISTS ix_snapshots_call ON call_snapshots(call_id, rank, revision)')
        self.run('CREATE INDEX IF NOT EXISTS ix_inbox_received ON webhook_inbox(agency_id, received_at)')
        # ---- v3 (self-serve): trial and billing, onboarding, OAuth, no-key trials ----
        for col, typ in (('trial_ends_at', 'TEXT'), ('stripe_customer_id', 'TEXT'), ('stripe_subscription_id', 'TEXT'),
                         ('subscription_status', 'TEXT'), ('paid_locations', 'INTEGER'), ('billing_email', 'TEXT'),
                         ('platform', 'TEXT'), ('onboarded_at', 'TEXT')):
            self._ensure_column('agencies', col, typ)
        self._ensure_column('webhook_events', 'detail', 'TEXT')
        # Agencies created before billing existed have no trial date. Comp them, so an upgrade never stops their checks;
        # staff can remove the comp from the console. New agencies always get a trial date, so nothing else matches.
        self.run("UPDATE agencies SET plan='comped' WHERE trial_ends_at IS NULL AND COALESCE(is_sandbox,0)=0 "
                 "AND COALESCE(plan,'trial') IN ('trial','free') AND subscription_status IS NULL")
        self._ensure_column('provider_connections', 'expires_at', 'TEXT')
        self._immutability_triggers()

    def _ensure_column(self, table, col, typ):
        try:
            self.run(f'SELECT {col} FROM {table} LIMIT 1')
        except Exception:
            self.run(f'ALTER TABLE {table} ADD COLUMN {col} {typ}')

    def _immutability_triggers(self):
        for t in IMMUTABLE:
            if self.kind == 'sqlite':
                for op in ('UPDATE', 'DELETE'):
                    self.run(f"""CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t}
                                 BEGIN SELECT RAISE(ABORT, 'lignd: {t} is append-only'); END""")
            else:
                self.run("""CREATE OR REPLACE FUNCTION lignd_append_only() RETURNS trigger AS $$
                            BEGIN RAISE EXCEPTION USING MESSAGE=concat('lignd: ', TG_TABLE_NAME, ' is append-only');
                            END; $$ LANGUAGE plpgsql""")
                self.run(f'DROP TRIGGER IF EXISTS {t}_append_only ON {t}')
                self.run(f'CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON {t} '
                         f'FOR EACH ROW EXECUTE FUNCTION lignd_append_only()')


_db: Database | None = None


def get_db() -> Database:
    global _db
    if _db is None:
        _db = Database(config.DATABASE_URL)
        _db.init()
    return _db


def set_db(url: str) -> Database:
    """Used by tests and scripts to point at another database."""
    global _db
    if _db is not None and getattr(_db._local, 'conn', None) is not None:
        _db._local.conn.close()
    _db = Database(url)
    _db.init()
    return _db


def slugify(s: str) -> str:
    return re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-')[:60] or 'x'
