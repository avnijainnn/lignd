# LignD

LignD helps agencies verify that their AI phone agents kept their promises. It compares each call with the client's approved rules and checks the connected calendar or CRM for the actual outcome.

- **Test** how an agent handles scenarios before it goes live.
- **Enforce** client rules before supported tool calls reach the agency's systems.
- **Verify** bookings, cancellations, and reschedules against records. Operators can review discrepancies and recheck corrections.

This is a private release candidate. Live pilot sign-off is pending. See the [private release guide](PRIVATE_RELEASE.md) for validation results and the pilot checklist.

## Try it locally

```bash
python -m pip install -r requirements.txt
python -m uvicorn app.web:app --reload
```

Open [localhost:8000](http://localhost:8000) and select **Open the sandbox**. The sandbox uses simulated calls and records and requires no provider credentials.

## Booking audit

Owners and operators can download a **Redacted exceptions CSV** from a client report. For an authorized export,
follow the [read-only replay instructions](PRIVATE_RELEASE.md#run-a-booking-audit). The full replay JSON contains
private provider data. Keep it separate from the action list.

## Test

```bash
python -m unittest discover -s tests -v
```

Set `LIGND_TEST_PG` to a disposable PostgreSQL database to run the same suite (551 tests) against PostgreSQL.

## Guides

- [Deploy with PostgreSQL and a separate worker](DEPLOY.md)
- [Set up an agency and connect a client](AGENCY_GUIDE.md)
- [Install the LignD Assurance skill](ASSURANCE_SKILL.md)
- [Read the architecture and release history](ARCHITECTURE_v2.md) · [Changelog](CHANGES.md)
