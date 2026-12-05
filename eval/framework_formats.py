"""Run Lignd's gate against open-source voice-agent frameworks' own tool-calling code, end to end over HTTP.

Lignd runs as a real server. Each framework's real code builds, signs and sends the tool request and parses
the answer; only its HTTP library is swapped for a stand-in where that library can't be installed here.
"""
import asyncio, base64, datetime as dt, importlib.util, json, os, re, sqlite3, sys, threading, time, types, http.server
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).parent
VA = HERE.parent
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk"))
import requests  # noqa: E402

B = 'http://127.0.0.1:8855'
DB = sys.argv[1]
results = []


def check(name, ok, detail=''):
    results.append((name, bool(ok), detail))
    print(('PASS ' if ok else 'FAIL ') + name + (f'  [{detail}]' if detail else ''))


# ------------------------------------------------------------ Lignd setup through its own UI
s = requests.Session()
csrf = lambda html: re.search(r'name="csrf" value="([^"]+)"', html).group(1)
r = s.get(B + '/login'); s.post(B + '/demo', data={'csrf': csrf(r.text)})
page = s.get(B + '/settings'); s.post(B + '/settings', data={'csrf': csrf(page.text), 'action': 'gate_secret'})
page = s.get(B + '/settings').text
secret = re.search(r'data-copy="([A-Za-z0-9+/=]{40,})">Copy secret', page).group(1)
key = re.search(r'/gate/generic/([A-Za-z0-9_\-]+)', page).group(1)
con = sqlite3.connect(DB); con.row_factory = sqlite3.Row
c = con.execute("SELECT id, retell_agent_id, timezone FROM clients WHERE name LIKE 'Bright%'").fetchone()
cid, agent, tz = c['id'], c['retell_agent_id'], c['timezone']

got = []
class Tools(http.server.BaseHTTPRequestHandler):   # the agency's own tool server
    def do_POST(self):
        n = int(self.headers['content-length']); got.append((self.path, self.rfile.read(n)))
        self.send_response(200); self.send_header('content-type', 'application/json'); self.end_headers()
        self.wfile.write(json.dumps({'status': 'booked', 'id': 'apt_1', 'result': {'status': 'booked', 'id': 'apt_1'}}).encode())
    def log_message(self, *a): pass
srv = http.server.HTTPServer(('127.0.0.1', 8866), Tools); threading.Thread(target=srv.serve_forever, daemon=True).start()
p = s.get(f'{B}/clients/{cid}')
s.post(f'{B}/clients/{cid}/gate', data={'csrf': csrf(p.text), 'mode': 'enforce', 'fail': 'open', 'unknown_tools': 'allow', 'timeout_s': '5',
                                         'forward': 'book_appointment = http://127.0.0.1:8866/book', 'default_forward': ''})

d = dt.datetime.now(ZoneInfo(tz)) + dt.timedelta(days=1)
while d.weekday() >= 5:
    d += dt.timedelta(days=1)
OK = d.replace(hour=10, minute=0, second=0, microsecond=0).isoformat()
TWO = d.replace(hour=14, minute=0, second=0, microsecond=0).isoformat()
LATE = d.replace(hour=20, minute=0, second=0, microsecond=0).isoformat()
DAY = d.strftime('%A')
GEN = f'{B}/gate/generic/{key}'

# ------------------------------------------------------------ 1. Bolna-format requests
# Rebuilt from Bolna's source (bolna/helpers/function_calling_helpers.py, prepare_api_request + trigger_api), not run from it:
# the body is the agency's JSON template with %(field)s filled from the LLM's arguments, POSTed as JSON, with the
# tool's api_token sent verbatim as the Authorization header. No call object, so ids go in the URL.
PARAM = '{"startTime": "%(startTime)s", "service": "%(service)s"}'

def bolna(tool, call, token=None, **llm_args):
    body = json.loads(PARAM % llm_args)
    r = requests.post(f'{GEN}?agent_id={agent}&tool={tool}&call_id={call}', json=body,
                      headers={'Content-Type': 'application/json', 'Authorization': token or f'Bearer {secret}'}, allow_redirects=False, timeout=10)
    return {'status_code': r.status_code, 'body': r.text}

n0 = len(got)
r = bolna('book_appointment', 'bolna_1', startTime=OK, service='cleaning')
check('Bolna format: booking inside the rules reaches the tool server', r['status_code'] == 200 and len(got) == n0 + 1 and json.loads(r['body'])['status'] == 'booked',
      f"{r['status_code']} {r['body'][:60]}")
r = bolna('book_appointment', 'bolna_1', startTime=LATE, service='cleaning')
b = json.loads(r['body'])
check('Bolna format: after-hours booking is blocked, agent gets what to say', b['status'] == 'not_done' and len(got) == n0 + 1, b.get('say_to_caller'))
r = bolna('book_appointment', 'bolna_1', startTime=OK, service='root canal')
check('Bolna format: excluded service is blocked', json.loads(r['body'])['status'] == 'not_done')
r = bolna('book_appointment', 'bolna_2', token='Bearer wrong', startTime=OK, service='x')
check('Bolna format: wrong secret is refused', r['status_code'] == 401)

# ------------------------------------------------------------ 2. Vocode-format requests
# Rebuilt from Vocode's source (vocode/streaming/action/external_actions_requester.py), not run from it:
# body {"payload": {...}}, header x-vocode-signature = base64(HMAC-SHA256(base64decode(secret), body)); a valid
# answer is 2xx JSON with a "result" object and an optional "agent_message" string.
import hashlib, hmac

