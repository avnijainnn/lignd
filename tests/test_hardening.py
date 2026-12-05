"""Production hardening: signing keys outside the database, secrets from files."""
import http.server
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_lignd import Base  # noqa: E402
from app import config, crypto, keystore, manifest  # noqa: E402


class FakeVault(http.server.BaseHTTPRequestHandler):
    """HashiCorp Vault KV v2, just the data endpoints: POST/GET /v1/<mount>/data/<path>."""
    store = {}

    def _ok(self, body, code=200):
        self.send_response(code); self.send_header('content-type', 'application/json'); self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        if self.headers.get('X-Vault-Token') != 'vtok':
            return self._ok({'errors': ['permission denied']}, 403)
        body = json.loads(self.rfile.read(int(self.headers['content-length'])))
        if self.path in self.store and (body.get('options') or {}).get('cas') == 0:
            return self._ok({'errors': ['check-and-set parameter did not match']}, 400)
        self.store[self.path] = body['data']
        self._ok({'data': {'version': 1}})

    def do_GET(self):
        if self.headers.get('X-Vault-Token') != 'vtok':
            return self._ok({'errors': ['permission denied']}, 403)
        if self.path not in self.store:
            return self._ok({'errors': []}, 404)
        self._ok({'data': {'data': self.store[self.path], 'metadata': {'version': 1}}})

    def log_message(self, *a):
        pass


class KeyStoreTests(Base):
    def setUp(self):
        super().setUp()
        self.env = {}
        self.addCleanup(self._restore)

    def setenv(self, **kw):
        for k, v in kw.items():
            self.env.setdefault(k, os.environ.get(k))
            os.environ[k] = v

    def _restore(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def fresh_key(self):
        # the agency got a database key at sign-up; retire it so the next approval makes a key in the new store
        self.db.run("UPDATE signing_keys SET revoked_at='2026-01-01T00:00:00Z'")

    def signed_ok(self, fresh=True):
        if fresh:
            self.fresh_key()
        v = self.approve()
        env = self.db.one('SELECT * FROM signature_envelopes WHERE manifest_version_id=?', v['id'])
        key = self.db.one('SELECT * FROM signing_keys WHERE key_id=?', env['key_id'])
        self.assertTrue(crypto.verify_hash(key['public_key'], v['sha256'], env['signature']))
        return key

    def test_default_keeps_keys_encrypted_in_the_database(self):
        key = self.signed_ok(fresh=False)
        self.assertFalse(key['private_key_enc'].startswith('ref:'))

    def test_file_backend_keeps_the_private_key_out_of_the_database(self):
        d = tempfile.mkdtemp()
        self.setenv(LIGND_KEY_BACKEND='file', LIGND_KEY_DIR=d)
        key = self.signed_ok()
        self.assertEqual(key['private_key_enc'], f"ref:file:{key['key_id']}")
        f = Path(d) / f"{key['key_id']}.key"
        secret = f.read_text()
        self.assertGreater(len(secret), 30)
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertNotIn(secret, json.dumps([dict(r) for r in self.db.all('SELECT * FROM signing_keys')]))

    def test_vault_backend(self):
        srv = http.server.HTTPServer(('127.0.0.1', 0), FakeVault)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.setenv(LIGND_KEY_BACKEND='vault', VAULT_ADDR=f'http://127.0.0.1:{srv.server_port}', VAULT_TOKEN='vtok')
        key = self.signed_ok()
        self.assertEqual(key['private_key_enc'], f"ref:vault:{key['key_id']}")
        self.assertIn(f"/v1/secret/data/lignd/signing-keys/{key['key_id']}", FakeVault.store)
        with self.assertRaises(keystore.KeyStoreError):          # never overwrites an existing key
            keystore.store(key['key_id'], 'x')
        self.setenv(VAULT_TOKEN='wrong')
        with self.assertRaises(keystore.KeyStoreError):
            keystore.load(key['private_key_enc'])

    def test_env_backend_is_read_only(self):
        self.setenv(LIGND_KEY_BACKEND='env')
        self.fresh_key()
        with self.assertRaises(keystore.KeyStoreError) as e:
            self.approve()
        self.assertIn('Provision LIGND_SIGNING_KEY_', str(e.exception))
        pub, priv = crypto.new_keypair()
        self.setenv(LIGND_SIGNING_KEY_TEST_AGENCY_K9=priv)
        self.assertEqual(keystore.store('test-agency_k9', priv), 'ref:env:test-agency_k9')
        self.assertEqual(keystore.load('ref:env:test-agency_k9'), priv)

    def test_migrate_moves_database_keys_and_signing_still_works(self):
        self.approve()
        d = tempfile.mkdtemp()
        self.setenv(LIGND_KEY_BACKEND='file', LIGND_KEY_DIR=d)
        self.assertEqual(keystore.migrate(self.db), 1)
        self.assertEqual(keystore.migrate(self.db), 0)
        did = manifest.create_draft(self.db, self.cid, dict(manifest.DEFAULT_POLICY, allowed_actions=['book', 'cancel']), by='t')
        v = manifest.approve(self.db, did, approver='Ann', role='agency', method='agency', approved_agent_version='14')
        env = self.db.one('SELECT * FROM signature_envelopes WHERE manifest_version_id=?', v['id'])
        key = self.db.one('SELECT * FROM signing_keys WHERE key_id=?', env['key_id'])
        self.assertTrue(key['private_key_enc'].startswith('ref:file:'))
        self.assertTrue(crypto.verify_hash(key['public_key'], v['sha256'], env['signature']))


class SecretFileTests(unittest.TestCase):
    def test_secret_from_file_and_production_refuses_the_dev_fallback(self):
        saved = {k: os.environ.get(k) for k in ('LIGND_SECRET_KEY_FILE', 'LIGND_ENV')}
        old = config.SECRET_KEY
        try:
            config.SECRET_KEY = ''
            f = Path(tempfile.mkdtemp()) / 'secret'
            f.write_text('from-a-file\n')
            os.environ['LIGND_SECRET_KEY_FILE'] = str(f)
            self.assertEqual(config.secret_key(), 'from-a-file')
            os.environ.pop('LIGND_SECRET_KEY_FILE')
            os.environ['LIGND_ENV'] = 'production'
            with self.assertRaises(RuntimeError):
                config.secret_key()
        finally:
            config.SECRET_KEY = old
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


if __name__ == '__main__':
    unittest.main()
