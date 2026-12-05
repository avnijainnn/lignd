# Lignd for agencies: getting started

Lignd checks that the voice agents you run for your clients kept their promises. After each call it reads the
business's own calendar or CRM and tells you when the agent said "you're booked" and nothing was booked, promised a
callback nobody made, quoted a wrong price, or failed to hand over to a person. Lignd only reads; it never changes
your agents or your clients' systems.

**Free for 14 days, no card.** Then a monthly price per monitored location.

---

## 1. Try it before connecting anything (5 minutes)
Sign up, open **Phone test**, enter your agent's phone number and a few facts about the business (hours, prices,
what it may do). Lignd's test caller rings the agent with set scenarios and shows where it went wrong. Nothing to
install, no keys.

## 2. Connect your voice platform (10 minutes)
Open **Setup** and pick your platform. Each one shows exact steps and the URL and secret to paste:

| Platform | What you do |
|---|---|
| Retell | Paste your API key, set the account webhook URL. **No key handy?** Use "one agent, no API key": paste a trial link into one agent's webhook setting. |
| Vapi | Set the assistant's Server URL and secret header (Lignd creates the secret). |
| HighLevel Voice AI | A workflow on "Transcript Generated" with a Custom Webhook action and one header. |
| ElevenLabs, Synthflow, Bland | Set the post-call webhook URL, paste the platform's signing secret. |
| Pipecat, LiveKit, n8n, Zapier, Make, in-house | POST each finished call in Lignd's call format with a bearer secret. |
| Anything else | Point its webhook at Lignd and describe its fields in a field map. No code. |

## 3. Add a client and make a test call
Add the business (name, the agent's ID, time zone, type of business), then call the agent. The Setup page shows
**"First call received ✓"** within seconds. If a call arrives for an agent you have not added yet, Setup tells you
which one and offers to add it.

## 4. Connect the business's calendar or CRM (read-only)
On the client page: **Connect Google Calendar / HubSpot / Salesforce / HighLevel** (sign in and approve read-only
access), or paste an API key for Calendly, Cal.com, Open Dental or NexHealth. This is what lets Lignd confirm
bookings, callbacks and texts actually happened.

## 5. Send the rules to the business owner
Lignd drafts what the agent may book, what it must never ask or promise, and when it hands over, from the agent's
own setup. Enter the owner's email and they approve from a link. Every call is then checked against that version.

## 6. Every day
- **Needs action**: the calls that went wrong, most expensive first. Fix the booking, press re-check, note how you
  contacted the customer. A case only closes when a fresh read confirms the fix.
- **Dashboard**: promises kept, money at risk, open cases and time to fix, whether each platform is still
  delivering, and each location against the network for its type of business.
- **Monthly**: send each business its scorecard (client page → Share) under your brand (Settings → Branding).

## Team and billing
- **Settings → Team**: invite operators (work the inbox), viewers (read-only) and owners (settings and billing).
- **Billing**: subscribe any time; the quantity follows your number of locations. Phone tests and sandbox data are free.

## Questions agencies ask
- **Does Lignd change my agent or my client's calendar?** No. It reads after the call. The optional Gate (shadow,
  then enforce) is the only part that sits in the call, and you switch it on per client.
- **What if my platform does not report tool calls?** Lignd judges only what it can see (Bland, for instance, does
  not report tool calls) and never raises a false alarm about what is missing.
- **Where is the data?** In Lignd's hosted database; tokens are encrypted. Transcripts are redacted before any
  optional model reads them.
