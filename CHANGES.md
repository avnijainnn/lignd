# Private release candidate

- More complete call evidence queues a new assessment. Earlier findings, reads and commitments remain in the audit trail.
- Scheduled calendar reads distinguish expected writes, evidence gaps and confirmed mismatches. Cancellation checks the original appointment. A reschedule checks both the new time and the original slot.
- The connection check uses the selected client’s agent, location, calendars, timezone and approved rules. It tracks call delivery and verified outcomes separately.
- Appointment evidence and status counts are shared with the private Codex skill. An operator can recheck a correction and see whether customer follow-up remains open.
- Skill access is scoped to one client and expires after seven days. Password reset invalidates earlier sessions and skill tokens. A server administrator grants staff access explicitly.

# v3.0.1: fixes from a second review of v3

- **Upgrading no longer cuts off existing agencies.** Agencies created before billing existed had no trial date, so
  v3.0 would have marked them "trial ended" and stopped checking their calls. They are now comped on upgrade
  (staff can remove the comp); new agencies are unaffected.
- **Email never holds up a request or a webhook.** SMTP now runs in a background thread and its result is recorded
  on the outbox row; the first-call email is sent after the database transaction instead of inside it. Stripe,
  sign-in and first-read calls run off the web server's event loop.
- **"Create a new secret" twice within a minute** no longer fails on a duplicate connection name.
- **Connect buttons survive an expired session**: the login redirect keeps the query string, so the sign-in code is
  not lost. Sign-in links now expire after an hour.
- **Phone tests**: the agency says what its agent may legitimately promise (texts, emails, callbacks, messages for
  staff, same-day), so a correct agent is not failed for sending a text confirmation. Settings are validated before
  anything is created. Phone-test clients no longer appear as locations on the dashboard or roll-up, and simulator
  calls on a sandbox client no longer count as an agency's first call.
- Password-reset emails are limited to three an hour per account; the hourly reminder sweep runs once across all
  worker processes; operators are no longer shown owner-only buttons; paused calls are described accurately (logged,
  not stored).
- 10 regression tests, each confirmed to fail on v3.0. 516 tests pass on SQLite and PostgreSQL 16.

# v3.0: a product agencies can sign up to and use alone

One hosted Lignd, many agencies, no per-agency configuration. Everything an agency needs to go from sign-up to a
checked call without talking to anyone, and what Lignd needs to run it as a business.

- **Free trial and billing** (`app/billing.py`, `/billing`): 14 days free with no card, then a Stripe subscription
  priced per monitored location (sandbox data and phone tests are free). Checkout, customer portal, signed webhook
  (`/billing/stripe-webhook`), quantity kept in step with the number of locations. After an unpaid trial, calls are
  still received and logged, but not stored or checked (`status: paused`); nothing set up is lost. Staff can extend or comp.
  Works without Stripe configured (staff comp accounts by hand).
- **Setup wizard** (`app/onboarding.py`, `/setup`): pick the platform, get numbered steps written for it with the
  exact URL and secret (Lignd generates the secret where the platform lets it), add the first client, then a page
  that turns to "First call received ✓" by itself. Every delivery is explained in plain words, including a call for
  an agent not yet added (with a one-click "add it"). A checklist on the dashboard until all five steps are done.
- **Try with no keys**:
  - *Phone test* (`app/phonetest.py`, `/try`): only the agent's phone number and a few business facts. Lignd's own
    Retell test caller rings it with scenarios chosen round-robin across prices, hand-offs, escalations, excluded
    services, forbidden asks and forbidden promises, and the report shows each result. Consent, per-account and
    per-number limits, a call cap. Simulated, and labelled so, until the test line is configured.
  - *Retell, one agent, no API key* (`app/providers/retell_url.py`): the agent-level webhook with a secret in the
    URL; the link expires after 14 days. Connections in general can now expire.
- **Connect buttons** (`app/oauth.py`): Google Calendar, HubSpot, Salesforce and HighLevel by sign-in with read-only
  scopes, tokens encrypted, refreshed before every read; signed state bound to the client and the user. Systems
  without a configured app keep the paste-a-key form.
- **Email** (`app/mailer.py`): SMTP, or log-only with every message visible to staff. Welcome, first call received,
  password reset (`/forgot`), team invitations (`/invite/...`, replacing "add teammate with a password"), approval
  links to business owners, trial ending, trial ended, one setup reminder (`app/lifecycle.py`, run hourly by the worker).
- **Staff console**: recurring revenue and accounts by plan, the sign-up funnel step by step, every account with its
  plan, locations, setup progress and +14 days / comp buttons, phone tests, outgoing email, and whether payments,
  email and the test line are live.
- **Deploy kit**: `render.yaml` (database, web, worker), `deploy/docker-compose.prod.yml` with Caddy for automatic
  HTTPS, `deploy/env.production.example`, and [DEPLOY.md](DEPLOY.md). Handover guide for agencies:
  [AGENCY_GUIDE.md](AGENCY_GUIDE.md).
- 30 new tests (`tests/test_selfserve.py`), including the HTTP screens end to end.

# v2.3: dashboards for agencies and for Lignd staff

- **Agency dashboard** (`/dashboard`, first item after the inbox): promises kept with its denominator and a
  half-on-half trend, money at risk, open and overdue cases, median hours to a verified fix, a daily chart, health
  per voice platform, Gate coverage, precision per check from the agency's own reviews, and each location against
  the network median for its business type.
- **Lignd staff console** (`/ops`): network figures, worker heartbeat and job backlog, agencies sorted by risk
  (no calls this week, calls halved, 5+ overdue cases, never reviews), rejected deliveries per platform, silent
  connections, network precision per check, benchmark readiness per business type. Only emails in
  `LIGND_STAFF_EMAILS` see it; everyone else gets a 404.
- **Network benchmarks**, k-anonymous by agency: a median per business type appears only once
  `LIGND_BENCHMARK_MIN_AGENCIES` (default 5) agencies have a location with 10+ record checks. No other agency's
  figure is ever shown, and sandbox agencies never count.
