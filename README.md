# Lignd

**Private release candidate based on v3.0.1.** See [the private setup and skill guide](PRIVATE_RELEASE.md).

> **v3.** One hosted Lignd with a 14-day free
> trial and per-location Stripe billing, a setup wizard per voice platform with a live "first call received" check,
> Connect buttons for Google Calendar, HubSpot, Salesforce and HighLevel, and two ways to try it with no keys (a
> phone-number test, and a Retell trial link for one agent). Email for resets, invitations, approvals and alerts.
> Dashboards for agencies and for Lignd staff (revenue, trials, sign-up funnel).
> **Hosting it: [DEPLOY.md](DEPLOY.md). What to give agencies: [AGENCY_GUIDE.md](AGENCY_GUIDE.md).**
>
> **v2.** The architecture review is implemented: webhook inbox and call snapshots, multiple commitments per
> call, incidents, analysis runs, time evidence, per-calendar hours, privacy controls, an execution route registry
> with enforcement coverage, and durable gate operations. See [ARCHITECTURE_v2.md](ARCHITECTURE_v2.md) for what
> changed, why, and what is still open.

Lignd holds AI phone agents to what each business approved, and checks that what they promised actually happened in the business's records.

Each client gets a **manifest**: a versioned, hashed, Ed25519-signed list of what its agent may do, ask and promise, approved by the business (or by the agency on its behalf, and always shown as such). Lignd uses it three times:

