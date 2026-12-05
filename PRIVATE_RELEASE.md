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
- Use the local sandbox for acceptance testing. The next live validation is one real Retell call and independent
  reads of a booking, cancellation and reschedule in an authorized HighLevel test location.

```bash
python -m unittest discover -s tests -v
python -m eval.acceptance
python plugin/build_engine.py --check
```

To exercise the packaged PostgreSQL path, set `LIGND_TEST_PG` to a disposable PostgreSQL test database. The suite
resets its schema. See [DEPLOY.md](DEPLOY.md) for the web and worker layout.

## Validation for this archive

| Check | Result |
| --- | --- |
| SQLite regression suite | 535 passed, 3 skipped |
| PostgreSQL 16 regression suite with psycopg | 529 passed, 9 skipped |
| Signed-webhook and mocked HighLevel acceptance | 21 of 21 passed |
| Labelled synthetic evaluation | 350 of 350 passed |
| Feature wiring checks | 53 of 53 passed |
| Private HTTP fixture staging | Booking, reschedule and cancellation for Retell and Vapi with HighLevel, and Vapi with Google Calendar. Cal.com booking verified with explicit booking UID and attendee email. |
| Operator correction | A replacement booking with the old slot still active opened a discrepancy. After the old slot was cancelled, the operator rechecked the corrected calendar and the case still recorded customer follow-up as due. |
| Processing stall and replay | Local SMTP-over-TLS inbox received the worker alert while the app stayed reachable. Replay was authenticated and concurrent requests queued one job. |
| Retention | The worker expired the encrypted webhook payload while keeping the redacted transcript and verification observations. A newer payload remained available. |

## Live pilot sign-off

Run this in a private deployment with a real test agent and a dedicated test calendar. Connect the provider, approve
the selected configuration and make three real calls to book, move and cancel a test appointment. Save the provider
call IDs, record IDs and finding links. Confirm the replacement and original slots independently. Create one
intentional discrepancy, correct it in the calendar and verify it with **Recheck**. Check an alert reaches the
team inbox when the worker is stopped. Confirm the configured retention behavior against the staging database.

Private fixture validation is complete. Real provider calls, hosted Google OAuth consent and delivery to the
team inbox require the authorized staging environment.