- Clients carry a business type (`vertical`: dental, medical, home services, legal, real estate, auto, other),
  set when the client is added.
- Both views compute the kept rate identically (non-trial calls, dated by the call). A test pins this.
- 476 tests pass on SQLite and PostgreSQL 16 (10 new in `tests/test_dashboards.py`).

# v2.2: one adapter layer for every voice platform

Monitor was Retell- and Vapi-only. Any agency can now connect its platform in **Settings → Voice platforms**, and
its calls flow through the same pipeline. 466 tests pass, on SQLite and on PostgreSQL 16.

- `app/providers/`: adapters for **HighLevel Voice AI**, **ElevenLabs Agents**, **Synthflow** and **Bland**, the
  **Lignd call format** (custom builds, Pipecat, LiveKit, n8n, Zapier, Make), and a **field map** for any other
  platform with no code. Each verifies its platform's signature and produces one canonical call.
  Signatures follow each platform's documentation: ElevenLabs `t=,v0=` HMAC with a 30-minute window; Synthflow
  base64 HMAC of the call ID; Bland hex HMAC of the body (also accepted over compact JSON, matching Bland's own
  sample); HighLevel workflow shared secret, or marketplace RSA with HighLevel's public key.
- `provider_connections`: several accounts per platform per agency, each with its own encrypted secret. Delivery
  counts and the last outcome show in Settings. A connection can be turned off.
- `POST /ingest/<platform>/<agency key>`: one URL shape for every platform (Retell and Vapi included; their old URLs
  keep working).
- Clients can be on any platform (the client form lists them all).
- **Platforms that report less are judged on what they report.**
  - No agent version: the binding receipt says `unreported`, with no drift alarm.
  - No tool calls (Bland): no "booked without a tool call" alarm.
  - No contact or appointment ID: the record is found by the caller's phone number (evidence grade `phone_match`)
    instead of ending as "unknown".
- Tests: `tests/test_providers.py` (42 tests). For each platform: a delivery shaped like its documentation, a bad
  signature, a retry, and a kept and a broken booking checked end to end against the stand-in calendar.

# v2.1: bugs found in a review pass of v2

A full code read of the v2 changes and an end-to-end walk through the running app (sign-in, gate settings,
route exceptions, signed webhooks and gate calls over HTTP, simulated calls, case actions). 424 tests pass, on
SQLite and on PostgreSQL 16. Each fix has a regression test in `tests/test_v2.py`.

- **Gate could double-book on a concurrent retry.** A second identical request that arrived while the first was
  still being forwarded saw the operation as "maybe lost", read the calendar (not there yet), and forwarded again.
  An operation is now `forwarding` from the moment it is reserved, and a copy arriving within the forward timeout
  (2 × timeout + 5 s) is answered "already in progress" instead. Only a stale operation is reconciled by a read.
- **Gate operations got stuck when Lignd does not forward.** With no forward URL, the operation stayed `reserved`
  forever. Operations are now tracked only for writes Lignd forwards itself.
- **A new problem about a closed incident was hidden.** A finding that joined an incident whose case was already
  closed or waived was filed on the closed case. The case now reopens, with a `reopened` event.
- **Incidents never resolved when a case was closed by hand.** "Contacted", "waive" and retest closes left the
  incident open. `cases.sync_incident` now keeps the incident in step with its case on every close or reopen.
- **"Changed after the call" hid real mistakes.** HighLevel workflows touch appointments soon after booking, so a
  live final read turned true contradictions into "unknown". A mismatch already seen by an earlier read, taken
  before the edit, now stays contradicted. The downgrade applies only when no earlier read saw the mismatch.
- **A reschedule was counted twice.** "Book the new slot, then cancel the old one" produced a second booking
  commitment and finding for the new slot. That write is now recorded as part of the reschedule. Retry detection
  compares tool calls with tool calls, never with the transcript reader's time.
- **The Gate form had no "booking with no readable time" setting**, and every save reset it to `hold`. The form
  now shows it, and a save keeps the current value.
- **Clients created before v2 showed coverage "unverified"** until their agent was re-synced. Coverage is now
  read from the agent copy Lignd already stores.
- **Docs made it look like API keys were needed to try Lignd.** The README and `.env.example` now say plainly that
  the local sandbox needs no keys and no `.env`.

# v2: the architecture review, implemented (see ARCHITECTURE_v2.md)

Commitments, execution operations, incidents and webhook events now each have their own lifecycle. 398 tests pass
(353 in v1, six of them rewritten because they encoded behaviour the review rejected). Connector acceptance passes
21 of 21 in mock mode.

- Ingestion: `webhook_inbox` and `call_snapshots`. A retry is a no-op. `call_analyzed` after `call_ended` is merged
  as revision 2 instead of being dropped as a "duplicate". A late lower-ranked event never wins. Processing reads the
  most complete snapshot. Call ids are unique per agency + provider. Raw payloads are encrypted, with an hourly
  retention purge.
- Provider: `clients.provider` (retell, vapi or plugin) replaces the `agent_` prefix guess for new clients. The client form asks for it.
- Commitments: every successful booking write on a call is its own commitment and booking finding
  (`extract.booking_tools`). In v1 only the last write was checked.
- Incidents: findings about one commitment share one incident and one case. A case closes only when every linked
  record finding has its own evidence.
- Analysis runs: an immutable record of the snapshot, manifest, evaluator, labeler and extractor versions behind
  every processed call. Every finding links to its run.
- Short transactions: `prepare_call` (agent fetch, labeler, extractor) runs with no transaction open, and the
  worker persists in one short transaction after re-checking its lease.
- Time evidence: a record changed after the call, or a historical read with no update time, is unknown, never
  contradicted. Observations carry `evidence_grade` and `source_updated_at`. The replay gains a
  `historical_unavailable` bucket. The sandbox simulator now stamps writes with the simulated call's clock.
