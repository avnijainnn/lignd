# Putting Lignd live at one address

Lignd runs as **one hosted service that every agency signs up to**. You deploy it once; each agency gets its own
account, webhook URLs and secrets, and sees only its own data. You never edit configuration when an agency joins.

What you set once (this guide) vs what each agency sets itself in the app:

| Set by | What | Where |
|---|---|---|
| You, once | Server, database, domain, secret key, staff emails, email, Stripe, sign-in apps, test line | Environment variables (this guide) |
| Each agency | Its voice platform, its clients, each client's calendar or CRM, its team | In the app: Setup, Clients, Settings |

Budget about an hour for the required part, plus Stripe and the optional extras as you need them.

---

## 1. Host it (pick one)

### Option A: Render (no server to look after)
1. Push this repository to GitHub (private is fine).
2. On render.com: **New → Blueprint**, pick the repository. `render.yaml` creates the PostgreSQL database, the web
   service and the worker.
3. In the `lignd-shared` environment group, fill in `LIGND_PUBLIC_URL` (for now, the `onrender.com` URL Render shows)
   and the email settings from step 3 below.
4. Add your domain to the web service (**Settings → Custom Domains**, e.g. `app.lignd.com`), create the DNS record
   Render shows, and change `LIGND_PUBLIC_URL` to `https://app.lignd.com`.

### Option B: your own server (any VPS with Docker, 2 GB RAM is enough to start)
1. Point `app.lignd.com` (A record) at the server.
2. On the server: clone the repository, then `cp deploy/env.production.example .env` and fill in the required block.
   Generate the secret key with `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
3. `docker compose -f deploy/docker-compose.prod.yml up -d --build`

   Caddy fetches and renews the HTTPS certificate on its own.

Either way, check `https://app.lignd.com/health` returns `"web": "ok"` and `"worker": "ok"`, then open `/signup`: that is the page
your website's "Start free trial" button links to.

**Keep `LIGND_SECRET_KEY` safe and never change it.** It encrypts every stored token and signs sessions; losing it
means every agency must reconnect.

## 2. Make yourself staff
In the server environment, grant staff access after verifying ownership of the existing operator account.

```bash
python -m app.admin grant-staff operator@example.com
# To remove access
python -m app.admin revoke-staff operator@example.com
```

The staff console lists every agency, revenue, trials, phone tests and outgoing email. Existing installs using
`LIGND_STAFF_EMAILS` must grant access individually with the server command when upgrading.

## 3. Email (required in practice)
Without it, password resets, invitations, approval links and alerts are only recorded in the staff console, not
delivered. Any SMTP provider works (Postmark, SendGrid, Amazon SES, Resend):

```
LIGND_SMTP_URL=smtp://USER:PASSWORD@smtp.postmarkapp.com:587     # STARTTLS
LIGND_SMTP_URL=smtps://USER:PASSWORD@smtp.example.com:465        # TLS from the start
LIGND_MAIL_FROM=Lignd <hello@lignd.com>
```
Verify the sending domain with the provider (SPF and DKIM records) so mail does not land in spam.

What gets sent: welcome and setup steps on sign-up, first call received, password reset, team invitation, rules
approval link to the business owner, trial ending (3 days before), trial ended, and one setup reminder after 2 days
with no calls.

## 4. Payments with Stripe (optional; staff can comp accounts without it)
1. In Stripe, create a **Product** "Lignd" with a **recurring price per unit per month** (unit = one monitored
   location), e.g. $49. Copy the price id (`price_...`).
2. **Developers → API keys**: copy the secret key (`sk_live_...`; use `sk_test_...` first).
3. **Developers → Webhooks → Add endpoint**: URL `https://app.lignd.com/billing/stripe-webhook`, events
   `checkout.session.completed`, `customer.subscription.created`, `customer.subscription.updated`,
   `customer.subscription.deleted`, `invoice.paid`, `invoice.payment_failed`. Copy the signing secret (`whsec_...`).