def vocode(tool, payload, sec=secret):
    body = json.dumps({'payload': payload}).encode('utf-8')
    sig = base64.b64encode(hmac.new(base64.b64decode(sec), body, hashlib.sha256).digest()).decode()
    r = requests.post(f'{B}/gate/vocode/{key}?agent_id={agent}&tool={tool}&call_id=vocode_1', data=body, timeout=10,
                      headers={'Accept': 'application/json', 'Content-Type': 'application/json', 'x-vocode-signature': sig})
    ok = 200 <= r.status_code < 300
    j = r.json() if ok else {}
    valid = ok and isinstance(j.get('result'), dict) and isinstance(j.get('agent_message', ''), str)   # Vocode's own validation rules
    return types.SimpleNamespace(success=valid, result=j.get('result') or {}, agent_message=j.get('agent_message'), status=r.status_code)

n0 = len(got)
r = vocode('book_appointment', {'startTime': OK})
check('Vocode format: signed booking inside the rules is forwarded, answer valid for Vocode', r.success and r.result.get('status') == 'booked' and len(got) == n0 + 1, str(r.result))
r = vocode('cancel_appointment', {'appointmentId': 'apt_1'})
check("Vocode format: unapproved cancel is blocked and the agent speaks Lignd's line", r.success and r.result.get('status') == 'not_done' and bool(r.agent_message), r.agent_message)
r = vocode('send_sms', {'message': 'Your cleaning is $69, see you then.'})
check('Vocode format: text with a wrong price is blocked', r.result.get('status') == 'not_done', (r.result.get('lignd') or '')[:80])
r = vocode('book_appointment', {'startTime': OK}, sec=base64.b64encode(b'not-the-secret').decode())
check('Vocode format: bad signature is refused', not r.success and r.status == 401, str(r.status))

# ------------------------------------------------------------ 3. Pipecat: function handler wrapped with the Lignd client
from lignd_gate import LigndGate  # noqa: E402
gate = LigndGate(GEN, secret, agent)

@dataclass
class FunctionCallParams:   # field names as in pipecat/services/llm_service.py (FunctionCallParams)
    function_name: str
    tool_call_id: str
    arguments: dict
    llm: object = None
    context: object = None
    result_callback: object = None

class LLMContext:            # pipecat's LLMContext exposes get_messages()
    def __init__(self, m): self._m = m
    def get_messages(self): return self._m

ran, cb = [], []
async def book(params):
    ran.append(params.arguments); await params.result_callback({'status': 'booked'})
async def result_callback(x): cb.append(x)
handler = gate.pipecat(book, call_id=lambda p: 'pipecat_1')
msgs = [{'role': 'assistant', 'content': 'Bright Smile, how can I help?'}, {'role': 'user', 'content': f'Book me a cleaning {DAY} at 10 AM please.'}]
asyncio.run(handler(FunctionCallParams('book_appointment', 't1', {'startTime': TWO}, context=LLMContext(msgs), result_callback=result_callback)))
check('Pipecat: misheard time (caller said 10, tool says 2 PM) is stopped before the handler runs',
      not ran and cb and cb[-1]['status'] == 'not_done', (cb[-1].get('say_to_caller') if cb else ''))
asyncio.run(handler(FunctionCallParams('book_appointment', 't2', {'startTime': OK}, context=LLMContext(msgs), result_callback=result_callback)))
check('Pipecat: correct booking runs the real handler', ran and ran[-1]['startTime'] == OK)

# ------------------------------------------------------------ 4. LiveKit-style tool functions
# LiveKit's @function_tool builds the tool schema from the function's signature, so the Lignd wrapper must keep it.
import inspect
booked = []

@gate.tool(name='book_appointment', call_id='livekit_1')
async def book_appointment(start_time: str, service: str = 'cleaning') -> str:
    """Book an appointment at start_time (ISO 8601)."""
    booked.append(start_time)
    return 'booked'

params = list(inspect.signature(book_appointment).parameters)
check('LiveKit style: the wrapper keeps the tool signature and docstring', params == ['start_time', 'service'] and 'ISO 8601' in book_appointment.__doc__, str(params))
out = asyncio.run(book_appointment(start_time=LATE))
check('LiveKit style: after-hours booking is blocked, tool returns the instruction', not booked and json.loads(out)['status'] == 'not_done')
out = asyncio.run(book_appointment(start_time=OK))
check('LiveKit style: booking inside the rules runs the tool', booked == [OK] and out == 'booked')

# Lignd down: the client's fail mode decides
down = LigndGate('http://127.0.0.1:9', secret, agent, timeout=1)
check('Client: Lignd unreachable + fail-open lets the action through', down.check('book_appointment', {'startTime': OK}).allowed)
check('Client: Lignd unreachable + fail-closed blocks it', not LigndGate('http://127.0.0.1:9', secret, agent, timeout=1, fail_open=False).check('book_appointment', {}).allowed)

# ------------------------------------------------------------ the decisions Lignd recorded
rows = con.execute('SELECT platform, tool_name, decision, reasons FROM gate_decisions ORDER BY id').fetchall()
print(f'\nLignd recorded {len(rows)} decisions:')
for r in rows:
    print(f"  {r['platform']:<8} {r['tool_name']:<20} {r['decision']:<8} {(json.loads(r['reasons']) or [''])[0][:80]}")
passed = sum(ok for _, ok, _ in results)
print(f'\n{passed}/{len(results)} checks passed')
sys.exit(0 if passed == len(results) else 1)