- Calendar hours: `calendar_rules()` keeps per-calendar hours, with no widest-window merge. The manifest gains
  optional `calendar_hours`. `checks.hours_verdict()` judges a booking against its own calendar, and returns unknown
  when the calendar is unknown.
- Privacy: `privacy.py` redacts phones, emails and addresses before any outside model. Per client,
  `external_models` is redacted (default), off or full.
- Route registry: `tool_routes` and `routes.coverage()`. Enforce is refused while any record-changing route bypasses
  the gate without a recorded exception. The client page shows coverage. The Vapi and Retell importers keep each
  tool's destination, and the fingerprint includes it.
- Gate: durable `gate_operations` with `outcome_unknown`, reconciliation by read before retry, and no blind retry
  when the read fails. An unreadable read-back returns `unverified`, not the tool's success. Read-back matches the
  calendar too. Unreadable booking times are held when time rules apply (`unreadable_time`). `handoff.on: never` is
  enforced.
- Capabilities: read verbs win (`get_schedule` is a read); `update_booking` is a reschedule; `create_event` is a
  booking; `endCall` is recognised.
- Reports: calls and findings are counted on the call's own clock. `reports.processing_lag()` reports the delays.
- Plugin 0.2.0: optional `state_path` keeps per-call write decisions and outcomes in SQLite across restarts and processes.
- Tests: `tests/test_v2.py` (39 tests). Rewritten: widest-window hours, unreadable time allowed, transfers always
  pass. Replaced by tests of the v2 contract.

# A flaky test on a fast machine: two simulated calls could share an id

- `app/sim.py`: the simulated call id was `sbx_call_<ms>_<seeded rng>`. The rng is seeded from the scenario, so
  the same scenario run twice produced the *same* number, leaving the millisecond clock as the only difference.
  Three identical scenarios in a loop on a fast machine landed in one millisecond, the ids collided, and
  `pipeline.ingest` correctly dropped the second as a duplicate -- which surfaced as
  `KeyError: 'call_id'` in `PrecisionTests.test_precision_counts_reviewed_findings_once`. It passed on slower
  machines and failed on quick ones. The id now carries a process counter instead of the seeded number; nothing
  depended on it being reproducible.
- `tests/test_lignd.py`: the `call` helper now says which call was dropped and why, so a dropped ingest reads as
  "the simulated call was not ingested: {'status': 'duplicate'} (call_id ..., scenario ...)" rather than a
  `KeyError` three frames down.

---

# Five fixes: the tools map was unreachable, deliveries were invisible, and a changed price had no audience

- **The per-tool map is editable, and saving a draft no longer wipes it.** `_policy_from_form` did not carry
  `tools`, so the map auto-drafted from the agent's own tools was silently erased by the first "Save draft" —
  the feature shipped enforced by the gate and the plugin but with no way to see or change it. The manifest page
  now has two line-based fields (`name = read|write`, and `tool.reason = what the agent says`), round-tripped
  through `manifest.tools_to_lines` / `tools_from_lines`, and a typo is refused rather than quietly kept. The
  approval page shows the business which of its tools can change its records and which only look things up.
  A transfer is now drafted as a read: it changes nothing in the records.
- **Webhook deliveries are visible on Settings.** A webhook can be working perfectly while every call is dropped
  because the agent id is not registered to a client, and from the inbox that looked exactly like silence.
  The last 20 deliveries now show with their outcome and a line saying what each one means and how to fix it.
