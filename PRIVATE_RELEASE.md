# LignD private release candidate

This build is based on v3.0.1. The app runs from `app.web:app` and the background worker from `app.worker`.
It includes the privately installable LignD Assurance skill for Claude Code and Agent Skills-compatible assistants.

## Check one client in the app

1. Open **Clients**, select a client, and choose **Check setup**.
2. Confirm the selected agent. For HighLevel, enter the location, allowed calendar IDs and IANA timezone under **Edit HighLevel connection**. For Google Calendar, connect Google with read-only access and enter the calendar’s permanent ID and IANA timezone under **Edit Google Calendar connection**. Google sign-in requires the server OAuth configuration in [DEPLOY.md](DEPLOY.md).
3. Choose **Check connection**. Resolve location, calendar and timezone errors. Review and approve the rules for the selected client.
4. After the rules take effect, make an authorized test call. Watch **First received call** for the delivery and **First verified outcome** for the matching calendar read.
5. Open the finding to compare the caller request, agent promise and observed record. When a correction is made in the calendar, choose **Recheck**. Record customer follow-up in the case separately.

The appointment summary counts current monitored promises over the last 30 days. Scheduled reads let a delayed
write settle before a mismatch becomes a case. A partial search, missing identity or uncertain original slot can
leave a result unknown. A verified replacement appointment must be accompanied by the original appointment
moving in place or an observed cancellation of the original. A missing original appointment alone is insufficient.

## Run a booking audit

An owner or operator can select a client report, choose the period and download **Redacted exceptions CSV**.
For an offline call export, copy [the example config](eval/replay_example.json) to a private working directory
and set the actual agent, HighLevel location, calendar IDs and IANA timezone. Supply `HL_TOKEN` in the environment.
For Google Calendar, use `system: google_calendar` and set `calendar_id` to the permanent ID. If a separate
`calendars` list is provided, it must match. Other adapters check connectivity only.

Run from the project root with the authorized files outside the checkout. The example limits the replay to
25 eligible entries in chronological order, including any duplicates or rejected calls in that selection.

```bash
python -m eval.replay --config ../private/partner.json --check-only
python -m eval.replay --config ../private/partner.json --calls ../private/calls.json \
  --limit 25 --out ../private/replay_report.json --exceptions-csv ../private/booking-exceptions.csv
```

- Replay checks the connection before reading calls. Inputs equal replayed plus skipped. Review the skip reasons,
  including calls beyond the limit and unavailable Retell details, before reporting coverage.
- The private JSON keeps a human decision as `needs_review`. The CSV follows the app and counts it as `unknown`
  with a review step. A held verdict never counts as a verified outcome.
- The CSV includes current booking exceptions and verified corrections awaiting contact. Times are UTC.
  Each `F-123` reference identifies finding 123 in the app or the corresponding entry in that replay's private JSON.
  A header alone means there are no open booking actions in scope. Check coverage separately.
- Treat appointment times and internal references as sensitive. Share the CSV only with the authorized client.
  Keep source calls, terminal output, full JSON, and any retained database private. The standard PDF can contain
  quotes. Only a successful full replay with `--keep-db` retains its database.

## Install and run the private skill

See the [LignD Assurance install guide](ASSURANCE_SKILL.md) for the Claude Code plugin, project installer,
and standalone Python client. In LignD, open the selected client and choose **Private skill** to create its token.

The available tasks are **check setup**, **audit appointments**, **explain a finding** and **recheck a correction**.
The same authenticated service returns the app verdict and the skill verdict. Recheck creates a new observation
in LignD using the connector's read path. The skill redacts common contact details from excerpts and withholds
excerpts when external transcript access is disabled for the client.

## Upgrade and verify

- Keep the existing database connection and encryption secret. Take a database backup before an upgrade. Initialization
  adds the new fields and queues reassessment for v3.0.1 calls already marked as having newer unprocessed evidence.
- Use [server staff provisioning](DEPLOY.md) for each existing staff account before using the staff console.
- Use the local sandbox for acceptance testing. Live sign-off requires three authorized Retell calls and one
  correction in a dedicated HighLevel test location.

```bash
python -m unittest discover -s tests -v
python -m eval.acceptance
python plugin/build_engine.py --check
```

To exercise the packaged PostgreSQL path, set `LIGND_TEST_PG` to a disposable PostgreSQL test database. The suite
resets its schema. See [DEPLOY.md](DEPLOY.md) for the web and worker layout.

## Local validation

| Check | Result |
| --- | --- |
| SQLite regression suite | 546 passed, 5 skipped |
| PostgreSQL 16 regression suite with psycopg | 540 passed, 11 skipped |
| PostgreSQL job claiming and lease expiry | Both passed separately over local TCP. The standard fixture uses Unix sockets. |
| Signed-webhook and mocked HighLevel acceptance | 25 of 25 passed, including booking, correction, reschedule and cancellation |
| Browser workflows | 253 checks passed at each of 1360 × 900 and 390 × 844 |
| Labelled synthetic evaluation | 350 of 350 passed |
| Feature wiring checks | 53 of 53 passed |

The default skips include three shared test methods and the two Unix-socket checks. PostgreSQL also skips
six SQLite-specific tests. The mock acceptance run uses synthetic signed events. Even `eval.acceptance --live`
simulates the voice webhook and can **write test appointments**. It cannot establish real call delivery.

## Earlier release evidence

| Check | Result from the original release |
| --- | --- |
| Private HTTP fixture staging | Booking, reschedule and cancellation for Retell and Vapi with HighLevel, and Vapi with Google Calendar. Cal.com booking verified with explicit booking UID and attendee email. |
| Operator correction | A replacement booking with the old slot still active opened a discrepancy. After the old slot was cancelled, the operator rechecked the corrected calendar and the case still recorded customer follow-up as due. |
| Processing stall and replay | Local SMTP-over-TLS inbox received the worker alert while the app stayed reachable. Replay was authenticated and concurrent requests queued one job. |
| Retention | The worker expired the encrypted webhook payload while keeping the redacted transcript and verification observations. A newer payload remained available. |

## Live pilot sign-off

**Pending.** Use an authorized private deployment, test agent, test number and dedicated test calendar. Approve
the selected configuration first. Record provider call IDs, calendar record IDs and finding links privately.

1. Book a test slot. Check that the signed call arrived and the calendar contains the agreed time and status.
2. Move it. Confirm either an in-place move or a new slot with an independently confirmed cancellation of the original.
3. Introduce a deliberate time discrepancy on the test record. Confirm the mismatch, correct it in the calendar,
   then choose **Recheck**. Confirm a new read verifies the correction and record follow-up separately.
4. Call to cancel. Verify explicit cancellation of the intended appointment. A missing record is insufficient.
5. Check that an alert reaches the test inbox during a controlled worker stop and verify retention on the staging database.

Private fixture validation is complete. Real provider calls, hosted Google OAuth consent and delivery to the
team inbox require the authorized staging environment.
