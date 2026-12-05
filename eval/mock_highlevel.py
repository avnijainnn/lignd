"""A local stand-in for the HighLevel v2 API, for connector tests. Not part of the product.

Serves only the read endpoints Lignd's HighLevelCRM calls, with the same paths, auth (Bearer token +
Version header) and response envelopes. Data comes from the JSON file in MOCK_HL_DATA, re-read on every
request so a test harness can change records between reads (delayed writes, fixes).

  uvicorn eval.mock_highlevel:app --port 8799
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

TOKEN = os.environ.get('MOCK_HL_TOKEN', 'hl-test-token')
DATA = Path(os.environ.get('MOCK_HL_DATA', 'mock_hl.json'))
LOG = []


def world():
    try:
        return json.loads(DATA.read_text())
    except (OSError, ValueError):
        return {'locations': {}, 'contacts': {}, 'appointments': {}, 'tasks': {}, 'calendars': []}


def guard(request: Request):
    """Auth, plus failure injection from the data file for acceptance tests:
    world['revoked'] = true -> every call 401 (credentials expired or revoked)
    world['fail'] = {"/contacts/": 503, ...} -> that HTTP status for paths starting with the prefix"""
    LOG.append(request.url.path)
    w = world()
    if w.get('revoked') or request.headers.get('authorization') != f'Bearer {TOKEN}':
        return JSONResponse({'message': 'Invalid JWT'}, 401)
    if not request.headers.get('version'):
        return JSONResponse({'message': 'Version header is required'}, 400)
    for prefix, code in (w.get('fail') or {}).items():
        if request.url.path.startswith(prefix):
            return JSONResponse({'message': f'injected failure {code}'}, int(code))
    return None


def appointment(request: Request):
    if (e := guard(request)):
        return e
    a = world()['appointments'].get(request.path_params['id'])
    return JSONResponse({'appointment': a}) if a else JSONResponse({'message': 'Appointment not found'}, 404)


def contact(request: Request):
    if (e := guard(request)):
        return e
    c = world()['contacts'].get(request.path_params['id'])
    return JSONResponse({'contact': c}) if c else JSONResponse({'message': 'Contact not found'}, 404)


def contact_appointments(request: Request):
    if (e := guard(request)):
        return e
    cid = request.path_params['id']
    return JSONResponse({'events': [a for a in world()['appointments'].values() if a.get('contactId') == cid]})


def contact_tasks(request: Request):
    if (e := guard(request)):
        return e
    return JSONResponse({'tasks': world().get('tasks', {}).get(request.path_params['id'], [])})


def search_contacts(request: Request):
    if (e := guard(request)):
        return e
    q = ''.join(ch for ch in request.query_params.get('query', '') if ch.isdigit())
    loc = request.query_params.get('locationId')
    limit = int(request.query_params.get('limit') or 20)
    out = [c for c in world()['contacts'].values() if c.get('locationId') == loc and q and q in ''.join(ch for ch in c.get('phone', '') if ch.isdigit())]
    return JSONResponse({'contacts': out[:limit], 'meta': {'total': len(out)}})


def conversations(request: Request):
    """world['conversations'][contactId] = [{'id': ..., 'messages': [...]}]"""
    if (e := guard(request)):
        return e
    convs = world().get('conversations', {}).get(request.query_params.get('contactId'), [])
    return JSONResponse({'conversations': [{'id': c['id']} for c in convs], 'total': len(convs)})


def conversation_messages(request: Request):
    """Paged like HighLevel: {'messages': {'messages': [...], 'nextPage': bool, 'lastMessageId': id}}"""
    if (e := guard(request)):
        return e
    w = world()
    size = int(w.get('page_size') or 50)
    msgs = next((c['messages'] for cs in w.get('conversations', {}).values() for c in cs if c['id'] == request.path_params['id']), [])
    last = request.query_params.get('lastMessageId')
    start = next((i + 1 for i, m in enumerate(msgs) if m['id'] == last), 0) if last else 0
    page = msgs[start:start + size]
    more = start + size < len(msgs)
    return JSONResponse({'messages': {'messages': page, 'nextPage': more, 'lastMessageId': page[-1]['id'] if page else None}})


def location(request: Request):
    if (e := guard(request)):
        return e
    loc = world()['locations'].get(request.path_params['id'])
    return JSONResponse({'location': loc}) if loc else JSONResponse({'message': 'Location not found'}, 404)


def calendars(request: Request):
    if (e := guard(request)):
        return e
    loc = request.query_params.get('locationId')
    return JSONResponse({'calendars': [c for c in world()['calendars'] if c.get('locationId') == loc]})


def stats(request: Request):
    return JSONResponse({'requests': len(LOG), 'paths': sorted(set(p.rsplit('/', 1)[0] for p in LOG))})


app = Starlette(routes=[
    Route('/calendars/events/appointments/{id}', appointment),
    Route('/calendars/', calendars),
    Route('/contacts/', search_contacts),
    Route('/contacts/{id}/appointments', contact_appointments),
    Route('/contacts/{id}/tasks', contact_tasks),
    Route('/contacts/{id}', contact),
    Route('/conversations/search', conversations),
    Route('/conversations/{id}/messages', conversation_messages),
    Route('/locations/{id}', location),
    Route('/__stats', stats),
])
