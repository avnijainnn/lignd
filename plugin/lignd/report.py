"""Sending decisions to the Lignd server in the background, and fetching manifest updates.

Nothing here ever runs in the call path: decisions are queued and a daemon thread posts them in batches. If the
server is unreachable the queue is kept (bounded) and retried with backoff, and the optional local log file still
has every decision."""
from __future__ import annotations

import atexit
import json
import queue
import threading
import time
import urllib.error
import urllib.request

MAX_QUEUE = 5000
BATCH = 100


def _request(url: str, *, secret: str | None, data: bytes | None = None, headers: dict | None = None, timeout: float = 5.0):
    h = {'Accept': 'application/json', 'User-Agent': 'lignd-plugin'}
    if secret:
        h['Authorization'] = f'Bearer {secret}'
    if data is not None:
        h['Content-Type'] = 'application/json'
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method='POST' if data is not None else 'GET')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()


def fetch_bundle(url: str, secret: str, agent_id: str, etag: str | None = None, timeout: float = 5.0):
    """Returns (bundle | None, etag). None means "unchanged". Raises OSError when the server cannot be reached
    and ValueError when it answers with an error."""
    from urllib.parse import quote
    sep = '&' if '?' in url else '?'
    code, headers, body = _request(f'{url}{sep}agent_id={quote(str(agent_id))}', secret=secret,
                                   headers={'If-None-Match': etag} if etag else None, timeout=timeout)
    if code == 304:
        return None, etag
    if code != 200:
        try:
            msg = json.loads(body).get('error')
        except (ValueError, AttributeError):
            msg = None
        raise ValueError(f'Lignd answered {code}' + (f': {msg}' if msg else ''))
    hk = {k.lower(): v for k, v in headers.items()}
    return json.loads(body), hk.get('etag')


class Reporter:
    def __init__(self, url: str, secret: str, agent_id: str, plugin_version: str, timeout: float = 5.0):
        self.url, self.secret, self.agent_id, self.plugin_version, self.timeout = url, secret, agent_id, plugin_version, timeout
        self.q: queue.Queue = queue.Queue(maxsize=MAX_QUEUE)
        self.dropped = 0
        self.sent = 0
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._outstanding = 0          # queued or being sent
        self._t = threading.Thread(target=self._run, name='lignd-report', daemon=True)
        self._t.start()
        atexit.register(self.flush, 2.0)

    def add(self, item: dict):
        try:
            with self._lock:
                self._outstanding += 1
            self.q.put_nowait(item)
        except queue.Full:       # never block or grow without bound inside the customer's app
            self._settle(1, dropped=True)

    def _settle(self, n: int, dropped: bool = False):
        with self._lock:
            self._outstanding -= n
            if dropped:
                self.dropped += n
            else:
                self.sent += n

    def _run(self):
        backoff = 1.0
        pending: list[dict] = []
        while True:
            if not pending:
                try:
                    pending.append(self.q.get(timeout=0.5))
                except queue.Empty:
                    if self._stop.is_set():
                        return
                    continue
                while len(pending) < BATCH:
                    try:
                        pending.append(self.q.get_nowait())
                    except queue.Empty:
                        break
            try:
                code, _, body = _request(self.url, secret=self.secret, timeout=self.timeout, data=json.dumps(
                    {'agent_id': self.agent_id, 'plugin_version': self.plugin_version, 'decisions': pending}, default=str).encode())
                if code == 200:
                    self._settle(len(pending))
                    pending, backoff, self.last_error = [], 1.0, None
                    continue
                self.last_error = f'Lignd answered {code}'
                if 400 <= code < 500 and code not in (408, 429):   # the server will never accept these: do not retry forever
                    self._settle(len(pending), dropped=True)
                    pending = []
                    continue
            except (OSError, ValueError) as e:
                self.last_error = type(e).__name__
            if self._stop.wait(backoff):
                self._settle(len(pending), dropped=True)
                return
            backoff = min(backoff * 2, 60.0)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until everything queued so far has been sent (or the timeout passes)."""
        end = time.monotonic() + timeout
        while self._outstanding > 0:
            if time.monotonic() >= end:
                return False
            time.sleep(0.01)
        return True

    def close(self, timeout: float = 2.0):
        self.flush(timeout)
        self._stop.set()
