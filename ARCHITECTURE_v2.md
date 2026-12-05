# Lignd — Architecture v2

v2 turns the architecture review into code. The product strategy stays the same: Monitor first, signed manifests,
checks against the business's own records, and the Gate and plugin added later. What changes is that **commitments,
execution operations, incidents and webhook events now each have their own lifecycle**. In v1 they were fields or
side effects inside a finding.

> Lignd observes a business commitment, tracks the operations taken to fulfil it, establishes the outcome from the
> business's own records, and manages the consequences when the commitment was not kept.

The test suite has 466 tests and all pass, on SQLite and on PostgreSQL 16 (`python -m unittest discover -s tests`; set `LIGND_TEST_PG` for Postgres). The connector acceptance test
passes 21 of 21 against the stand-in HighLevel (`python -m eval.acceptance`). The new tests are in
`tests/test_v2.py`, one class per gap. Six v1 tests that encoded behaviour the review rejected were rewritten
rather than kept alongside the new tests.

---

## The six planes

| Plane | v2 pieces | Code |
|---|---|---|
| **Control** | providers declared per client, signed manifests, **execution route registry**, enforcement coverage | `accounts.py`, `manifest.py`, `routes.py` |
| **Event and ingestion** | **provider adapters** (any voice platform → one canonical call), **webhook inbox**, event dedupe, call lifecycle, **immutable call snapshots** | `providers/`, `pipeline.ingest`, `webhook_inbox`, `call_snapshots` |
| **Analysis** | **commitments**, **analysis runs**, rule evaluators, findings | `pipeline.prepare_call` / `process_call`, `extract.booking_tools` |
| **Verification** | independent record reads, **time evidence**, **evidence grades** | `verify.py` |
| **Enforcement** | pre-action evaluator, **durable operations** with `outcome_unknown` and reconciliation | `gate.py`, `gate_operations`, plugin `state_path` |
| **Incident and reporting** | findings → **incidents** → cases → reports, measured on the call's own clock | `cases.py`, `incidents`, `reports.py` |

---

## What changed, by review item

Status: **Done** = implemented and tested. **Partial** = the core is in, and what is left is listed under "Not done
yet". **Deferred** = deliberately left out of the pilot target.

