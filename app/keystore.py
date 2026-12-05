"""Where manifest signing keys live.

LIGND_KEY_BACKEND selects the store for new keys; every key row records where its private half is, so keys made
under one backend keep working after a switch, and `python -m app.keystore migrate` moves existing keys.

  db     (default)  encrypted with LIGND_SECRET_KEY inside the database. Fine for development; in production the
                    database and the secret usually sit too close together.
  file              one 0600 file per key in LIGND_KEY_DIR, for Docker/Kubernetes secrets or a mounted volume.
  vault             HashiCorp Vault KV v2: VAULT_ADDR, VAULT_TOKEN (or VAULT_TOKEN_FILE), LIGND_VAULT_MOUNT (secret),
                    LIGND_VAULT_PATH (lignd/signing-keys). The private key never touches the database.
  env               read-only: LIGND_SIGNING_KEY_<KEY_ID> holds the PEM. New keys must be provisioned by ops first.

The column `signing_keys.private_key_enc` holds either the encrypted PEM (db) or a reference: ref:file:<id>,
ref:vault:<id>, ref:env:<id>.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from . import config, crypto


class KeyStoreError(RuntimeError):
    pass


def backend() -> str:
    b = (config.env('LIGND_KEY_BACKEND', 'db') or 'db').lower()
    if b not in ('db', 'file', 'vault', 'env'):
        raise KeyStoreError('LIGND_KEY_BACKEND must be db, file, vault or env')
    return b


def _safe(key_id: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9_.\-]{1,120}', key_id or ''):
        raise KeyStoreError('bad key id')
    return key_id


# ----------------------------------------------------------------- file
def _dir() -> Path:
    d = config.env('LIGND_KEY_DIR', '')
    if not d:
        raise KeyStoreError('LIGND_KEY_DIR is not set')
    p = Path(d)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _file_put(key_id, pem):
    path = _dir() / f'{_safe(key_id)}.key'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(pem)


def _file_get(key_id):
    path = _dir() / f'{_safe(key_id)}.key'
    if not path.exists():
        raise KeyStoreError(f'signing key {key_id} not found in LIGND_KEY_DIR')
    return path.read_text()


# ----------------------------------------------------------------- vault (KV v2)
def _vault():
    addr = config.env('VAULT_ADDR', '').rstrip('/')
    tok = config.env('VAULT_TOKEN', '')
    tf = config.env('VAULT_TOKEN_FILE', '')
    if not tok and tf:
        tok = Path(tf).read_text().strip()
    if not addr or not tok:
        raise KeyStoreError('VAULT_ADDR and VAULT_TOKEN (or VAULT_TOKEN_FILE) are required for the vault backend')
    mount = config.env('LIGND_VAULT_MOUNT', 'secret').strip('/')
    path = config.env('LIGND_VAULT_PATH', 'lignd/signing-keys').strip('/')
    return addr, tok, mount, path


def _vault_req(method, key_id, body=None):
    import urllib.error
    import urllib.request
    addr, tok, mount, path = _vault()
    url = f'{addr}/v1/{mount}/data/{path}/{_safe(key_id)}'
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={'X-Vault-Token': tok, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        raise KeyStoreError(f'Vault answered {e.code} for signing key {key_id}')
    except (urllib.error.URLError, OSError) as e:
        raise KeyStoreError(f'Vault unreachable ({type(e).__name__})')


def _vault_put(key_id, pem):
    _vault_req('POST', key_id, {'data': {'private_key': pem}, 'options': {'cas': 0}})   # cas=0: never overwrite a key


def _vault_get(key_id):
    d = _vault_req('GET', key_id)
    pem = ((d.get('data') or {}).get('data') or {}).get('private_key')
    if not pem:
        raise KeyStoreError(f'signing key {key_id} not found in Vault')
    return pem


# ----------------------------------------------------------------- env
def _env_get(key_id):
    name = 'LIGND_SIGNING_KEY_' + re.sub(r'[^A-Z0-9]', '_', _safe(key_id).upper())
    v = os.environ.get(name)
    if not v:
        raise KeyStoreError(f'{name} is not set')
    return v.replace('\\n', '\n')


# ----------------------------------------------------------------- public API
def store(key_id: str, private_pem: str) -> str:
    """Put a new private key in the configured store; returns the value for signing_keys.private_key_enc."""
    b = backend()
    if b == 'db':
        return crypto.encrypt(private_pem)
    if b == 'file':
        _file_put(key_id, private_pem)
        return f'ref:file:{key_id}'
    if b == 'vault':
        _vault_put(key_id, private_pem)
        return f'ref:vault:{key_id}'
    try:   # env: the key must already be provisioned
        _env_get(key_id)
    except KeyStoreError:
        raise KeyStoreError(f'The env key backend cannot create keys. Provision LIGND_SIGNING_KEY_{re.sub(r"[^A-Z0-9]", "_", key_id.upper())} first.')
    return f'ref:env:{key_id}'


def load(stored: str) -> str:
    """The private PEM for a signing_keys row, wherever it lives."""
    if not stored:
        raise KeyStoreError('no private key recorded')
    if stored.startswith('ref:file:'):
        return _file_get(stored[9:])
    if stored.startswith('ref:vault:'):
        return _vault_get(stored[10:])
    if stored.startswith('ref:env:'):
        return _env_get(stored[8:])
    pem = crypto.decrypt(stored)
    if not pem:
        raise KeyStoreError('could not decrypt the signing key: LIGND_SECRET_KEY changed?')
    return pem


def migrate(db, to: str | None = None) -> int:
    """Move every database-held key into the configured backend. Returns how many moved."""
    to = to or backend()
    if to == 'db':
        return 0
    n = 0
    for k in db.all('SELECT * FROM signing_keys'):
        v = k['private_key_enc'] or ''
        if v.startswith('ref:'):
            continue
        pem = crypto.decrypt(v)
        os.environ['LIGND_KEY_BACKEND'] = to
        ref = store(k['key_id'], pem)
        if load(ref) != pem:
            raise KeyStoreError(f'read-back of {k["key_id"]} did not match; nothing changed for it')
        db.update('signing_keys', {'id': k['id']}, private_key_enc=ref)
        n += 1
    return n


if __name__ == '__main__':
    if sys.argv[1:2] == ['migrate']:
        from .db import get_db
        print(f'{migrate(get_db())} key(s) moved to the {backend()} backend')
    else:
        print(__doc__)
