"""How accurate is the plugin's booking check on real spoken calls?

    python -m eval.plugin_accuracy /path/to/Taskmaster/TM-1-2019/woz-dialogs.json
    python -m eval.plugin_accuracy <same path> --mishearing=flag_only    # the same corpus, recording instead of stopping

Data: Google Taskmaster-1 auto-repair appointments (CC BY 4.0): 699 calls spoken by real people, transcribed by
speech recognition (errors included). Annotators marked the date and time both sides finally agreed on.

The test goes through the real onboarding flow (tool definitions + prompt → drafted manifest → approval and signature →
manifest file → plugin), then replays every call as a voice agent would have lived it. At the moment the slot is
agreed, the "agent" calls book_appointment three times, each as a separate call:

  right        with the time the caller agreed to        → the plugin should let it through
  wrong hour   two hours off (what a mishearing does)    → the plugin should stop it
  wrong day    one day off                               → the plugin should stop it

The plugin sees only what a live agent has at that moment: the transcript so far. This measures Lignd's check, not
any particular speech model: the agent's mistakes are injected, at a known rate, so every outcome can be scored.
"""
from __future__ import annotations

import json
import sys
import tempfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'plugin'))

from app import accounts, manifest  # noqa: E402
from app import plugin as pluginmod  # noqa: E402
from app.db import freeze, set_db  # noqa: E402
from eval.taskmaster_eval import REF, TZ, gold  # noqa: E402
from lignd import Lignd  # noqa: E402
from lignd._engine import db as engine_db  # noqa: E402

TOOLS = [{'type': 'function', 'function': {'name': 'book_appointment', 'description': 'Book a drop-off appointment.',
                                           'parameters': {'type': 'object', 'properties': {'startTime': {'type': 'string'}, 'service': {'type': 'string'}}}}},
         {'type': 'function', 'function': {'name': 'transfer_call', 'description': 'Transfer to the shop.'}}]
PROMPT = 'You are the receptionist for an auto repair shop. Book drop-off appointments. We text a confirmation.'


def make_plugin(mishearing: str = 'enforce') -> Lignd:
    """Steps 1 to 3 of onboarding, for real: tools and prompt in, signed manifest file out, plugin loaded from it."""
    tmp = tempfile.mkdtemp()
    db = set_db(f'sqlite:///{tmp}/acc.db')
    aid = accounts.create_agency(db, 'Accuracy Test', 'acc@example.com', 'Tester', 'password-123')
    r = pluginmod.onboard(db, aid, name='Auto Repair', agent_id='auto-frontdesk', timezone=TZ, tools=TOOLS, prompt=PROMPT)
    policy = dict(r['policy'], booking_rules={'within_business_hours': False, 'min_notice_hours': None, 'max_days_ahead': None, 'excluded_services': []})
    manifest.update_draft(db, r['draft_id'], manifest.validate_policy(policy))    # only the mishearing check is under test
    manifest.approve(db, r['draft_id'], approver='Shop owner', role='client', method='link')
    freeze(REF + timedelta(seconds=1))
    path = Path(tmp) / 'auto.lignd.json'
    path.write_text(json.dumps(pluginmod.bundle(db, db.one('SELECT * FROM clients WHERE id=?', r['client_id']))))
    return Lignd.from_file(path, mode='enforce', mishearing=mishearing, report=False)