| # | Review item | Status | What v2 does |
|---|---|---|---|
| 1 | Enforcement coverage | **Done** | `tool_routes` lists every tool with its capability, effect, execution type (function, API request, MCP, built-in, integration, plugin), normalised destination and whether Lignd intercepts it. `routes.coverage()` reports the state: fully protected, partially protected, monitoring only or unverified. Switching to **enforce is refused** while any record-changing route is unprotected and has no exception. An exception needs a reason, records who made it and when, and the route still shows as unprotected. The Vapi and Retell importers now keep each tool's destination. |
| 1b | Fingerprint ignores destination | **Done** | `agent_fingerprint` includes the normalised destination when it is known. v1 snapshots carry no destination, so they hash exactly as before. |
| 2 | Ingestion can lose events | **Done** | `webhook_inbox` deduplicates on provider + call + event type + payload hash. A retry is a no-op. A new event for a known call (Retell `call_analyzed` after `call_ended`) becomes a new snapshot revision and is not discarded. A late, lower-ranked event never replaces a richer one. Processing uses the most complete snapshot. A richer snapshot that arrives after the call was judged is marked (`coverage = newer_snapshot_after_processing`). Raw payloads are encrypted. |
| 3 | One commitment per call | **Partial** | `commitments` (zero, one or many per call). Every further successful booking write on a call gets its own commitment and its own booking finding, verified against its own record. A cancel or move that is part of the primary reschedule is recorded but does not get a duplicate finding. Finding identity is per detection unit (`{call}:booking:{seq}`). |
| 4 | Incident and case model | **Done** | `incidents` and `incident_findings`. Findings about the same commitment share **one incident and one case**. A case closes only when *every* linked record finding has its own evidence. The `fixed_awaiting_contact` rule from v1 (fixing the record does not resolve the customer) is kept. |
| 5 | "Exactly once" | **Partial** | `gate_operations` moves each write through reserved → forwarding → succeeded, failed or outcome_unknown, with an operation key, request hash, attempt count and downstream reference. A timeout counts as `outcome_unknown`, never as a failure. A retry of an unknown operation is **reconciled with a calendar read first**: found means it is answered "already booked", missing means it is retried, and unreadable means it is **not retried** and a person confirms. Shadow mode records operations and changes nothing. The plugin gets an optional SQLite `state_path`, so duplicate protection survives a restart or a second worker process. |
| 6 | One shared rule engine | **Deferred** | The plugin still gets a byte-for-byte copy of the engine modules, and a test fails if the copies drift. Splitting out a separate policy-core package is not needed for a read-only pilot. |
| 7 | Speech cannot be stopped | **Done (docs)** | See "What Lignd can honestly guarantee" below. |
| 8 | Replay invents historical certainty | **Done** | If the record's update time is after the call, a mismatch becomes **unknown** ("changed after the call"), not contradicted. A historical read (replay, or more than 6 hours after the call) on a system with no update time is also unknown. The replay report has a `historical_unavailable` bucket. Recognisable shapes such as a timezone shift keep their bucket, flagged as historical. |
| 9 | Attempted, completed, delivered | **Partial** | Every observation now carries an `evidence_grade` (`direct_record_id`, `composite_identity`, `no_record_found`, `identity_unverified`, `insufficient`, …) and `source_updated_at`. The message and callback evidence states from v1 (accepted, sent, delivered; no answer, connected but unverified, reached) are unchanged. |
| 10 | Evaluation reproducibility | **Partial** | `analysis_runs` is immutable and records, per processed call, the snapshot revision, manifest version and hash, policy and evaluator versions, labeler provider, model and prompt hash, extractor, whether an outside model was used, and counts. Every finding points at its run. |
| 11 | Privacy and data governance | **Partial** | `privacy.py`: before anything goes to an outside model, phone numbers, emails, street addresses and ZIP codes are redacted on top of the storage redaction (cards, codes, SSNs). Dates, times and prices are kept. Per client, `external_models` is `redacted` (default), `off` or `full`. Raw payloads are encrypted, and a retention purge (`clients.retention_days`, default 30) runs hourly from the worker. The hash survives, so dedupe still works after a purge. |
| 12 | Provider identity | **Partial** | `clients.provider` (retell, vapi or plugin) is declared, and it replaces the `agent_` prefix guess (the guess is kept for legacy rows). Calls carry `provider`, and call ids are unique per **agency + provider + call id**, not globally. |
| 13 | Long transactions | **Done** | `prepare_call` does the agent fetch, the labeler and the extractor with **no transaction open**. `process_call` then persists in one short transaction and re-checks the job lease and call state first. A test confirms the worker labels with transaction depth 0. |
| 14 | Calendar hours merged into the widest window | **Done** | `calendar_rules()` keeps per-calendar hours, and `business_hours` is set only when all calendars agree. The manifest gains optional `calendar_hours`. `checks.hours_verdict()` returns True, False or None: a booking is judged on its own calendar's hours. When calendar hours exist but the booking's calendar is unknown, the result is **unknown, never a violation and never permission**. The change reaches import, drafting, validation, Monitor, the Gate and the plugin. |
| 15 | Reporting clocks | **Done** | Reports count both calls and findings by when the call happened (`started_at`, falling back to receipt), so a replayed call no longer shows up as a recent failure. `reports.processing_lag()` reports webhook delay and processing delay separately. |
| 16 | Tenant isolation | **Partial** | Every v2 table carries `agency_id`. A test confirms that every v2 row belongs to its agency and that another agency cannot open it through `web.owned`. |
| 17 | Concrete defects | **Done** | See the table below. |

### The concrete defects (review §17)

| v1 | v2 |
|---|---|
| `gate._read_back()` returned the tool's own success when the calendar could not be read | It returns `status: unverified`, tells the agent not to confirm, and gives a "team member will confirm" line |
| `gate._calendar_has()` matched on contact and start time only | It also requires the calendar to match when the request names one |
| `plugin.core.done()` kept state in memory only | Optional durable `state_path` (SQLite) |
| `manifest.tool_capability()` guessed wrong (`get_schedule` came out as `book`, `update_booking` as `book`) | A read verb at the start of the name wins; update, move or change of a booking is a reschedule; `create_event` is a booking; Vapi `endCall` is recognised |
| `manifest.agent_fingerprint()` left out the destination | Destination is included when known |
| `pipeline.process_call()` extracted one commitment | Every booking write is its own commitment |
| `reports.agency_rollup()` used two different clocks | One clock: when the call happened |
| `cases.ensure_case()` made one case per finding | One case per incident |
| Gate allowed unreadable booking times "with a note" | Held as `unreadable_time` when any time rule applies (`unreadable_time: allow` opts out) |
| Gate passed every transfer | A transfer is blocked when the manifest says `handoff.on: never` |

---

## What Lignd can honestly guarantee (review §7)

| Capability | Guarantee |
|---|---|
| Block an unapproved tool action | Before it is forwarded, **if** the tool is routed through the Gate or wrapped by the plugin |
| Stop an unapproved booking | Before it runs, **only if** every record-changing route is protected (`routes.coverage().state == fully_protected`) |
| Flag an unapproved spoken promise | After it is said |
| Correct the agent's next response | Only where the runtime accepts a correction (plugin `check_speech`, `watch_*`) |
| Prevent a false confirmation | Only when the tool result and the read-back both pass through Lignd (`verify_write: on`) |
| Never book twice on a retry | When the operation is in `gate_operations`, or in the plugin's `state_path`. With no idempotency key downstream, Lignd promises never to retry *blindly*, not exactly-once. |

Speech correction is not the same as pre-action prevention, and should not be sold as if it were.

---

