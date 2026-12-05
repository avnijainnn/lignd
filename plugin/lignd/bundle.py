"""Loading and checking the signed manifest file."""
from __future__ import annotations

import json
from pathlib import Path

from ._engine import crypto

SUPPORTED = (1,)


class LigndError(Exception):
    """The plugin could not start or was used incorrectly."""


class ManifestError(LigndError):
    """The manifest file is missing, malformed, or fails its signature check."""


def verify(bundle: dict, trusted_key: str | None = None) -> dict:
    """Check a manifest file and return it. Raises ManifestError if anything is off.

    Two things are always checked: the manifest's contents hash to the stated value, and that value carries a valid
    Ed25519 signature from the key in the file. That proves the file was not altered after signing. Passing
    `trusted_key` (the public key Lignd gave you) additionally proves who signed it."""
    if not isinstance(bundle, dict) or bundle.get('lignd_bundle') not in SUPPORTED:
        raise ManifestError('not a Lignd manifest file (or made for a newer plugin: upgrade the plugin)')
    try:
        m, sig = bundle['manifest'], bundle['signature']
        body, sha, pub, value = m['body'], m['sha256'], sig['public_key'], sig['value']
    except (KeyError, TypeError):
        raise ManifestError('the manifest file is incomplete')
    if not isinstance(body, dict):
        raise ManifestError('the manifest file is incomplete')
    if crypto.hash_policy(body) != sha:
        raise ManifestError('the manifest was changed after it was signed (contents do not match the hash)')
    if sig.get('alg') != 'ed25519' or not crypto.verify_hash(pub, sha, value):
        raise ManifestError('the manifest signature is not valid')
    if trusted_key and trusted_key.strip() != pub:
        raise ManifestError('the manifest was signed with a different key than the one you trust')
    if not (bundle.get('client') or {}).get('timezone') and not body.get('timezone'):
        raise ManifestError('the manifest file has no timezone')
    return bundle


def load(path: str | Path, trusted_key: str | None = None) -> dict:
    try:
        raw = json.loads(Path(path).read_text(encoding='utf-8'))
    except OSError as e:
        raise ManifestError(f'cannot read the manifest file: {e}')
    except ValueError:
        raise ManifestError('the manifest file is not valid JSON')
    return verify(raw, trusted_key)
