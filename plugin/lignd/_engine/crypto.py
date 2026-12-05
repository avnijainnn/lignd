"""The hashing and signature checks the plugin needs. Same canonical form and algorithm as the Lignd server."""
from __future__ import annotations

import base64
import hashlib
import json


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def hash_policy(body: dict) -> str:
    return sha256_hex(canonical(body))


def verify_hash(public_b64: str, sha256: str, signature: str) -> bool:
    if not isinstance(signature, str) or not signature.startswith('ed25519:'):
        return False
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(public_b64)).verify(base64.b64decode(signature[8:]), bytes.fromhex(sha256))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False