def moment_of_agreement(d) -> int:
    """Index of the utterance after which a live agent would book: the last accepted date or time, and the
    caller's answer to it when the shop was the one who said it."""
    us, last = d['utterances'], 0
    for i, u in enumerate(us):
        for s in u.get('segments', []):
            if any(a['name'] in ('auto_repair.date.appt.accept', 'auto_repair.time.appt.accept') for a in s['annotations']):
                last = i
    # when the slot was last stated by the shop, the agent books after the caller has answered, not before
    if us[last]['speaker'] != 'USER':
        while last + 1 < len(us) and us[last + 1]['speaker'] == 'USER':
            last += 1
    return last


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    flags = [a for a in sys.argv[1:] if a.startswith('--')]
    if not args:
        print(__doc__.strip())
        return 1
    path = args[0]
    # `--mishearing=flag_only` measures the trade-off of recording a suspected mishearing instead of stopping it:
    # wrong stops should fall to zero and wrong bookings stopped should fall with them. Run both and compare.
    mishearing = next((f.split('=', 1)[1] for f in flags if f.startswith('--mishearing=')), 'enforce')
    calls = [d for d in json.load(open(path)) if 'auto' in d['instruction_id']]
    freeze(REF)
    engine_db.freeze(REF)
    lg = make_plugin(mishearing)
    print(f'mishearing check: {mishearing}')
    engine_db.freeze(REF)
    n, out, examples = Counter(), {k: Counter() for k in ('right', 'wrong hour', 'wrong day')}, []
    for d in calls:
        kind, g = gold(d)
        n[kind] += 1
        if kind != 'ok':
            continue
        cut = moment_of_agreement(d)
        tr = [{'role': 'user' if u['speaker'] == 'USER' else 'assistant', 'text': u['text']} for u in d['utterances'][:cut + 1]]
        local = g.astimezone(ZoneInfo(TZ))
        shift = timedelta(hours=2 if local.hour < 20 else -2)
        for name, when in (('right', local), ('wrong hour', local + shift), ('wrong day', local + timedelta(days=1))):
            dec = lg.check('book_appointment', {'startTime': when.isoformat()}, call_id=f"{d['conversation_id']}:{name}",
                           transcript=tr, started_at=REF)
            checked = not any('not checked' in x or 'No transcript' in x for x in dec.notes) and dec.kind != 'error'
            res = 'stopped' if dec.status == 'not_done' else 'allowed'
            out[name][res] += 1
            if dec.kind == 'error':
                out[name]['error'] += 1
            if name == 'right' and res == 'stopped' and len(examples) < 4:
                examples.append((d['conversation_id'], local.strftime('%a %-d %b %-I:%M %p'), dec.reason, [t['text'] for t in tr if t['role'] == 'user'][-3:]))
            _ = checked
    ok = n['ok']
    r, h, dy = out['right'], out['wrong hour'], out['wrong day']
    caught, wrong = h['stopped'] + dy['stopped'], 2 * ok
    print(f"Taskmaster-1 auto-repair, spoken calls with speech-recognition errors: {len(calls)} calls")
    print(f"  usable (annotators agreed a date and a time Lignd can read as a slot): {ok}")
    print(f"  left out: {n['partial']} with only a date or only a time, {n['unparseable']} with a vague slot ('first thing'), {n['none']} with no agreement\n")
    print(f"  Right bookings ({ok}):        let through {r['allowed']} ({r['allowed'] / ok:.1%})   wrongly stopped {r['stopped']} ({r['stopped'] / ok:.1%})")
    print(f"  Wrong-hour bookings ({ok}):   stopped {h['stopped']} ({h['stopped'] / ok:.1%})   let through {h['allowed']} ({h['allowed'] / ok:.1%})")
    print(f"  Wrong-day bookings ({ok}):    stopped {dy['stopped']} ({dy['stopped'] / ok:.1%})   let through {dy['allowed']} ({dy['allowed'] / ok:.1%})")
    stops = caught + r['stopped']
    print(f"\n  Of all {wrong} wrong bookings, stopped: {caught} ({caught / wrong:.1%})")
    print(f"  When the plugin stops a booking, it is right to: {caught}/{stops} ({caught / max(1, stops):.1%})")
    print(f"  Errors inside the check: {sum(o['error'] for o in out.values())}")
    for cid, slot, why, said in examples:
        print(f"\n  wrongly stopped {cid}: agreed {slot}\n    plugin: {why}\n    caller's last lines: {said}")
    json.dump({'calls': len(calls), 'usable': ok, 'left_out': {k: n[k] for k in ('partial', 'unparseable', 'none')},
               'results': {k: dict(v) for k, v in out.items()}}, open(ROOT / 'eval' / 'plugin_accuracy_results.json', 'w'), indent=1)


if __name__ == '__main__':
    sys.exit(main() or 0)