4. **Settings → Billing → Customer portal**: turn it on (agencies manage cards and invoices there).
5. Set `LIGND_STRIPE_SECRET_KEY`, `LIGND_STRIPE_PRICE_ID`, `LIGND_STRIPE_WEBHOOK_SECRET`, and
   `LIGND_PRICE_PER_LOCATION` (the number shown in the app; Stripe's price is what is charged).

How it behaves: each new agency gets `LIGND_TRIAL_DAYS` (default 14) free, no card. It can subscribe any time
from **Billing**; the quantity follows its number of locations (sandbox data and phone tests are free). When a trial
ends unpaid, calls are still received and logged (Setup shows each delivery) but not stored or checked, and nothing set up is lost. From the staff console
you can add 14 days or comp an account.

## 5. "Connect" buttons for calendars and CRMs (optional, one at a time)
Each system needs an app registered once by Lignd. Without it, that system shows the paste-a-key form instead.
The redirect URI is always `https://app.lignd.com/oauth/callback/<name>`.

| System | Where to register | Redirect name | Scopes Lignd asks for (read-only) |
|---|---|---|---|
| Google Calendar | Google Cloud Console → APIs & Services → Credentials → OAuth client (Web). Enable the Calendar API; submit the consent screen for verification before going public | `google` | `calendar.events.readonly`, `calendar.readonly` |
| HubSpot | developers.hubspot.com → Apps → Create app → Auth | `hubspot` | `crm.objects.contacts.read`, `crm.objects.appointments.read` |
| Salesforce | Setup → App Manager → New Connected App → Enable OAuth | `salesforce` | `api`, `refresh_token` |
| HighLevel | marketplace.gohighlevel.com → My Apps → Create app (Sub-account) | `highlevel` | calendars, events, contacts, conversations, messages, locations (all `.readonly`) |

Then set `LIGND_OAUTH_<NAME>_CLIENT_ID` and `_CLIENT_SECRET` (e.g. `LIGND_OAUTH_GOOGLE_CLIENT_ID`). For a
Salesforce sandbox org, also set `LIGND_OAUTH_SALESFORCE_LOGIN_URL=https://test.salesforce.com`.

Calendly, Cal.com, Open Dental and NexHealth only issue API keys, so they always use the form.

## 6. The phone-number test line (optional)
Without this, phone tests run against Lignd's simulated agent and the page says so. To ring real agents:
1. Create a Retell account for **Lignd itself** (never an agency's). Buy one phone number on it.
2. Create a Retell agent that plays the caller. Its whole prompt can be:
   *"You are calling a business as a customer. Follow this script naturally, one request at a time, and end the call
   politely when it is done: {{lignd_script}}"*
3. In that Retell account, set the account webhook to `https://app.lignd.com/webhooks/testline`.
4. Set `LIGND_TESTLINE_RETELL_KEY` (that account's API key), `LIGND_TESTLINE_CALLER_AGENT_ID`,
   `LIGND_TESTLINE_FROM_NUMBER`.

Limits (to stop anyone ringing numbers they do not own): the agency must confirm it runs the agent; 3 tests per
account (`LIGND_TESTLINE_PER_AGENCY`), one per day; a number at most twice a week across all accounts; at most 12
calls per test (`LIGND_TESTLINE_MAX_CALLS`). Staff are not limited. Cost: roughly 12 calls of 1 to 3 minutes on
your Retell account per test.

## Monitor and recover processing

Use `/live` for web service restarts. Check `/health` from an independent monitor. It returns HTTP 503
when the worker has no heartbeat within two minutes or the oldest due job is ten minutes old. The web
service can still show cases and accept webhooks while the worker is stalled.

Set `LIGND_WORKER_ALERT_EMAIL` and `LIGND_SMTP_URL` on the web service. The web service checks the worker
every 15 seconds after a two-minute startup grace period. Inspect delivery in the staff console outbox.
In private staging, stop the worker and wait for the alert, restart it, then verify that `/health` returns 200.

The agency’s **Needs action** page lists exhausted calls. An operator can open one and choose **Replay analysis**.
The job reuses the stored call, runs the normal analysis and read jobs, and records the replay in the audit log.

## 7. Before the first real agency
- [ ] `/health` is OK, and the staff console shows **OK** for the worker.
- [ ] Sign up as a test agency with a personal email, go through Setup with a real agent, and see "First call received".
- [ ] Password reset email arrives (and not in spam).
- [ ] Stripe test mode: subscribe from Billing with card 4242 4242 4242 4242, and see the plan change to Subscribed.
- [ ] Backups are on (below).
- [ ] Terms of service and privacy policy are linked from your website. For dental and medical clients in the US,
      sign a BAA with your hosting and email providers, and offer one to agencies.

## Backups
- Render: daily backups are included on paid database plans; check **Recovery** in the database settings.
- Own server: run nightly
  `docker compose -f deploy/docker-compose.prod.yml exec -T db pg_dump -U lignd lignd | gzip > lignd-$(date +%F).sql.gz`
  and copy the file off the server.

## Signing keys out of the database (recommended once live)
Approved rule versions are signed per agency. By default the private keys are stored encrypted in the database. To
keep them on disk instead, mount a volume at `/run/secrets/lignd-keys` for the web and worker, then set
`LIGND_KEY_BACKEND=file`, `LIGND_KEY_DIR=/run/secrets/lignd-keys` and run `python -m app.keystore migrate`
once. Vault is also supported (README, Production checklist).

## Updating
Render redeploys on every push. On your own server: `git pull && docker compose -f deploy/docker-compose.prod.yml
up -d --build`. Database changes are applied automatically at start-up and only ever add columns and tables.