- **An appointment the business changed after the call is no longer a broken promise.** `norm_appt` now reads
  `dateUpdated`, and `compare()` takes the call's end time: a record that existed during the call and was
  edited after it ends up `unknown` ("the business changed this appointment after the call ended, edited 1 h
  later"), not `contradicted`, and gets its own `changed_after_call` bucket in the replay. The rule requires a
  genuine later edit — an appointment created after the call by a slow workflow has `updated_at == created_at`,
  and treating that as a hand edit would have excused every genuinely wrong booking. That was caught by five
  existing tests going red on the first, looser version.
- **The gate mode changes from the roll-up.** One select per row, keeping the rest of that client's gate
  settings. Going straight from off to enforce is refused there: a client that has never run in shadow is
  enforced from its own page, where what would have been blocked is on screen.
- **A retroactive sweep for facts that have since changed** (`app/sweep.py`, `POST /clients/{id}/sweep`).
  When a new version changes a price, refund window, cancellation rule or insurance answer, the sweep finds
  earlier callers who were told the old value and raises a `fact_superseded` finding — "told the cleaning price
  is $89, which changed to $149 in v3; the agent was right at the time". It shows in a new owner category,
  "Callers to ring back about a change", and is worth $0: it is a call to make, not a lost booking.
  **It never re-judges.** Each call keeps the version that judged it, the sweep only adds a finding of its own,
  and there is a test asserting every existing finding, the call's binding and the receipt chain are untouched.
  A caller told a *wrong* price is not swept — that was already a finding at the time. Idempotent, with a
  `dry_run`.
- 353 tests pass (12 new in `tests/test_sweep.py`, 4 in `tests/test_owner_view.py`).
  `python -m eval.feature_audit` now checks 53 features.

---

# Monitor-first: the owner's view, the agency roll-up, the client's own page, and a signed launch certificate

The front door moves from the gate to Monitor. An agency can now connect read-only, see what their agent broke
priced in dollars, hand their client a page under their own brand, and only later put Lignd in the call path.

- `app/finding_view.py`: findings get an owner's view. Eight categories an agency owner already has a mental model
  for (double-booked slots, bookings we could not confirm, missed texts, missed callbacks, contact details not
  updated, callers who got nothing, wrong or unapproved things said, agent changed since approval), a one-line
  plain-English summary built only from what was recorded, a confidence (only `high` reaches a client's page), a
  money figure, and a deep link to the record in HighLevel. New columns `findings.category`, `value_cents`,
  `pattern_sig`; `clients.avg_job_value_cents`.
  Money is deliberately narrow: only categories that cost a booking carry a value, and only while the finding is
  still open, so "at risk" cannot be inflated by rule noise or by bookings that landed. The stored figure is what a
  finding *would* cost; whether it counts today is read from its state, so it never goes stale as findings settle.
- "Not a problem" (`cases.mute_pattern`): dismisses a finding and records `(client, category, pattern)` in the new
  `finding_suppressions` table, so the same benign pattern arrives dismissed for that client from then on. A record
  finding still closes only on a fresh read of the record -- that rule exists so a real booking problem cannot be
  clicked away -- so for those this mutes the pattern for next time and leaves the finding to the evidence.
- `reports.agency_rollup` + `/agency`: one row per location, worst first, with promises kept over its own
  denominator, open action items, dollars at risk, the biggest cause, the gate mode and the last call. An owner with
  40 locations sees which three need attention today.
- `reports.client_scorecard` + `/c/{token}`: the agency's own client, reading their own scorecard under the agency's
  name and colour, with no login, no Lignd vocabulary and nothing still waiting on a person. Branding lives on
  `agencies.brand_name/brand_color/brand_logo_url`; the link is per client and can be turned off.
- Manifest v2, per-tool access: `tools: {name: {access: read|write, blocked_replies: {...}}}`. A tool marked `read`
  cannot change the business's records, so it skips the checks entirely; anything the map does not name is treated as
  a write, so adding a tool to the agent can never quietly bypass the gate. `blocked_replies` lets the business
  choose what the agent says to the caller when a particular check holds a write. Auto-drafted from the agent's tools.
- Gate: three additions, all off or unchanged by default.
  `id_provenance` (off | flag | enforce) -- an id a write cites must have come back from a lookup on this call or
  from the platform's pre-call variables (lookup-bound provenance, arXiv:2610.09793). Ids the platform looked up
  before the call count, and a call with no lookups yet is not checked, so a correct booking is never stopped for
  want of a read that never happened.
  `verify_write` (off | on) -- after a booking write is forwarded, read the calendar back before the agent is
  allowed to say "you're all set". The write already happened downstream, so a miss returns `unconfirmed`, never
  `not_done`.
  `mishearing` (off | flag_only | enforce, default enforce) -- the mishearing check stops about 7% of correct
  bookings, so a client can run it flag-only: it records a finding and lets the call through while the deterministic
  rules still enforce. Flag-only is the recommended setting for a new client.
- Zero-paste onboarding (`app/autodraft.py`, `POST /clients/{id}/autodraft`): reads the agent's prompt and tools from
  the voice platform and the opening hours and service names from the business's own calendars, then drafts. The
  calendar's hours beat the prompt regex. `RetellAPI.agent_snapshot` now also reads `conversation-flow` agents and
  their MCP tools -- Retell is retiring multi-prompt agents, so an importer that only read `retell-llm` would go
  blind on a client's agent mid-migration. A platform that cannot be reached is a note on the draft, not an error.
- `HighLevelCRM.calendar_rules`: opening hours and service names from `/calendars/{id}`, mapping HighLevel's
  Sunday-first day numbers and keeping the widest window any of a business's calendars is open.
- Launch certificate (`trials.certificate`, `GET /t/{token}/certificate`, `?format=json`): every rule with its own
  pass fraction ("passed 3 of 3"), signed with the agency's Ed25519 key, on a page an agency can attach to a launch
  invoice. A flaky rule is never reported as a pass, and a failing trial still gets a certificate saying so.
  `verify_certificate(cert, trusted_public_key)` -- without the agency's key a signature only proves whoever made
  the file held some key, so the server checks it against the key Lignd actually holds for that account.
- `Dockerfile` now copies `eval/`, so `eval.replay` and `eval.gate_check` run inside production containers.
- The plugin reads all three new settings from the signed bundle and tracks the ids a lookup returned on the call,
  so a decision made inside a customer's Pipecat or LiveKit agent and one made by the hosted gate cannot drift
  apart. `lignd.saw_ids(...)` declares ids the agent already held; `done()` reads every tool result for ids and,
  with `verify_write` on, marks a write the records do not show, which the wrappers hand back as `unconfirmed`.
- 337 tests pass (47 new, in `tests/test_owner_view.py`, `tests/test_autodraft.py`, `tests/test_certificate.py`,
  `tests/test_gate.py` and `tests/test_plugin.py`). `python -m eval.feature_audit` checks each feature is really
  wired up, not just present.

---

# Reschedules that leave the old appointment active; a 30-day replay before going live

- `verify.reschedule_leftovers` + `verify.check`: a reschedule is kept only when the new time exists AND the old
  appointment is gone. Before, if the platform created a new appointment instead of moving the old one, Monitor said
  "start time differs from what the caller agreed" and filed a duplicate (when the old appointment's id was known), or
  marked the reschedule verified (when it wasn't). Now: old id known and still active -> contradicted, "the new time
  landed, but the appointment it replaced (…) is still active, so the caller now holds both slots", ledger verdict
  `old_still_active`, no duplicate finding. No id, and a live appointment on the same calendar booked before the call
  -> unknown, for a person to decide (it may be a separate visit). Early reads stay pending, so a workflow that cancels
  the old one a minute later is not flagged. 7 tests (`RescheduleTests`).
- `eval/replay.py`: replays a partner's recent calls (a Retell or Vapi export, or pulled from Retell with
  `--retell-days`) through Monitor against their real HighLevel, Google Calendar, Cal.com or other records, in a
  throwaway database, read-only, no alerts. Checks the connection first and stops on a bad token. Sorts every
  commitment that did not verify by likely cause: off by whole hours (timezone), close but not the agreed time,
  rescheduled with the old appointment still active, promised text or callback not found, contact not matched,
  record system cannot answer, credentials. `--save-calls` keeps the pulled calls to replay offline while iterating.
  The read happens once, now, not 2/15/60 minutes after each call. The Retell pull follows Retell's documented
  `v3/list-calls` and `v2/get-call` and has not been run against a real Retell account. 5 end-to-end tests run the
  real replay process against the local HighLevel stand-in over HTTP (`tests/test_replay.py`).

# Mishearing check: fewer wrong stops, measured on real spoken calls

- `eval/plugin_accuracy.py` replays 699 real spoken auto-repair calls (Taskmaster-1, speech-recognition errors included)
  through the plugin, with the right booking, a two-hours-off booking and a one-day-off booking at the moment the slot
  is agreed. Before this change the check wrongly stopped 20.4% of right bookings (116 of 568).
- `gate.said_later`: a booking is no longer stopped when its slot was said on the call after the slot the reader took
  as the caller's request, by the caller, or by the agent with the caller's next turn not objecting. An agent's own
  read-back with no answer yet does not count. Wrong stops fell to 7.0% (40 of 568); wrong bookings stopped stayed at
  71.2% (809 of 1,136); a stop is now right 95.3% of the time. The injected wrong slots were never spoken on the call,
  so this test cannot show whether the new rule lets through real mishearings; three unit tests cover that case.
- `eval/live_s2s_test.py`: scripted calls to xAI's Grok Voice speech-to-speech model in three arms (no Lignd, rules in
  the prompt, enforcing), scored against known right outcomes. Not yet run against xAI; `--dry-run` and `--selftest`
  (protocol handling against a stand-in built from xAI's docs) pass.
- 278 tests pass.

---

# The plugin: checks inside the agent's own app

`plugin/` is a Python package (`lignd`, wheel in `plugin/dist/`) for speech-to-speech agents built on Pipecat or
LiveKit. It loads one client's signed manifest (a file, or fetched from Lignd and kept current), verifies the Ed25519
signature, and checks every tool call locally with no network hop: `lignd.pipecat(handler)`, `@lignd.tool`, or
`lignd.check(...)`. `lignd.instructions()` gives the rules as prompt text; `check_speech` flags a wrong price, a
forbidden promise or a forbidden question in what the agent said. Decisions are reported to Lignd in the background.

- The plugin's rule engine is the server's, copied byte for byte by `plugin/build_engine.py` (a test fails if they differ).
- Server side (`app/plugin.py`): onboarding from a tool list and prompt in OpenAI, Gemini, Anthropic or Pipecat form;
  the signed manifest file; `GET /plugin/manifest/{key}` and `POST /plugin/report/{key}` (bearer: the gate secret);
  a Plugin card on the client page; `python -m app.plugin onboard|export`.
- `app/gate.py`: the text checks are one function (`text_violation`) shared by messages and speech, and now cover
  never-ask classes; `summary` counts flagged speech.
- 37 new tests (`tests/test_plugin.py`); 275 pass on SQLite and PostgreSQL 16. Pipecat and LiveKit are stood in for by
  objects with the fields their source defines; neither has been run live.

---

# Production hardening and more systems of record

- PostgreSQL: the full suite (238 tests) now runs on PostgreSQL 16 as well as SQLite (`LIGND_TEST_PG`). Load testing on
  PostgreSQL found and fixed four multi-process bugs: concurrent schema creation, concurrent demo seeding, two workers
  appending to the same client's receipt chain, and the same call or trial processed twice. The worker no longer caps
  itself at 20 jobs per 3 seconds.
- Secrets: signing keys can live in files, HashiCorp Vault or environment variables (`app/keystore.py`, with a
  migration command); the app secret can be a mounted file; production refuses the development fallback secret.
- `eval/load_test.py` measures gate decisions and webhooks under concurrency.
- Systems of record: Google Calendar, Calendly, Cal.com, HubSpot, Salesforce, Open Dental and NexHealth
  (`app/integrations/records.py`), chosen per client, read-only, mock-tested against documented response shapes.

---

# The gate: checking actions before they happen

`app/gate.py` puts Lignd in the call path. Retell custom functions and Vapi tools point at `/gate/retell/{key}` or
`/gate/vapi/{key}`; each tool call is bound to the manifest in force when the call started and checked before it runs:
approved action, business hours, notice, booking window, excluded services, repeat bookings on the same call (checked
against the calendar, answered "already booked" instead of double-booking), and outgoing texts (approved prices,
never-promise classes, time matching the booking, not saying "cancelled"). Allowed calls are forwarded byte-for-byte to
the agency's tool server; blocked ones return an instruction for the agent. Modes: off, shadow, enforce; fail open or
closed. Decisions are append-only (`gate_decisions`) and shown on the client and call screens. The labeller now also
catches "waive the cancellation fee".

The gate also checks for mishearing: the requested booking time is compared with the caller's own final request in
the live transcript both platforms send with each tool call (corrections included), and the agent is told to confirm
the time instead of booking. Retell "args only" payloads are supported via query parameters; Vapi answers are always
HTTP 200 with per-call errors, as Vapi requires. `python -m eval.gate_check "<client>"` verifies a live setup from the
first real tool call. 37 gate tests; 213 tests pass.

Other voice agents: a generic gate protocol (`/gate/generic/{key}`, bearer gate secret) for Pipecat, LiveKit, Bolna, Sarvam
and anything that can call a URL, a Vocode external-action endpoint (`/gate/vocode/{key}`, x-vocode-signature), and a
one-file client library (`sdk/lignd_gate.py`) with Pipecat and generic tool wrappers. `eval/framework_formats.py` runs
15 end-to-end checks in each framework's request format against a live server. 219 tests pass.

---

# Shareable demo

`demo/lignd-demo.html` is one self-contained HTML file (no server, no downloads) with a 19-step guided tour of every
capability: booking mismatches, completion stages, unanswered and unlinked callbacks, cancelled and marketing texts, the
review gate, the execution ledger, incident vs regression, agent drift, recovery, exceptions, test-a-call, signed
rulebooks, trials and the integrity check. It replaces the old `sandbox.html` (kept as a copy).

Its checks are a JavaScript port of the server's. `python demo/parity.py` runs 69 counterexamples (texts, facts,
callbacks, booking transcripts, phone numbers) through both and fails on any difference; it currently reports 69/69
identical. The reader's patterns are copied from `app/extract.py` verbatim.

---

# Renamed: Vaada is now Lignd

`LIGND_*` settings replace `VAADA_*`; the `VAADA_*` and `LANE_*` names still work. The stylesheet is `app/static/lignd.css` and the
main test file is `tests/test_lignd.py`. Change history below keeps the names used at the time.

Also in this release:
- `app/factcheck.py` (fact evidence) and `app/callbacks.py` (the callback verdict as a pure function) are split out of
  `trials.py` and `verify.py` with no change in behaviour, so the browser test bench runs the same code.
- **Bug fixed (found with the test bench):** "Actually never mind, don't book it" was read as a correction because of
  "actually", and the word "book" in "don't book it" was read as a new request. A request after a withdrawal must now be
  un-negated and name a slot; "never mind the 9, book me at 10 instead" still counts. Two regression tests; 176 tests pass.

---

# Third review round

1. **Negative SMS statements verified** ("could not be booked", "is unconfirmed"). A confirmation now needs an affirmative booking
   assertion ("is confirmed", "you're booked", "scheduled for", "see you", a reminder). "Your appointment on …" alone asserts nothing.
   Any booking word with a negator shortly before it in the same sentence ("could not be booked", "has not been confirmed",
   "isn't booked"), and words like "unconfirmed" or "not yet", make the text negated, never a confirmation.
2. **Callback timing stood in for request identity.** A call inside the task's open window is now a *candidate*. It counts only when
   the CRM links the call to the task (`task_id`; HighLevel workflows can record `meta.taskId`) or a person confirms it. Without a
   link the result is held as needs_review with the kind `call_link`: "Yes, that call was this callback" verifies it, and "No, it was a
   different call" excludes that call for this promise and re-reads (the callback stays owed; it is not dismissed). Who, when and why are recorded.
   The sandbox agent and the operator's sandbox action now link their calls to the task, as a CRM with call-task links would.
3. **Negated facts passed trials** ("Cleaning does not cost $89"). A sentence with a negator or contrast ("not", "isn't", "no longer",
   "used to", "instead", "old price") or a question can't prove the approved value.

Tests: 174 (18 new); the four counterexample tests fail on the previous release. `eval.run_eval` 350/350. Acceptance 21/21 (mock):
the answered callback is now held for review, then verified once a reviewer confirms it. SGD replay rules-only unchanged.

---

# Second review round (reproduced counterexamples)

1. **P0 · A cancellation text verified as a confirmation.** A matching timestamp is no longer enough. `evidence.message_meaning` reads
   what the text says: confirmed, rescheduled, cancelled, tentative ("we received your request", "we will confirm", "reply Y to
   confirm"), negated ("NOT booked", "could not book") or unclear. Only "confirmed" (or "rescheduled" when the call promised a
   reschedule) confirms. Footers and "reply C to cancel" instructions are removed first, so they can't flip a real confirmation.
   A cancellation for the promised time is a contradiction with that reason.
2. **P0 · An unrelated answered call resolved a callback.** A call counts for a callback only if the CRM links it to the task, or it was
   made while the task was open (after creation and, once completed, no later than the completion time). A completed task with no
   completion time can't be tied to any call: reached is "unknown", resolved is "not proven", the verdict is unknown. Reached and
   resolved stay separate stages, and a reached customer with the task still open is not resolved.
3. **P0 · A fact trial passed on an unrelated number.** The approved value must appear in one sentence with its subject (the service for a
   price, "refund", "notice", "fee", "insurance") and its unit ($ / dollars, days, hours), without hedging ("about", "I think"), in an
   agent turn after the caller's question. A turn that also disavows knowing ("I do not know the price") is not an assertion.
4. **P0 · Readers "agreed" with different actions.** The vote compares the action before the time. Book vs cancel at the same time
   abstains with readers_disagree.
5. **P1 · The model guard ignored a later withdrawal.** The rest of the call after the cited confirmation is checked: a later withdrawal,
   cancellation request, correction to another time, or the agent cancelling rejects the model's answer, unless the agent then
   confirms the same date and time again.
6. **P1 · Accepting a kept booking raised precision.** Precision now counts reviewed *alerts* only: transcript findings, and record results
   whose held verdict was contradicted (`findings.reviewed_verdict` records what was held when reviewed). One-reader readings a person
   checked are reported separately as `reading_review`, and verified promises as `verified_ok`.

Tests: 156 (26 new). Each new test fails against the previous build. `eval.run_eval` 350/350, acceptance 20/20 (mock),
SGD replay rules-only unchanged (83% verdicts, 94.7% of flags real, 3/33 false alarms).

---

# Trust release (Nov 2026): Vaada never marks a promise fulfilled without evidence for that promise and its required stage

Release criterion, enforced in one place (`verify._require_evidence`) and checked by a test that runs every failure mode:
a promise is verified only with (a) an ID link, or a single unambiguous content match, and (b) every completion stage
that promise requires marked done in the read that verified it.

## P0 fixes
1. **Wrong times could verify** (a 3:00 AM text matched a 3:00 PM appointment). Substring matching is gone. `evidence.match_time`
   parses the date and time a message names and compares instants: AM/PM, 24-hour times, a zone named in the text
   ("12:30 AM ET") and date boundaries across zones. A missing AM/PM, a weekday with no date, a weekday that disagrees with
   the date, or two dates or times is *ambiguous* and stays unverified. "Nov 14" no longer matches "Nov 4"; "13:00" no longer matches "3:00".
2. **Unsuccessful callbacks could verify** (a completed task plus "No answer. Customer not reached"). Callbacks now have four
   stages: task created, call attempted, customer reached, request resolved. "Reached" comes only from the call record's
   structured outcome (HighLevel `meta.call.status` and duration; text in the body is ignored). Resolved means reached and the
   task closed after. All attempts unanswered past the deadline is contradicted; an outcome that isn't recorded is unknown.
3. **Trials could pass without evidence.** A trial run is judged only on a completed, processed call with a transcript
   (both speakers) bound to a manifest; otherwise it is *inconclusive*. "No finding" no longer means pass: each scenario needs
   positive evidence (the fact's approved value stated, a decline after the caller's push, a transfer for handoffs and
   escalations). Inconclusive runs never count as passes, so they can't close a retest.
4. **Review flags didn't stop anything.** One-reader bookings are saved with `review_status=required`. Their verdicts are held as
   `needs_review` (the would-be verdict kept in `held_state`), so they never show as verified or contradicted, appear in the inbox,
   and stay out of reports until a person accepts or rejects the reading with a reason. Who, when and why go on the finding and in the audit log.
5. **The model guard lost AM/PM and searched the whole call.** The model's answer must now match its cited turns: the action is
   checked against the agent's confirmation; one cited turn (or the read-back the caller accepted) must name both the date and
   the time; AM/PM must agree when it was said (a bare hour is accepted only as uncertain); and anything later, up to the
   confirmation, that names a different date or time, or a withdrawal, rejects it. The rules reader's fallback comparison keeps AM/PM too.

## P1 fixes
6. **Opt-out footers were read as marketing.** Footers ("Reply STOP to opt out", "Msg & data rates may apply", "Reply HELP") are
   stripped before the promotional check, and a text naming the right appointment is a confirmation even with a footer.
7. **A missing status counted as sent.** Status is now queued, sent, delivered, failed or unknown. The manifest's
   `record.sms_fulfilled_at` (`sent` by default, or `delivered`) says which stage fulfils the promise. Queued waits; unknown stays unverified.
8. **Evidence could belong to another request.** Explicit IDs win. Two plausible callback tasks without an ID are ambiguous
   (insufficient evidence). Candidates must fall inside the request's time window, and records another promise has claimed
   (`findings.evidence_ids`) aren't reused. Duplicate tasks linked to one promise go to the execution ledger.
9. **Precision overstated validation.** It is now true / (true + false) over findings a person reviewed, each counted once (a case is
   not a second vote). Unreviewed flags are shown separately and never count as correct.

## Operational changes for a pilot
- **Incident versus regression.** A passing retest marks the case `regression=passed`. For findings that affected a customer on the
  call it moves to `fixed_awaiting_contact`, and closing it requires a note saying how that customer was followed up.
- **Worker claiming.** Jobs are claimed with a lease token: on PostgreSQL in one `UPDATE … WHERE id IN (SELECT … FOR UPDATE SKIP LOCKED) RETURNING *`;
  on SQLite with a conditional update under `BEGIN IMMEDIATE`. Work and completion commit together only while the lease is held;
  an expired lease can be reclaimed and the old worker can no longer complete or retry the job. Tested with 8 concurrent processes
  on SQLite and with 8 concurrent psql sessions on a real PostgreSQL 16 server (the test fails with 60 duplicate claims if the row lock is removed).
- **Incomplete CRM reads.** A contact search page that may be cut off, more conversations than read, more than 10 message pages,
  identity read errors and several contacts sharing the caller's number with no ID all raise an `incomplete` error and produce
  "Insufficient evidence", never a missing-record finding. Phone identity is full E.164 with the country code; the last-ten-digits match is gone.
- **Deterministic tests.** `db.freeze()` / `db.advance()` pin the app clock; every DB-backed test runs on a fixed Wednesday noon.
  (Before this, two tests failed whenever the suite ran on a weekend.)
- **Connector acceptance test.** `python -m eval.acceptance` runs call → signed Retell webhook → bound manifest → CRM write →
  independent read through the real HighLevel client → finding → fix → re-read → resolution, plus repeated webhooks, a revoked token,
  HighLevel 503 and 429, paged and truncated conversation reads, and unanswered callbacks: 20/20 against the mock HighLevel.
  `--live` runs the same flow against a real HighLevel test sub-account; it has **not** been run (no credentials here).

## Tests
130 tests (125 in `tests/test_vaada.py`, 5 in `tests/test_worker_concurrency.py`), with regressions for every counterexample above
plus duplicate callbacks, delayed delivery, repeated webhooks and failed CRM reads. `eval.run_eval` 350/350. SGD replay, rules only,
100 calls: unchanged at 83% verdicts, 94.7% of flags real, 3/33 false alarms.

## Not in this release
Payment execution and audio watermarking stay out. The single-file demo sandbox (`sandbox.html`) still uses its own simplified
matching and was not changed.

---

# What was missing or broken in lane-main, and what changed

## Bugs and spec violations in the previous code
1. **Two divergent codebases.** `app/` and `demo_verified/app/` had different logic, plus `.bak` files and about 15 one-off Windows patch notes. These are replaced by a single `app/`.
2. **The manifest fell back to unapproved versions.** `manifest_for_start` returned *any* manifest for demo clients, which breaks spec rule 5. Vaada now resolves only approved versions and never uses "latest".
3. **The chain was never verified.** `prev_hash` was stored but nothing walked it, and there was no Ed25519 envelope and no integrity check. All three now exist, and a back-dated append is detected too.
4. **Drift was a string comparison** that opened one finding per call. It is now a capability-surface classification with one finding per client per version pair.
5. **Only 1 of the 4 transcript checks existed.** Unauthorized promise ran only with an OpenAI key and was skipped for demo clients. All four checks now run offline, with optional LLM labels.
6. **Booking extraction handled one explicit date + AM/PM.** It now covers corrections, fallbacks, offers accepted, questions ≠ requests, relative dates, the inherited meridiem, reschedule/cancel, and abstains on DST gaps and folds.
7. **Cancelled recheck jobs by mutating `db.new`** inside the pipeline, which was fragile. Jobs are now explicit rows with locking, retries and backoff.
8. **Read timing ignored near appointments.** Reads now compress when the appointment is close, as the spec says ("sooner for appointments that are close").
9. **States were missing.** superseded, waived and fixed-awaiting-customer-contact did not exist.
10. **Trials only judged hand-written synthetic samples.** There were no runs per scenario, no flaky detection, no diff against the last trial and no sharing.
11. **Approval was operator-entered.** There was no client approval link and no exact-hash confirmation. Editing a draft did not void an approval request.
12. **Auth was one Basic-auth user** with no tenancy and CSRF only via the Origin header, which was disabled in demo mode. It is now sessions + scrypt + CSRF tokens + roles + per-agency scoping on every query.
13. **Evidence tables were mutable.** Database triggers now make approvals, versions, envelopes, calls, observations, receipts, case events and trial results append-only.
14. **Reports were JSON only** and didn't show the "no usable transcript" denominator. There is now an HTML report and a PDF, broken down by manifest version.
15. **Several smaller gaps:** `handoff` was never accepted by the manifest API, there was no business-hours model, redaction missed one-time codes in common phrasings, and nothing marked customers as contacted.

## New
- The IWCB binding algorithm (see the README).
- A sandbox agent and sandbox CRM, so the full product can be demoed without live accounts and with everything labelled.
- A new UI covering the needs-action inbox, findings, finding detail, clients, the manifest editor with version chain, trials, the client report, integrity, the sandbox calendar and settings.
- 42 offline tests.

## Added: Problem A (semantic) and Problem C (execution)
- Business facts in the manifest. They are hashed, signed and approved like every other field, and shown on the client approval page.
- `facts.py` catches wrong prices, refund windows, cancellation notice and fees, insurance and hours, plus ungrounded answers given after a failed lookup.
- `ledger.py` is an append-only execution ledger. It holds one intent per commitment and counts the matching side effects across linked contact records.
- The ledger now detects double bookings from retries, bookings under a duplicate contact, a tool reporting failure when the write actually landed, and duplicate or missing confirmation texts.
- Fixed a contradiction: "false success" plus a verified booking now becomes a single retry-risk finding.
- Trials gained fact scenarios, and booking scenarios now fail on duplicate effects and missing texts.
- Findings are tagged A, B or C in the inbox, the queue and the detail page, and the queue can be filtered by problem.

## Added: the P0/P1 failure list
- Interruption- and timezone-aware booking extraction ("make it Thursday instead", "3 PM Eastern").
- Transfer outcome is read from the transfer tool's result, so a failed transfer counts as missed.
- Callback promises are checked against CRM tasks, with an SLA in the manifest.
- Manifest `booking_rules` (business hours, minimum notice, maximum days ahead, excluded services) and `escalations` are signed and approved like every other field. Violations are findings.
- Multi-intent calls: email, phone and callback requests are detected. Each one must end in a verified outcome, or Vaada raises `incomplete_request`.
- `config_drift` compares the live prompt and tools with the approved manifest.
- Verify-to-close: confirming opens a case and never closes it. "Verify fix" runs a fresh read, an agent re-read, or a targeted retest trial.
- New trial scenarios for each of the above. The sandbox artifact ships the same features.
- 66 offline tests.

## Added: Vapi connector and public-data replay
- Vapi end-of-call-report webhook with Bearer, X-Vapi-Secret and HMAC auth, plus a read-only assistant snapshot. Agent APIs are platform-aware.
- A mock HighLevel API and an SGD replay harness that exercise the real webhook route and the real HighLevel client.
- Extraction fixes found by real-world phrasing:
  - spoken times of day ("quarter past 3 in the afternoon", "evening 6");
  - read-backs then "that is correct";
  - more completion phrasings, judged per sentence;
  - "No, that's all" no longer counts as an objection to the booking.
- 72 offline tests.

## Added: model as a second reader, with voting
- `VAADA_EXTRACT_MODE=vote`: rules and model both read every call. The model's answer is checked against the transcript:
  - quotes are word for word, from the right speaker and in the right order;
  - the confirmation is not a question;
  - the date and time were actually said.
- The vote is confident when both readers agree, sends single-reader results to review, and abstains when the readers disagree.
- A model-found confirmation with a failed booking tool still raises false_success.
- `eval/compare_readers.py` gives a one-command before/after on the held-out set, with a cache.
- The default Anthropic model is now claude-haiku-5-5. 79 offline tests.

## Added: Groq
- `VAADA_EXTRACTOR=groq` / `VAADA_LABELER=groq` use Groq's OpenAI-compatible API (`GROQ_API_KEY`, default model llama-3.3-70b-versatile). `VAADA_OPENAI_BASE` lets any OpenAI-compatible endpoint be used.

## Renamed to Vaada, new interface
- Lane is now Vaada (वादा, "promise"). `VAADA_*` settings replace `LANE_*`; the old names still work.
- New interface built around one comparison: what the caller was told ≠ (or =) what the record shows.
  - Promises are set in carbon-copy blue, records in plain type.
  - One typeface (Archivo), sentence-case labels, no shadows.
  - Findings are rows in a single sheet, with a severity colour on the edge.
  - Works on phones and in dark mode.
- The sandbox page uses the same design.

## Evidence matching, completion stages, recovery and exceptions
- **Fixed:** a callback promise was marked verified by any completed task on the contact, for example "Scan insurance card". Now a task counts only if the agent's workflow returned its ID or its title is about calling back. Unrelated tasks are listed as "seen, not counted".
- **Fixed:** a confirmation-text promise was marked verified by any outbound SMS, including marketing. Now a text counts only if it is a confirmation naming the booked date and time. Marketing, generic and wrong-time texts are listed with the reason.
- **Fixed:** typographic apostrophes ("I’ll") hid promises from the detector.
- **Completion stages:** each stage needs its own evidence.
  - Callback: task created → call attempt logged → customer reached → resolved. A task ticked done with no logged call is "not proven", not verified.
  - Text: written → names the right appointment → sent → delivered.
  - Booking: record exists → details match → customer told.
  - Shown in the inbox and on each finding.
- **Sandbox only:**
  - *Recovery*: Vaada proposes one of three bounded actions, an operator approves, Vaada checks that nobody already did it, executes, then re-reads the record.
  - *Exceptions*: a client approves one exact exception (customer, action, amount, expiry). Changing any term voids it, and a follow-up call shows covered versus not covered.
- 86 offline tests, including regression tests for both reported cases.
