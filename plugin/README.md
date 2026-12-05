# Lignd plugin

Keeps a voice agent inside the rules its business approved. It runs inside your own app, next to your
speech-to-speech model, and does three things:

1. **Tells the model the rules.** `lignd.instructions()` is the approved manifest as prompt text.
2. **Checks every action before it runs.** A booking outside business hours, a service the business excluded,
   a time that differs from what the caller said, a text with the wrong price: the tool does not run and the
   model gets a line to say instead.
3. **Checks what the agent said.** A wrong price, a promise the business never allows, a question it must never
   ask: you get a correction to feed back to the model.

Checks are local. There is no network call in the call path and no model in the loop; decisions take a few
milliseconds. Reporting to Lignd happens in the background and never blocks a call.

What it does not do: it does not change or improve the speech model. It works from the text your framework gives
it (tool arguments and the conversation transcript), so anything the transcript gets wrong, it cannot see.

## Install

```bash
pip install lignd-0.2.0-py3-none-any.whl      # or: pip install ./plugin
```

Python 3.10+ on Linux or macOS. Depends on `cryptography` and `tzdata` only.

## Setup: three steps

**1. Send Lignd your agent's tool definitions and system prompt.** Lignd drafts the manifest from them, you review
and approve it through a link, and it is signed.

**2. Load the manifest.** Either from the file you download:

```python
from lignd import Lignd

lignd = Lignd.from_file("acme.lignd.json")
```

or from Lignd directly, which also keeps it up to date and reports decisions to your dashboard:

```python
lignd = Lignd.connect(
    "https://<your-lignd-host>/plugin/manifest/<key>",   # from the client's page in Lignd
    agent_id="acme-frontdesk",
    secret=os.environ["LIGND_SECRET"],                   # the gate secret, from Settings
    cache="/var/lib/acme/lignd-manifest.json",           # used if Lignd is unreachable at startup
)
```

**3. Add it to your agent.**

Pipecat:

```python
context = LLMContext(messages=[{"role": "system", "content": SYSTEM_PROMPT + "\n\n" + lignd.instructions()}])
llm.register_function("book_appointment", lignd.pipecat(book_appointment))
llm.register_function("send_sms", lignd.pipecat(send_sms))
# or: lignd.register_pipecat(llm, {"book_appointment": book_appointment, "send_sms": send_sms})
lignd.watch_pipecat(assistant_aggregator, on_flag=handle_correction)      # optional: check what the agent says
```

LiveKit Agents (`@function_tool` on top, `@lignd.tool` under it):

```python
class FrontDesk(Agent):
    def __init__(self):
        super().__init__(instructions=SYSTEM_PROMPT + "\n\n" + lignd.instructions())

    @function_tool
    @lignd.tool
    async def book_appointment(self, context: RunContext, start_time: str, service: str) -> str:
        ...

lignd.watch_livekit(session)      # optional: check what the agent says, and ask it to correct itself
```

Anything else:

```python
d = lignd.check("book_appointment", {"startTime": "2026-11-20T10:00:00-06:00"},
                call_id=call.id, transcript=[{"role": "user", "text": "Friday at 10 please"}])
if d.allowed:
    result = book(...)
    lignd.done(d, ok=True)            # lets Lignd answer a retry with "already booked"
else:
    return d.for_agent()              # hand this to the model as the tool result
```

## Modes

| Mode | What happens |
|---|---|
| `shadow` (default) | Everything is checked and logged. Nothing is blocked. `decision.would_block` tells you what enforce would have done. |
| `enforce` | Actions outside the manifest do not run. |
| `off` | No checks. |

Set it with `Lignd(..., mode="enforce")`, the `LIGND_MODE` environment variable, or on the client's page in Lignd
(used when you `connect`). Start in shadow, read a week of decisions, then enforce.

Other settings: `fail="open"|"closed"` (what to do if the check itself fails; open lets the action through),
`unknown_tools="allow"|"block"` (tools the manifest has no rule for).

## What is checked

| Check | Needs |
|---|---|
| The action is one the business approved (book, reschedule, cancel) | tool name |
| Business hours, minimum notice, booking window, excluded services | a start time and service in the arguments |
| The requested time matches what the caller said, corrections included | the transcript |
| A text or email has approved prices, no forbidden promises, and matches the booking made on this call | the message text |
| A repeat of the same booking on the same call | knowing whether the first one landed (see below) |
| What the agent said: prices and facts, forbidden promises, forbidden questions | the agent's transcript text |

**Transcripts.** For speech-to-speech models, turn on input transcription in your framework. Without a transcript the
time is not compared with what the caller said, and the decision's `notes` say so.

**Repeat bookings.** The plugin answers "already booked" only when it knows the first booking landed. Tell it how to
read your tool's result, or give it a calendar lookup:

```python
lignd = Lignd.from_file(path, booked=lambda result: result.get("status") == "booked")
lignd = Lignd.from_file(path, calendar_lookup=lambda start, args: my_calendar.has(start, args["phone"]))
```

With neither, a repeat is let through and noted. A tool that raises is always treated as "did not land".

## Trust

The manifest file is signed with Ed25519. The plugin always checks that the file was not changed after signing.
To also check **who** signed it, pin the public key Lignd gave you:

```python
Lignd.from_file(path, trusted_key="…")        # or set LIGND_PUBLIC_KEY
```

Use this in production. Without it, someone who can replace the file could sign their own. Manifest updates fetched
by `connect` must be signed by the key the process started with. The mode and fail settings in the file are your
own operating choices and are not part of the signature.

## Reporting and data

With `connect`, or `from_file` plus `secret`, each decision is sent to Lignd in the background: tool name,
arguments, decision, reason, the manifest version, and for speech flags the sentence that was flagged. Pass
`report_args=False` to leave arguments out, or `report=False` to send nothing. `log_path="decisions.jsonl"` keeps a
local copy either way. If Lignd is unreachable, decisions queue in memory (up to 5,000) and are retried.

## Command line

```bash
lignd verify acme.lignd.json --key <public key>
lignd check acme.lignd.json book_appointment '{"startTime": "2026-11-20T21:00:00-06:00"}'
lignd instructions acme.lignd.json
```

## Limits

- The Pipecat and LiveKit wrappers are written against those projects' source and tested with stand-in objects
  that have the same fields. They have not yet been run inside a live Pipecat or LiveKit session.
- English transcripts only.
- Tool names are matched by keyword (`book`, `reschedule`, `cancel`, `sms`, `email`, `transfer`). A tool named
  differently is treated as unknown; ask Lignd to map it.
- Bookings only: the rules cover appointments, messages and what is said. Other kinds of action (payments,
  orders, record changes) are allowed or blocked as a group by `unknown_tools`.

## Durable state (0.2.0)

By default a call's write decisions and booking outcomes live in the process's memory. If the agent can be
restarted mid-call, or several worker processes serve one call, pass a local file so a retry is still recognised:

```python
lignd = Lignd.connect(MANIFEST_URL, agent_id="acme-frontdesk", secret=GATE_SECRET, state_path="lignd-ops.db")
```

The plugin also follows the v2 gate defaults: a booking whose time cannot be read is held when the manifest has
time rules, and a transfer is blocked when the manifest says the agent never hands off.

