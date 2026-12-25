"""Authentication helpers: password hashing, session guards, rate limiting."""

import asyncio
import collections
import hashlib
import hmac
import logging
import os
import secrets
import time

from fastapi import HTTPException, Request

from config import get_secret_key_from_config, metrics_token
from db import get_or_create_secret_key, get_user_hash, upsert_user

logger = logging.getLogger(__name__)


def hash_password(plain: str) -> str:
    """Hash a plaintext password with scrypt. Returns 'salt_hex:hash_hex'."""
    salt = os.urandom(16)
    key = hashlib.scrypt(plain.encode(), salt=salt, n=16384, r=8, p=1)
    return salt.hex() + ":" + key.hex()


# Well-formed hash matching no password: verified when the username does not exist.
DUMMY_PASSWORD_HASH = "00" * 16 + ":" + "00" * 64


def verify_password(plain: str, stored: str) -> bool:
    """Verify a plaintext password against a stored 'salt_hex:hash_hex' string."""
    try:
        salt_hex, key_hex = stored.split(":", 1)
        key = hashlib.scrypt(plain.encode(), salt=bytes.fromhex(salt_hex), n=16384, r=8, p=1)
        return hmac.compare_digest(key.hex(), key_hex)
    except Exception:  # broad catch intentional: any malformed hash → reject
        return False


async def init_admin_user() -> None:
    """
    Ensure at least one user exists in DB.

    - If the user already exists in DB: keep the stored password (DB wins over env var).
    - Else if ADMIN_PASSWORD env var is set: create admin with that password.
    - Else: generate a random password, store it, log it.
    """
    admin_username = os.environ.get("ADMIN_USERNAME", "admin")

    if await get_user_hash(admin_username):
        return

    admin_password = os.environ.get("ADMIN_PASSWORD")
    if admin_password:
        await upsert_user(admin_username, await asyncio.to_thread(hash_password, admin_password))
        logger.info("Admin user '%s' created from ADMIN_PASSWORD env var", admin_username)
    else:
        admin_password = secrets.token_urlsafe(16)
        await upsert_user(admin_username, await asyncio.to_thread(hash_password, admin_password))
        sep = "=" * 56
        logger.warning(sep)
        logger.warning("  FIRST RUN - admin account created")
        logger.warning("  Username : %s", admin_username)
        logger.warning("  Password : %s", admin_password)
        logger.warning("  Set ADMIN_PASSWORD env var to set initial password")
        logger.warning(sep)


async def resolve_secret_key() -> str:
    """
    Return the secret key for session signing. Precedence: env > config > database.

    The database fallback generates a random key on first run and persists it, so
    sessions survive restarts. It must never be *derived* from something public:
    a key computed from the config path is identical on every installation, which
    lets anyone forge a signed session cookie and bypass authentication entirely.
    """
    if v := os.environ.get("SECRET_KEY"):
        return v
    if sk := get_secret_key_from_config():
        return sk
    logger.warning(
        "No SECRET_KEY configured - using a random key persisted in the database. "
        "Set SECRET_KEY or auth.secret_key to control it explicitly."
    )
    return await get_or_create_secret_key()


def password_fingerprint(stored_hash: str) -> str:
    """Short digest of a stored password hash, kept in the session to detect password changes."""
    return hashlib.sha256(stored_hash.encode()).hexdigest()[:16]


async def is_authenticated(request: Request) -> bool:
    """True if the session is valid and predates no password change."""
    session = request.session
    if not session.get("authenticated"):
        return False
    stored = await get_user_hash(str(session.get("username", "")))
    fp = session.get("pwfp")
    if stored and isinstance(fp, str) and secrets.compare_digest(fp, password_fingerprint(stored)):
        return True
    session.clear()
    return False


async def require_auth(request: Request) -> None:
    """FastAPI dependency: raises 401 unless the session is valid."""
    if not await is_authenticated(request):
        raise HTTPException(status_code=401, detail="Authentication required")


async def require_metrics_auth(request: Request) -> None:
    """/metrics guard: valid bearer token (METRICS_TOKEN) or a valid session, else 401."""
    expected = metrics_token()
    header = request.headers.get("Authorization", "")
    if expected and header.lower().startswith("bearer "):
        if secrets.compare_digest(header[7:].strip().encode(), expected.encode()):
            return
    await require_auth(request)


_login_attempts: dict[str, collections.deque] = {}
_LOGIN_MAX = 10
_LOGIN_WINDOW = 60  # seconds
_LOGIN_MAX_TRACKED = 10_000  # hard cap on tracked IPs (X-Forwarded-For is spoofable)


def _evict_login_attempts(now: float) -> None:
    """Drop expired entries; if still at the cap, drop the oldest half."""
    for k in [k for k, q in _login_attempts.items() if not q or q[-1] < now - _LOGIN_WINDOW]:
        del _login_attempts[k]
    if len(_login_attempts) >= _LOGIN_MAX_TRACKED:
        for k in sorted(_login_attempts, key=lambda k: _login_attempts[k][-1])[
            : _LOGIN_MAX_TRACKED // 2
        ]:
            del _login_attempts[k]


def login_rate_limit(ip: str) -> bool:
    """Return True if the IP is within the rate limit, False if blocked."""
    now = time.time()
    if ip not in _login_attempts and len(_login_attempts) >= _LOGIN_MAX_TRACKED:
        _evict_login_attempts(now)
    q = _login_attempts.setdefault(ip, collections.deque())
    while q and q[0] < now - _LOGIN_WINDOW:
        q.popleft()
    if len(q) >= _LOGIN_MAX:
        return False
    q.append(now)
    return True