## Data model added in v2

All additive (`CREATE TABLE IF NOT EXISTS` plus `_ensure_column`), so a v1 database upgrades in place on start.

| Table | Role | Mutability |
|---|---|---|
| `webhook_inbox` | every delivery, deduped by provider, call, event and payload hash; raw body encrypted and purgeable | state only |
| `call_snapshots` | revisions of a call, ranked by provider event | **append-only** |
| `commitments` | everything the agent agreed to do on a call | status |
| `analysis_runs` | exactly which rules, readers and evidence judged a call | **append-only** |
| `incidents`, `incident_findings` | customer problems, and the findings that prove them | links are **append-only** |
| `tool_routes` | every action the agent can take, where it runs, whether Lignd intercepts it, and any recorded exception | discovery and exceptions |
| `gate_operations` | durable identity and state of each forwarded write | state machine |

New columns: `calls.provider`; `clients.provider`, `external_models`, `retention_days`; `call_state.latest_revision`,
`processed_revision`, `analysis_run_id`; `findings.commitment_id`, `incident_id`, `analysis_run_id`;
`cases.incident_id`; `observations.evidence_grade`, `source_updated_at`.

**Migration notes**
- New databases get `UNIQUE(agency_id, provider, retell_call_id)` on calls. A v1 SQLite or Postgres database keeps
  its old global `UNIQUE(retell_call_id)` until the table is rebuilt. That is harmless for one agency, and the
  rebuild should be done before onboarding a second one.
- An agent re-synced after upgrading has destinations in its snapshot, so its fingerprint changes once and shows as
  a drift finding. That is expected: re-approve, and from then on a change of destination is detected.
- Gate defaults changed: `unreadable_time: hold`. Clients whose tools book by slot id with no readable time need
  `unreadable_time: allow`, or time arguments added to the tool.

---

## Release gates

**First Monitor pilot (read-only)**
- Ingestion: duplicate, reordered and late events, a missing final event, partial transcripts. Tested in `WebhookInboxTests`.
- Evidence: two bookings on one call, a record changed after the call, a historical read with no update time.
  Tested in `CommitmentTests` and `TemporalEvidenceTests`.
- Reporting: a replayed call lands in its own period. Tested in `ReportingClockTests`.
- Security: v2 rows are tenant-scoped, payloads are encrypted and purged, outside models see redacted text or
  nothing. Tested in `TenantIsolationTests` and `PrivacyTests`.
- **Still to run:** `eval.acceptance --live` against a real HighLevel test sub-account, and `eval.replay --check-only`
  then the 30-day replay on the first partner's account.

**Gate enforcement**
- Coverage: every state-changing tool is listed, and enforce is locked while any of them bypasses Lignd. Tested in `RouteCoverageTests`.
- Operations: lost responses, reconciliation, no blind retry, shadow mode unchanged. Tested in `GateOperationTests`.
- **Still to run:** shadow mode on a live Retell or Vapi account with the agency reviewing proposed blocks, then `eval.gate_check`.

---

## Not done yet (and why)

- **Primary commitment reading in multi-booking calls.** Extra bookings are now found and checked from their own
  tool calls. But the transcript reader that extracts the *primary* commitment still keeps the caller's
  last-mentioned time. On "10 for me, and 11 for my son", it can attach 11am to the primary booking. Those cases
  end as unknown or contradicted, never a false "verified". The held-out evaluation only covered single-booking
  calls, so this needs measuring on multi-booking calls before any accuracy figure is quoted for them.
- **Automatic re-analysis** when a richer snapshot lands after a call was judged. It is flagged on `call_state`, not
  re-run. A re-run must create a new analysis run without disturbing the binding receipt chain.
- **Reschedule as a two-operation saga** on the Gate side. Monitor's reschedule check (both slots active, old
  appointment gone) is unchanged. The Gate records one operation per write; it does not yet link the create and the
  cancel.
- **`provider_connections` and an `agents` table** for agencies with several Retell or Vapi accounts, and the same
  model for record-system connections. v2 records the provider per client and scopes call ids, but credentials still
  live on the agency row.
- **Composite tenant foreign keys** `(agency_id, client_id)`. Isolation is enforced by queries and tested; the
  schema does not yet enforce it.
- **Worker operations:** lease renewal, retry classes (transient, permanent, auth, rate limit), alerting on stuck
  jobs, per-connector health and queue lag. Today a job is retired after 5 attempts.
- **Evaluation metrics per detection family** (precision, recall, unknown rate, coverage, segmented by platform and
  connector), and saving agency adjudications as labelled data. `analysis_runs` is the foundation for both.
- **Slot and resource availability.** Lignd checks hours, notice and the booking window. It does not prove a slot
  was free; where it cannot tell, the answer is unknown.
- **Personal names** in free speech are not redacted before outside models. Clients who cannot accept that should
  use `external_models: off`.
- **Separate policy-core package** (review §6). The byte-for-byte engine copy and its parity test stay for now.
