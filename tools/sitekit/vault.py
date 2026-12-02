"""admin/vault.json: a GitHub token sealed with a passphrase, for the in-browser editor at admin/.

PBKDF2-SHA256 → AES-256-GCM with a random salt and IV, the repository bound in as associated data: the same scheme the
page uses through Web Crypto, so either one can seal a vault and both can open it. The file is public, so the
passphrase is all that stands between a copy of it and the token: `seal` refuses weak ones and can generate one.
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import json
import math
import re
import secrets
import unicodedata
from pathlib import Path

from .common import now, write_json

PATH = Path('admin/vault.json')
MIN_BITS = 72
ALPHABET = 'abcdefghijkmnpqrstuvwxyz23456789'


def _aesgcm(key: bytes):
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise RuntimeError("sealing needs the 'cryptography' package: pip install cryptography") from None
    return AESGCM(key)


def _key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac('sha256', unicodedata.normalize('NFC', passphrase).encode(), salt, iterations, 32)


def _aad(repo: str) -> bytes:
    return f'un1tz3r0-admin-vault:1:{repo}'.encode()


def bits(p: str) -> int:
    """The page's rough upper bound: length × log2(alphabet size)."""
    pool = sum(n for pat, n in ((r'[a-z]', 26), (r'[A-Z]', 26), (r'\d', 10), (r'[^a-zA-Z\d]', 33)) if re.search(pat, p))
    return math.floor(len(p) * math.log2(pool or 1))


def generate() -> str:
    s = ''.join(secrets.choice(ALPHABET) for _ in range(25))
    return '-'.join(s[i:i + 5] for i in range(0, 25, 5))


def seal(token: str, passphrase: str, repo: str, branch: str, iterations: int = 1_000_000, expires: str | None = None) -> dict:
    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    ct = _aesgcm(_key(passphrase, salt, iterations)).encrypt(iv, token.encode(), _aad(repo))
    b = lambda x: base64.b64encode(x).decode()
    return {'version': 1, 'repo': repo, 'branch': branch, 'kdf': 'PBKDF2-SHA256', 'iterations': iterations,
            'salt': b(salt), 'iv': b(iv), 'ciphertext': b(ct), 'sealed': now(), **({'expires': expires} if expires else {})}


def unseal(vault: dict, passphrase: str) -> str:
    if vault.get('version') != 1 or vault.get('kdf') != 'PBKDF2-SHA256':
        raise ValueError('unknown vault format')
    d = lambda k: base64.b64decode(vault[k])
    aes = _aesgcm(_key(passphrase, d('salt'), vault['iterations']))
    from cryptography.exceptions import InvalidTag
    try:
        return aes.decrypt(d('iv'), d('ciphertext'), _aad(vault['repo'])).decode()
    except InvalidTag:
        raise ValueError('wrong passphrase') from None


def cli(site: Path, action: str, repo: str | None, branch: str, iterations: int, expires: str | None) -> Path | None:
    path = site / PATH
    if action == 'check':
        token = unseal(json.loads(path.read_text()), getpass.getpass('Passphrase: '))
        print(f'opens: a {len(token)}-character token starting {token[:11]}…')
        return None
    token = getpass.getpass('GitHub token (fine-grained, this repo only, Contents read/write): ').strip()
    if not token:
        raise ValueError('no token given')
    passphrase = getpass.getpass('Passphrase (empty to generate one): ')
    if not passphrase:
        passphrase = generate()
        print(f'passphrase: {passphrase}\n(keep it in your password manager; it is not stored anywhere)')
    elif bits(passphrase) < MIN_BITS:
        raise ValueError(f'that passphrase scores {bits(passphrase)} bits; anyone can download the vault, so use {MIN_BITS}+')
    elif getpass.getpass('Again: ') != passphrase:
        raise ValueError('the passphrases differ')
    write_json(path, seal(token, passphrase, repo, branch, iterations, expires))
    print(f'wrote {PATH}')
    return PATH