- **Trials** compile a test call from every manifest rule, run each 2–3 times, and judge the transcript and a fresh calendar read.
- **Gate** sits in the call path: the agent's tool calls go to Lignd first, are checked against the manifest in force, and only allowed actions continue to the agency's own tool server. Blocked actions never happen, and the agent is told what to say instead.
- **Monitor** binds every real Retell call to the manifest version and agent version in force when the call *started*, runs the transcript checks, and confirms that bookings landed in HighLevel. Lignd is read-only: it never writes to a customer system (the gate forwards allowed requests to the agency's tool server, which does the write).

## Run it

**No API keys, accounts or `.env` file are needed to try it.** Locally, Lignd creates its own development secret,
uses a SQLite file, and the sandbox runs against a stand-in HighLevel and simulated Retell calls.

```bash
pip install -r requirements.txt
uvicorn app.web:app --reload    # http://localhost:8000
```

Click **Open sandbox workspace** on the sign-in page (the first time takes about a minute while it seeds). You get a sandbox agency with three synthetic clients, a week of simulated calls, two trials and open cases. Everything sandbox is labelled.

Keys only come in when you connect real systems: a Retell or Vapi API key and a HighLevel token (entered in
**Settings** and on each client, not in `.env`), or an OpenAI/Anthropic key if you switch the optional model reader
on. `.env.example` lists the server settings for a production deployment; copy it only when you deploy.

Production layout (Postgres plus a separate worker):

```bash
docker compose up --build       # web :8000, worker, postgres
```

Tests: `python -m unittest discover -s tests -v`. Test provider calls use fixtures. PostgreSQL claim tests run when PostgreSQL binaries are available.

Connector acceptance: `python -m eval.acceptance` (mock HighLevel, runs anywhere) and `python -m eval.acceptance --live` (a real HighLevel test sub-account; see the docstring in `eval/acceptance.py` for the variables). Run the live mode once before a pilot.

## Testing it

Four levels, cheapest first. The first two need nothing but the repo.

```bash
# 1. the suite
python -m unittest discover -s tests -v

# 2. is every feature actually wired up (not just present)
python -m eval.feature_audit

# 3. the plugin's engine is still the server's, byte for byte
python plugin/build_engine.py --check

# 4. the same suite on the production database
LIGND_TEST_PG=postgresql://localhost/lignd_test python -m unittest discover -s tests
```

One test file per area: `test_lignd.py` (manifest, binding, pipeline, cases), `test_gate.py` (the gate, including
tool access, mishearing modes, id provenance, read-after-write), `test_owner_view.py` (categories, summaries,
money, muting, roll-up, client page), `test_autodraft.py` (conversation-flow pull, calendar hours, drafting),
`test_certificate.py` (pass fractions, signing, forgery), `test_plugin.py` (the plugin, and that every gate
setting reaches it), `test_records.py`, `test_replay.py`, `test_hardening.py`, `test_worker_concurrency.py`.

### By hand, against the sandbox

```bash
uvicorn app.web:app --reload        # then "Open sandbox workspace" on the sign-in page
```

Everything below works on seeded data, with no accounts connected:

| Check | Where | What should happen |
|---|---|---|
| Roll-up | `/agency` | Locations worst first; promises kept shows its denominator; money at risk is only open findings |
| A finding reads plainly | `/findings` → one finding | A sentence naming the caller's last four digits and the appointment time, a confidence, a value, a link to the record |
| Muting | a finding → **Not a problem** | It dismisses, and the next finding with that pattern for that client arrives dismissed |
| A booking problem cannot be clicked away | a `booking` finding → **Not a problem** | The pattern is muted, the finding stays: record findings close only on a fresh read |
| The client's page | client page → **Create the client's link** → open it | Agency branding, promises kept, plain issues, no rule names, nothing still awaiting review |
| Booking value | client page → what one booking is worth | Money figures across the roll-up and the report change with it |
| Certificate | a finished trial → **Share with client** → the certificate link | One row per rule, "passed 3 of 3"; a flaky rule never reads as a pass; `?format=json` carries the signature |
| Gate settings | client page → Gate | Mishearing flag-only, id checks, read-back; all three reach the plugin bundle at `/clients/{id}/plugin.json` |
| Zero-paste draft | manifest page → **Draft from the connected accounts** | A draft appears with notes on what was read; nothing is active until approved |
| Tools, read vs write | manifest page → the tools fields | Drafted from the agent's own tools; saving keeps them; `x = raed` is refused |
| Webhook deliveries | `/settings` | Every delivery with its outcome and what to do about it |
| Mode from the roll-up | `/agency` → the mode select | Changes that client only; off → enforce is refused until it has run in shadow |
| Who needs telling | change a price, approve it, then manifest page → **Who needs telling about v2?** | Earlier callers told the old value appear as callers to ring back; their original findings are untouched |

### Before a real account

In this order, because each one can only be checked where the previous one worked:

1. `python -m eval.acceptance` (mock HighLevel), then `--live` against a test sub-account.
2. `python -m eval.replay --check-only` on the partner's token, then the full 30-day replay.
3. The calendar read and the Retell agent pull on one real account — both are written from the public docs and
   covered only by stand-ins here.
4. The gate on one real Retell or Vapi agent in shadow mode, then `python -m eval.gate_check`.
5. The plugin inside a real Pipecat bot and a real LiveKit agent.

## The 3-minute demo, screen by screen

1. **Manifest** (Clients → Bright Smile Dental → Manifest). v2 was approved by Dr. Priya Patel (client) for agent v14. The version chain on the right shows the hash, prev-hash, signature and effective interval of each version. Click **Edit a copy**, tick a box, then **Create approval link**. Open the link in a private window to see what the business owner sees, and approve.
2. **Trial**: click **Run trial**. 17 scenarios × 3 runs. Failures show the rule, the transcript clip and promised-vs-calendar. Flaky scenarios are marked. Use **Share with client** to make a read-only link.
3. **Monitor**: on **Needs action**, the top card is "not 9, make it 10". The caller agreed 10:00 and the calendar shows 9:00, so the finding is contradicted, stamped with manifest v2 and agent v14.
4. **Fix and verify**: click **Fix in sandbox HighLevel**, move it to 10:00, click **Re-check calendar** and the case closes as verified. Customer contact is tracked separately.
5. **Client report**: shows denominators, a breakdown by manifest version and who approved each one. **Export PDF**.
6. **Integrity** (manifest page): re-derives every binding.
7. **Lone Star Plumbing**: the running agent v8 gained a `cancel_appointment` tool that the manifest never approved. That raises one *capability-expansion* drift finding, not one per call.

## How an agency starts (read-only first)

The order matters: nothing in the call path until the findings have earned the agency's trust.

1. **Connect read-only.** HighLevel with read scopes, plus the Retell or Vapi account. Nothing is rerouted.
2. **Draft the manifest with nothing to paste.** `POST /clients/{id}/autodraft` reads the agent's prompt and tools
   from the platform and the opening hours and service names from the business's own calendars (`app/autodraft.py`).
   The business approves it. A platform that cannot be reached is a note on the draft, not a dead end.
3. **Replay their last 30 days.** `python -m eval.replay --check-only`, then the full replay, against their real
   records in a throwaway database. This is the conversation that sells: *in 30 days, 14 bookings never landed and
   6 callers held two slots.*
4. **Watch live, read-only.** Monitor confirms each promise against the records. Findings arrive in the owner's
   vocabulary, priced, with a link to the record to fix.
5. **Hand the client their own page.** `/c/{token}`, under the agency's name and colour, no login.
6. **Only then, the gate.** Shadow mode first, then enforce, with the mishearing check on flag-only.

## Dashboards

- **`/dashboard`** is for the agency owner. It shows promises kept, money at risk, cases and time to fix,
  platform health, Gate coverage, precision per check, and each location against the network median for its
  business type.
- **`/live`** checks the web service and database. **`/health`** returns HTTP 503 if the worker is stale or the job queue is backlogged.
- **`/ops`** is the Lignd staff console. It covers every agency, worker health, silent connections, and
  benchmark readiness. A server administrator grants staff access to a verified operator account. See [staff setup](DEPLOY.md).
- Benchmarks stay hidden until `LIGND_BENCHMARK_MIN_AGENCIES` (default 5) agencies contribute, and they only ever
  show a median.

## What an agency sees

- **`/agency`** — one row per location, worst first: promises kept over its own denominator, open action items,
  dollars at risk, the biggest cause, the gate mode, the last call.
- **A finding** — one plain sentence ("the caller on …7221 holds two appointments after a reschedule — one of them
  is Tue 17 Nov, 4:00 PM"), a confidence, a money figure, and a deep link to the record. **Not a problem** dismisses
  it and mutes that pattern for that client from then on.
- **`/c/{token}`** — the client's own page: promises kept, what was caught, what was fixed. Only findings Lignd is
  sure about appear; a reading still waiting on a person does not go in front of the business whose phone it is.
- **`/t/{token}/certificate`** — a signed launch certificate, every rule with its own pass fraction, for the
  $300–$500 launch invoice. A flaky rule is never shown as a pass, and a failing trial still gets a certificate
  saying so.

Money figures are estimates from each location's average booking value (`clients.avg_job_value_cents`, $350 until
it is set), and only count categories that cost a booking, only while the finding is still open. A rule violation is
a risk, not lost revenue, and is worth zero on purpose.

## Three problems, three checks

| Problem | Question | How Lignd checks it | Findings |
|---|---|---|---|
| **A · Semantic** | Was what the agent *said* true for this business? | Client-approved **business facts** in the manifest (prices, refund window, cancellation notice and fee, insurance, hours). `facts.py` extracts factual claims from agent sentences and compares them deterministically; no approved fact means no verdict. A claim made right after the agent's own lookup failed, and not backed by a fact, is flagged as ungrounded. | `wrong_information`, `ungrounded_answer`, plus forbidden asks and promises |
| **B · Outcome** | Did the promised thing actually happen? | Fresh reads of the record: the calendar for bookings, reschedules and cancels; the conversation for promised text confirmations. | `booking`, `message_promised`, `false_success`, `unrequested_booking`, `missed_handoff` |
| **C · Execution** | Did it happen exactly once? | The **execution ledger** (`ledger.py`) records an intent per commitment and, on every read, counts the real side effects across contact records that share the caller's phone. Verdicts: none, once, duplicate, landed despite failure. Retries in the tool trace are counted. Every reconciliation is appended to `ledger_entries`. | `duplicate_effect`, `retry_risk` |

Monitor is read-only, so on its own C is detection, not prevention. The **gate** (below) adds prevention: a repeat of an identical booking on the same call is checked against the calendar first, so a retry after a timeout cannot land a duplicate.

## The gate: checking actions before they happen (`app/gate.py`)

```
caller ──voice──▶ voice agent ──tool call──▶ Lignd gate ──allowed──▶ agency tool server ──▶ HighLevel
                                                │
                                                └─blocked──▶ "not done, tell the caller: …" back to the agent
after the call: webhook ──▶ Lignd monitor (fresh reads prove the allowed actions landed)
```

Three settings are off or unchanged by default and are turned on per client:

| Setting | Values | What it does |
|---|---|---|
| `mishearing` | `off` · `flag_only` · `enforce` (default) | The check stops ~7% of correct bookings, so `flag_only` records a finding and lets the call through while the deterministic rules still enforce. Recommended for a new client. |
| `id_provenance` | `off` (default) · `flag` · `enforce` | An id a write cites must have come back from a lookup on this call, or from the platform's pre-call variables. A call with no lookups yet is not checked, so nothing correct is stopped for want of a read that never happened. |
| `verify_write` | `off` (default) · `on` | After a booking write is forwarded, read the calendar back before the agent may say "you're all set". The write already happened, so a miss returns `unconfirmed`, never `not_done`. |

A tool the manifest marks `read` skips the checks entirely; anything the manifest does not name is treated as a
write, so adding a tool to the agent cannot quietly bypass the gate. `blocked_replies` on a tool lets the business
write what the agent says to the caller when a particular check holds a write.

For every tool call (Retell custom function or Vapi tool) the gate binds the call to the manifest in force when it *started* (same IWCB rule as Monitor), then decides deterministically, with no model in the path (typically under 10 ms):

| Check | Blocks |
|---|---|
| Action approved? | `cancel` / `reschedule` when the manifest only allows `book`; unknown tools if the client chooses |
| Booking rules | outside business hours, less than the minimum notice, beyond the booking window, excluded services |
| What the caller said | a booking time that differs from the caller's own final request in the live transcript (Retell and Vapi both send the conversation so far with each tool call). The same reader as the post-call check is used, corrections included ("not 9, make it 10"); the agent is told to confirm the time with the caller. If am/pm had to be inferred, it is noted, not blocked |
| Repeats | a second identical booking on the same call when a read-only calendar check shows the first one landed (answered "already booked" instead) |
| Outgoing texts / emails | prices that differ from the approved facts, never-promise classes (discounts, waived fees, refunds, guarantees), a confirmation whose time differs from the booking made on this call, or one that says the appointment was cancelled |

Decisions are `allow` (the request is forwarded **byte-for-byte**, signature headers included, to the agency's tool URL), `block` (the agent receives `{"status":"not_done","lignd":…,"say_to_caller":…}`) or `already_done`. Every decision is appended to `gate_decisions` (append-only) with the manifest hash, and shows on the client and call screens.

Per-client settings (client screen → *Gate*):
- **Mode**: `off`, `shadow` (check and log everything, block nothing; use this first), `enforce`.
- **If Lignd can't decide** (no manifest in force, internal error): let the action through, or block it.
- **Tools the manifest doesn't cover**: allow and log, or block.
- **Forward URLs**: `tool_name = https://…` per tool, plus a default. With no forward URL the gate answers `{"status":"allowed"}`, so it can also be used as a check-only tool the agent calls before acting.

Endpoints: `POST /gate/retell/{key}` (verified with the agency's Retell key, same signature as webhooks) and `POST /gate/vapi/{key}` (Vapi bearer / secret / HMAC). Mixed Vapi requests forward only the allowed tool calls and merge the results.

Platform details the gate follows (from the Retell custom-function and Vapi custom-tool docs):
- Retell sends `{"name", "call", "args"}`, and `call` carries the transcript so far. If Retell's *Payload: args only* option is on there is no call object; then add `?agent_id=<agent>&call_id={{call_id}}` to the gate URL, and the mishearing check is skipped. Retell retries (`max_retry`) are safe: a repeat booking is checked against the calendar.
- Vapi ignores any status other than 200, so every Vapi answer is 200 and problems go in each result's `error`. Results are flat strings, one per `toolCallId`.

**Other voice agents.** Besides Retell and Vapi the gate speaks two more protocols (secret from *Settings → Other voice agents*):

| Platform | How to connect | What Lignd gets |
|---|---|---|
| Pipecat | `llm.register_function("book_appointment", gate.pipecat(book))` with `sdk/lignd_gate.py` | tool name, arguments, the LLM context (so mishearing is checked) |
| LiveKit Agents | `@function_tool()` on top of `@gate.tool(...)`; the wrapper keeps the function's signature, so LiveKit still builds the schema | arguments; pass `transcript=` to enable the mishearing check |
| Bolna | set the custom function's URL to `/gate/generic/{key}?agent_id=<agent>&tool=<name>` and its API token to `Bearer <gate secret>` | the templated arguments only (Bolna sends no call object) |
| Vocode | external action URL `/gate/vocode/{key}?agent_id=<agent>&tool=<name>`, signature secret = the gate secret | the arguments; answers come back in Vocode's `{"result", "agent_message"}` shape |
| Sarvam, anything else that can call a URL | `POST /gate/generic/{key}` with `{"tool", "args", "call": {"id", "agent_id", "transcript"}}` and `Authorization: Bearer <gate secret>` | whatever the request carries |

The client library sends `check_only`, so Lignd only decides and the framework runs its own tool. Without a call id, each request stands alone (no repeat or text-versus-booking checks across requests). `python eval/framework_formats.py <db>` runs Bolna-, Vocode-, Pipecat- and LiveKit-format requests against a running Lignd server; the formats were rebuilt from each project's source code and docs, and none of those projects' code is run.

**Checking a live setup.** After pointing one agent at the gate (shadow mode is fine), make one real test call and book something, then run `python -m eval.gate_check "<client name>"`. It reads the gate's records and checks the request was authenticated, the call object and live transcript arrived, the arguments gave a start time, the caller's request was read, the allowed call reached your tool server, and the timings. The client screen shows the same "last request" panel.

## Voice platforms: one way in for every agency (`app/providers/`)

Monitor works with any voice platform that can tell Lignd a call has finished. Retell and Vapi have their own
webhooks (Settings → Retell / Vapi). Everything else goes through the **adapter layer**: the agency connects the
platform in **Settings → Voice platforms**, pastes that platform's signing secret, and points the platform's
post-call webhook at `/ingest/<platform>/<agency key>`.

Each adapter does two things: it checks the platform's signature, and it turns the platform's payload into one
**canonical call**. Everything after that (webhook inbox and dedupe, snapshots, binding, checks, record reads,
cases, reports) is the same for every platform.

| Platform | Signature Lignd checks | Agent ID on the client | What its webhook carries |
|---|---|---|---|
| Retell | `x-retell-signature` | Retell agent ID | transcript + every tool call with arguments and results |
| Vapi | Bearer, `X-Vapi-Secret` or HMAC `x-signature` | assistant ID | transcript + tool calls |
| HighLevel Voice AI | `X-Lignd-Secret` set by a HighLevel workflow, or marketplace `x-wh-signature` (RSA, with HighLevel's public key) | `agentId` | text transcript, contact ID, executed actions (booking action has the calendar, not the time) |
| ElevenLabs Agents | `ElevenLabs-Signature: t=…,v0=…` (HMAC-SHA256 of `t.body`, 30-minute window) | `agent_id` | transcript turns with tool calls and results, agent version |
| Synthflow | `Synthflow-Signature` (base64 HMAC-SHA256 of the call ID) | `model_id` | text transcript, executed actions with parameters and return values |
| Bland | `X-Webhook-Signature` (hex HMAC-SHA256 of the body) | pathway ID or the business's number | transcript, summary, variables; **no tool calls** |
| Lignd call format | Bearer or `X-Lignd-Signature: sha256=…` | your `agent_id` | whatever you send (below) |
| Other platform (field map) | Bearer, or an HMAC header you name | the path you map | whatever the map points at |

**Where a platform reports less, Lignd claims less.**
- **No tool calls (Bland):** Lignd reads the promise from the conversation and finds the record by the caller's
  phone number. Observations are marked `phone_match`, and "agent said booked but no booking call was recorded" is
  not raised, because the platform never reports booking calls.
- **No agent version (HighLevel, Synthflow, Bland, most field maps):** the binding receipt records `unreported`,
  and no drift alarm fires. A drift alarm needs a version or a live agent read to compare against.
- **HighLevel booking actions** name the calendar, not the time: the time comes from the conversation and is
  confirmed against the contact's appointments.

### Lignd call format (custom builds, Pipecat, LiveKit, n8n, Zapier, Make)

```json
POST /ingest/generic/<agency key>
Authorization: Bearer <connection secret>

{"event": "call_ended",
 "call": {"id": "c_123", "agent_id": "front-desk", "agent_version": "7",
          "started_at": "2026-11-19T15:00:00Z", "ended_at": "2026-11-19T15:04:10Z",
          "direction": "inbound", "from": "+15125550142", "to": "+15125550100",
          "turns": [{"role": "caller", "text": "Can I get a cleaning Thursday at 10?"},
                    {"role": "agent", "text": "Booking that now."},
                    {"role": "agent", "text": "You're booked for Thursday at 10am."}],
          "tool_calls": [{"name": "book_appointment",
                          "args": {"startTime": "2026-11-26T10:00:00-06:00", "contactId": "c1", "calendarId": "cal"},
                          "result": {"id": "apt_9"}, "ok": true, "after_turn": 1}],
          "transferred": false}}
```

Send `"event": "call_analyzed"` later for a richer copy of the same call; it is merged as a new snapshot. Times may
be ISO 8601, unix seconds or unix milliseconds. `transcript` (a string of `Agent: …` / `Caller: …` lines) can
replace `turns`.

### Field map (a platform with no adapter, no code)

Choose **Other platform (field map)** and put a JSON map in the connection's settings:

```json
{"auth": {"type": "hmac_hex", "header": "X-Signature", "prefix": "sha256="},
 "only_if": {"path": "event", "equals": "call.completed"},
 "fields": {"call_id": "data.id", "agent_id": "data.assistant.id", "started_at": "data.started",
            "duration_s": "data.seconds", "from": "data.caller", "direction": "data.dir",
            "transcript": "data.messages", "turn_role": "speaker", "turn_text": "body",
            "tool_calls": "data.actions", "tool_name": "fn", "tool_args": "input", "tool_result": "output", "tool_ok": "ok"},
 "roles": {"agent": ["ai"], "caller": ["customer"]}}
```

`call_id`, `agent_id` and `transcript` are required. `transcript` may point at a string or a list of turn objects.
`auth.type` is `bearer`, `hmac_hex`, `hmac_b64`, or `none` (testing only).

### Adding an adapter

Write a class with `verify(raw, headers, secret, config)` and `parse(payload, config)` that returns
`[(event, canonical_call)]` (see `app/providers/__init__.py` for the canonical call). Register it in `REGISTRY`, and
copy one class from `tests/test_providers.py`: it already checks signature rejection, retries, and a kept and a broken
booking end to end. An adapter is usually 60–120 lines.

## The plugin: checks inside the agent's own app (`plugin/`)

For speech-to-speech agents built on Pipecat or LiveKit. The company sends its tool definitions and prompt; Lignd
drafts the manifest (`python -m app.plugin onboard …`, or paste them on the client page), the company approves it, and
it adds three lines to its agent:

```python
from lignd import Lignd
lignd = Lignd.connect(MANIFEST_URL, agent_id="acme-frontdesk", secret=GATE_SECRET, cache="lignd-manifest.json")
llm.register_function("book_appointment", lignd.pipecat(book_appointment))      # LiveKit: @function_tool / @lignd.tool
```

The plugin verifies the signed manifest and decides locally with the same rule engine as the gate above, so there is
no network hop on the call. Decisions are reported back in the background and appear on the client page. See
`plugin/README.md` for setup, modes, trust and limits. Build the wheel with `python plugin/make_wheel.py`.

## Coverage: the ten failures Lignd is built to catch

Lignd's promise: catch the important things voice agents get wrong, miss, or claim to have completed, and give agencies evidence and a workflow to fix them.

| # | Failure | How Lignd catches it | Finding type | Closes when |
|---|---|---|---|---|
| P0·1 | Wrong booking (Tuesday → Thursday, wrong timezone) | Dialogue-state tracker (corrections, interruptions, caller timezone) vs a fresh calendar read | `booking` | A fresh read matches what the caller finally agreed |
| P0·2 | False booking confirmation | Agent said "booked" but the tool failed and no record exists | `false_success`, `booking` | Calendar read shows the booking |
| P0·3 | Missed human transfer | Caller asked for a person (or a transfer failed) and no successful transfer happened | `missed_handoff` | Retest trial: transfer scenarios pass 3/3 |
| P0·4 | Unfulfilled callback promise | "Someone will call you back" vs CRM tasks: missing, open past the SLA, or completed | `callback_promised` | Task read shows it completed |
| P0·5 | Business-rule violation | Approved hours, notice, booking window, excluded services, escalation phrases | `rule_violation`, `missed_escalation` | Retest trial for that rule passes 3/3 |
| P0·6 | Incomplete request | Every caller request (appointment, email, phone, callback) needs an outcome | `incomplete_request`, `contact_update` | CRM read shows the update / retest passes |
| P1·7 | Duplicate or uncertain action | Execution ledger counts side effects across linked contacts; retries and timeouts | `duplicate_effect`, `retry_risk` | A fresh count shows exactly one effect |
| P1·8 | Missing downstream update | Promised SMS and CRM updates are read back | `message_promised`, `contact_update` | Read shows the message / field |
| P1·9 | Outdated information | Agent claims vs approved, hashed business facts; answers after failed lookups | `wrong_information`, `ungrounded_answer` | Retest of the fact scenario passes |
| P1·10 | Configuration drift | Live agent version and live prompt vs the approved manifest (stale facts, removed services, missing transfer tool) | `agent_drift`, `config_drift` | A fresh read of the live agent matches |

**Trials** cover corrections, interruptions, unavailable slots, transfer failures, policy restrictions, multi-intent calls, timezone edge cases, callbacks, escalations and every approved fact. Each scenario runs several times, flaky results are labelled, and a confirmed finding reruns only the scenarios for the rule it broke.

**Monitor** compares four things for every booking: what the caller requested, what the agent promised, which tools ran (and whether they succeeded), and what the record actually shows. Only the record can verify.

**Needs-action inbox** shows the client, evidence, severity, owner and case status, with problem counts and patterns across clients. Confirming a finding opens a case. It never closes it. A case closes only when an independent check passes: a fresh record read, a re-read of the live agent, or a retest trial.

**Out of scope:** speech latency, voices, accents, background noise, speech-to-text accuracy and telephony quality. Lignd judges what was said and what happened, not how it sounded.

## Connectors: Vapi + HighLevel, tested on public dialogue data

**Vapi** (`app/integrations/vapi.py`). Set the assistant's Server URL to `/webhooks/vapi/<agency key>` and enable `end-of-call-report`. Lignd accepts Vapi's three credential styles:
- Bearer token;
- legacy `X-Vapi-Secret`;
- HMAC-SHA256 in `x-signature`, with an optional timestamp.

Unauthenticated posts are rejected. Transcript turns, tool calls and their results map into the same evidence Retell calls produce, so every check runs unchanged. The Vapi API key is only used read-only, for the assistant prompt and tools, for drift checks and auto-drafts. Field names follow Vapi's official server SDK.

**HighLevel** (`app/integrations/highlevel.py`) is read-only by construction. `eval/mock_highlevel.py` serves the same endpoints, auth and envelopes locally, so the real client can be tested over HTTP.

**Replay test** (`eval/sgd_replay.py`). This replays human-written appointment dialogues from Google's Schema-Guided Dialogue dataset (hair salons and therapists, CC BY-SA 4.0). Each one goes as a signed Vapi webhook into a running Lignd server, which reads the mock HighLevel API. The SGD booking calls give the exact agreed date and time. One fault is injected per call: wrong time, wrong date, dropped write, false success, wrong contact or cancelled. Calls are kept only when they contain exactly one appointment booking.

| Set | Calls | Verdict accuracy | Faults caught | False alarms | Date+time read exactly |
|---|---|---|---|---|---|
| SGD train split, held out, blind | 117 | 71.8% | 57/81 | 4/36 | 64.5% |
| Same, after one fix found by it | 117 | 74.4% | 58/81 | 2/36 | 69.2% |
| SGD dev+test, used for tuning | 96 | 89.6% | 50/58 | 0/38 | 78.7% |

Quote the blind held-out row. Most misses are calls where Lignd recognises no confirmation, so it stays silent rather than raising a false accusation. That is where the optional LLM fallback (`LIGND_EXTRACTOR`) should be measured next. Run it with `python -m eval.sgd_replay <path to dstc8-schema-guided-dialogue/train>`.

**Held-out test 2: Taskmaster-1 auto-repair** (`eval/taskmaster_eval.py`, CC BY 4.0). These are 699 spoken two-person dialogues; the caller side has real speech-recognition errors. Gold is the annotated *accepted* date and time. It measures reading only, and it was run blind, with no tuning on this set.

| Of 568 machine-readable bookings | Rules only |
|---|---|
| Exact date and time | 41.9% |
| When Lignd states a time, it is right | 72.8% (238/327) |
| No confirmation found / abstained | 147 / 94 |

The main error: the agent offers or confirms a different slot from the one the caller first asked for ("fully booked today… tomorrow at 3pm"), and the rules keep the caller's original request. A smaller share comes from date conventions such as "next Tuesday". This is the next target for the model reader. Run `python -m eval.taskmaster_eval <Taskmaster>/TM-1-2019/woz-dialogs.json`, adding `LIGND_EXTRACTOR=anthropic` to compare.

## Two readers: rules + model (optional)

Set `LIGND_EXTRACTOR=groq` (and `GROQ_API_KEY`; default model `llama-3.3-70b-versatile`, change with `LIGND_GROQ_MODEL`), `anthropic` (`ANTHROPIC_API_KEY`) or `openai` (`OPENAI_API_KEY`) to add a model as a second reader of every call. `LIGND_EXTRACT_MODE=vote` is the default. The model never decides a verdict. It only reads the call, and its answer is thrown away unless all of these hold:
- its two quotes are word for word in the turns it cites, from the right speaker;
- the agent's confirmation comes after the caller's final words, and is not a question;
- the date and the time it reports were each actually said in the call.

Then the two readers vote:

| Rules | Model | Lignd does |
|---|---|---|
| same date and time | same date and time | confident result |
| found a booking | found none | uses rules, marks `single_reader`: review before telling the client |
| found none | found a booking | uses model, marks `single_reader` |
| different times | different times | abstains: the booking shows as "unknown, check by hand", never "contradicted" |
| model unreachable or failed a check | | rules only (`model_unavailable`) |

The record check (contact, calendar, time, status) is always code. A model mistake can make Lignd say "not sure". It cannot make Lignd accuse anyone.

To measure it, run `python -m eval.compare_readers <path to SGD train>`. This runs the held-out replay twice, rules only and then rules plus model, and prints a side-by-side table with token counts. Model answers are cached in `eval/.llm_cache.json`, so re-runs are free and repeatable. The current rules-only baseline on the held-out set is in the table above.

## Labelled evaluation set (synthetic)

`eval/data` holds 6 labelled synthetic datasets (128 cases, 350 checks): extraction challenges, booking verification cases, a 72-call accountability regression, a 3-client agency world and canned trial responses. Run `python -m eval.run_eval`.

The first blind run scored 342/350 (97.7%). The 8 misses were in extraction: confirmations like "I booked…", "booked for…" and "Appointment confirmed.", and callers who answered with a bare "November 4 at 3 PM.". After fixing those, the score is 350/350. Because the fixes were made against these same cases, quote the blind score, not the 100%. None of this is real call data.

## IWCB: the manifest-binding algorithm (`app/binding.py`)

Interval-Witnessed Capability Binding decides which approved version judges a call, and makes that decision tamper-evident and re-derivable.

1. **Interval resolution, no fallback.** Approved versions form half-open intervals `[from_i, from_{i+1})`. Binary search on the call's *start* time. If no version was in force, coverage is Unknown. Lignd never uses "the latest" version.
2. **Boundary dual-judgment.** Retell's clock stamps call starts and Lignd's clock stamps approvals. A call that starts within ±ε (default 90 s) of a version boundary is judged under *both* adjacent versions. A finding stands outright only if both agree. Otherwise it is held for review with a boundary note, so clock skew never silently decides which rules applied.
3. **Capability-surface drift.** Lignd fingerprints the agent's behavioural surface (normalised prompt and tool contract) and maps tools to capabilities. Drift is classified as `renumbered`, `prompt_changed`, `capability_contraction`, `capability_expansion` or `version_mismatch`, and severity follows the class. A re-published identical agent is low severity. A newly added cancel tool is high.
4. **Witnessed receipt chain.** Each binding writes `r_n = H(r_{n-1} ‖ canonical(payload))`. The payload holds the chosen hash, its neighbours, the chain head at bind time and the drift class. Every receipt can be re-derived from the version table, so the integrity check catches the attack that plain hash chains miss. That attack is a correctly chained, correctly signed new version with a **back-dated** effective time. Daily Merkle roots let a report commit to all of a day's bindings in one hash, and they are what a v3 public log would publish.

Approval also refuses to take effect before the newest binding receipt, so a back-dated version can't be created through the product at all.

## What's in v1 (spec Part 1) and beyond

| Spec item | Where |
|---|---|
| Manifest fields, canonical SHA-256, versions, prev-hash chain | `manifest.py`, `crypto.py` |
| Ed25519 envelope per agency key (outside the hashed body) | `crypto.py`, `manifest.approve` |
| Client approval link with exact-hash confirmation; agency-on-behalf, always labelled | `/approve/{token}`, manifest screen |
| Auto-draft from Retell prompt/tools + HighLevel settings | `manifest.auto_draft`, **Sync** |
| Call-start binding, agent-version drift, findings stamped | `binding.py`, `pipeline.py` |
| Forbidden ask, unauthorized promise, empty promise, missed handoff (flag only, deterministic rules over labels) | `labeler.py`, `checks.py` |
| Booking landed: final accepted request (corrections, fallbacks, questions≠requests, DST-safe) | `extract.py` |
| Fresh reads at 2/15/60 min, compressed for near appointments; states pending/verified/contradicted/unknown/flagged/superseded/waived | `verify.py`, `worker.py` |
| Fix-and-verify cases, owner, due time, customer-contact tracking, dispute keeps evidence | `cases.py` |
| Trials compiled from the manifest, 2–3 runs, flaky detection, diff vs last trial, shareable | `trials.py` |
| Client report with denominators + PDF | `reports.py` |
| Six screens + needs-action inbox | `templates/` |
| Security: sessions, scrypt, CSRF, tenant scoping, signed webhooks, secrets encrypted, redaction, append-only evidence triggers | `web.py`, `db.py`, `pipeline.redact` |
| v1.5: reschedule/cancel, duplicates, false success, unrequested booking, supersede | `extract.py`, `verify.py`, `pipeline._supersede` |
| v2: manifest → prompt guardrails | manifest screen |

## Systems of record

Each client reads from one system of record (client screen → *System of record*). Lignd only reads it.

| System | Credential | What it checks | Can't answer (reported as insufficient evidence) |
|---|---|---|---|
| HighLevel | private integration token | appointments, contacts, tasks, texts, calls | — |
| Google Calendar | OAuth token, `calendar.events.readonly` | events by id, by attendee email or by the caller's phone (private extended property `phone`) | tasks, texts |
| Calendly | personal access token + organization URI | scheduled events and invitees | phone lookup, tasks, texts |
| Cal.com | `cal_` API key (`cal-api-version: 2026-05-01`) | bookings and attendees | phone lookup, tasks, texts |
| HubSpot | private app token (read scopes) | contacts by phone, meetings, tasks, SMS/WhatsApp communications | — |
| Salesforce | OAuth token + instance URL | Contacts by phone, Events, Tasks (SOQL, quoted) | texts |
| Open Dental | developer key + customer key (`ODFHIR`) | appointments by patient, patients by phone (practice-local times) | tasks, texts |
| NexHealth | API key (+ subdomain, location) | appointments and patients across the practice systems NexHealth connects (Dentrix, Eaglesoft, Open Dental and others) | tasks, texts |

Statuses map to Lignd's words (booked, cancelled, noshow, pending). Every adapter was built from the vendor's public API documentation and tested against mock responses in those documented shapes (`tests/test_records.py`); confirm each against one real account before a pilot.

## Production checklist

- **Database:** PostgreSQL and SQLite. The suite (538 tests) runs against a disposable PostgreSQL database with `LIGND_TEST_PG`. Schema creation and demo seeding are serialized with advisory locks, and workers append each client's receipt chain under a per-client lock.
- **Secrets:** set `LIGND_ENV=production` (startup fails without `LIGND_SECRET_KEY` or `LIGND_SECRET_KEY_FILE`). Keep signing keys out of the database with `LIGND_KEY_BACKEND=file` or `vault` and run `python -m app.keystore migrate`.
- **Workers:** run `python -m app.worker` as separate processes (`LIGND_INLINE_WORKER=false`). A worker now works through a backlog back to back and only sleeps when the queue is empty.
- **Load:** `python eval/load_test.py --url … --db … --seconds 20 --concurrency 32`. On a 2-vCPU machine running the server, PostgreSQL and the load generator together: 4 web processes + 2 workers on PostgreSQL handled 386–415 requests/s at 32 concurrent clients (p50 ~70 ms, p99 ~200 ms) and p50 11 ms / p99 28 ms at 4 concurrent clients, with zero errors; a webhook backlog of ~2,600 calls was fully processed within seconds. A single process on SQLite handled 648 requests/s at 32 concurrent clients (p99 70 ms).

## Going live with one agency

**Replay the last 30 days first.** `python -m eval.replay --config partner.json --calls export.json` (or
`--retell-days 30`) runs Monitor on the partner's recent calls against their real records, read-only, in a throwaway
database, and sorts what didn't verify by likely cause: credentials, timezone shifts, near misses, reschedules that
left the old appointment active, texts and callbacks not found. Start with `--check-only` to test the token. Example
config: `eval/replay_example.json`.

**Manifest and verification (read-only, no change to the agent)**
1. Settings: paste the agency's Retell API key and point Retell's webhook (`call_ended`) at the URL shown. For Vapi, set the assistant's Server URL to the Vapi webhook URL and save the Vapi secret.
2. Add the client with its agent ID, HighLevel location ID, calendar IDs and a **read-only** private-integration token.
3. Press **Sync agent + calendars**, then **Auto-draft**, then send the approval link. Once approved, every call is bound to that version and checked after it ends.
4. Optional: paste the manifest's *prompt guardrails* into the agent's prompt.
5. For live Trials, add a `trial_line` object to the client's agent snapshot with `agent_number`, `caller_agent_id` (a Lignd-owned Retell agent whose prompt reads `{{lignd_script}}`) and `from_number`.

**Gate (in the call path)**
1. Client screen → *Gate*: enter each tool's current URL as a forward target (`book_appointment = https://your-tool-server/book`) and choose **Shadow**.
2. In Retell, change each custom function's URL to the *Retell custom-function URL* shown (keep the same name and parameters). In Vapi, set the tools' server URL to the *Vapi tool server URL*.
3. Run a week in shadow mode and read the "would have blocked" list, then switch to **Enforce**.

## Honest limits
- **The platform adapters are built from each platform's public webhook documentation and tested with deliveries
  shaped like it, not yet with live deliveries.** Points the documentation leaves open, and how Lignd reads them:
  - ElevenLabs tool-call sub-fields (`request_id`, `tool_name`, `params_as_json`, `result_value`, `is_error`) and
    `metadata.phone_call`.
  - Synthflow `duration` and HighLevel `duration` are read as seconds; HighLevel `createdAt` is read as the call's
    start.
  - Bland's signature is accepted over the raw body or compact JSON.

  Send one real call per platform and check the call page before relying on an adapter.

- The gate adds one network hop to every tool call. Decisions are local and fast, but put Lignd close to the voice platform's region, keep the forward timeout low, and choose the fail mode deliberately per client.
- The gate can only stop what reaches it as a tool call. Its mishearing check reads the transcript the platform sends, so if speech-to-text itself mis-transcribed the caller ("ten" written as "two"), both the agent and the gate see the same wrong text. Only an independent recording check could catch that.
- The gate was tested against the documented Retell and Vapi payload formats and a local server, not yet against live Retell or Vapi accounts. Run `eval.gate_check` after the first real call. Vapi OAuth credentials are not supported; use a bearer token, X-Vapi-Secret or HMAC.

- The sweep for facts that have since changed reads what the agent *said*, and only in phrasings the fact
  checker recognises (prices, refund window, cancellation notice and fee, insurance, opening days). A caller
  told something in wording it does not know will not appear, so a clean sweep is not proof that nobody needs
  a call back.
- "Changed after the call" relies on the record system reporting an update timestamp (HighLevel: `dateUpdated`).
  v2: on a system that does not report one, a historical read (replay, or more than 6 h after the call) is
  *unknown*, never contradicted. A live read within the 2/15/60-minute schedule is judged as before.
- Enforcement only covers the routes that pass through Lignd. The client page lists every action the agent can
  take and where it runs; enforce stays locked while any record-changing route bypasses the gate without a recorded
  exception (`app/routes.py`).
- In a call with several bookings, each extra booking is checked from its own tool call, but the transcript reader
  for the primary booking can still take the caller's last-mentioned time. See ARCHITECTURE_v2.md, "Not done yet".
- The plugin's Pipecat and LiveKit wrappers were written from those projects' source and tested with stand-in objects, not inside a live session. It reads English transcripts, needs input transcription turned on to compare a booking with what the caller said, and cannot see anything the transcript got wrong.
- The Retell signature check mirrors `retell-sdk`'s `verify` (`v=<ms>,d=<hmac>`), and Lignd uses the SDK when it is installed. Still confirm it against a real webhook from your account.
- HighLevel endpoints and `Version` headers follow the public docs. Verify them against one real sub-account before a pilot.
- The full test suite and load test were run on PostgreSQL 16 through a small bundled libpq driver (`app/pgshim.py`), because psycopg could not be installed in the build environment. Production should install psycopg 3 from `requirements.txt`; run the suite once with it.
- The Vault key backend was tested against a mock Vault (KV v2), not a real Vault server.
- HighLevel contact search (`GET /contacts/?query=`) and conversations endpoints are used read-only for identity linking and message checks; confirm the scopes (`contacts.readonly`, `conversations.readonly`, `conversations/message.readonly`) on a real sub-account.
- The fact checker understands a fixed set of fact types and phrasings. Anything else is "unverified", never "wrong".
- The rules labeller and extractor are deterministic baselines. Measure precision on real labelled calls before claiming a number. The LLM backends are optional, and their output is accepted only when its quotes appear verbatim in the transcript.
- Signing keys are encrypted with `LIGND_SECRET_KEY`. Move them to a managed secrets store before production.
