"""Password and TOTP primitives, sessions, and the single-process login limiter."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import math
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode

from .config import ConfigError, LoungeConfig
from .store import Store

log = logging.getLogger(__name__)

COOKIE_NAME = "lounge_session"
SESSION_CLOSE_CODE = 4401
SETUP_REQUIRED = "auth.enabled requires both `lounge passwd` and `lounge totp`"
SALT_BYTES = 16
TOTP_STEP = 30
LOCK_SECONDS = 15 * 60
GLOBAL_WINDOW = 60 * 60


def _password_key(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=2**16,
        r=8,
        p=2,
        maxmem=128 * 1024**2,
        dklen=32,
    )


def hash_password(password: str) -> bytes:
    salt = secrets.token_bytes(SALT_BYTES)
    return salt + _password_key(password, salt)


def verify_password(password: str, stored: bytes) -> bool:
    try:
        digest = _password_key(password, stored[:SALT_BYTES])
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(digest, stored[SALT_BYTES:])


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii")


def totp_uri(secret: str, issuer: str, member_id: str) -> str:
    label = f"{quote(issuer, safe='')}:{quote(member_id, safe='')}"
    params = urlencode(
        {"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": 6, "period": 30},
        quote_via=quote,
    )
    return f"otpauth://totp/{label}?{params}"


def totp_code(key: bytes, counter: int, digits: int = 6) -> str:
    digest = hmac.digest(key, counter.to_bytes(8, "big"), "sha1")
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return f"{value % (10**digits):0{digits}d}"


def matching_counter(secret: str, code: str, now: float) -> int | None:
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return None
    key = base64.b32decode(secret)
    current = int(now // TOTP_STEP)
    # Use the latest match if a six-digit code happens to collide within this window.
    matched = None
    for counter in range(max(0, current - 1), current + 2):
        if hmac.compare_digest(code, totp_code(key, counter)):
            matched = counter
    return matched


def session_digest(token: str | None) -> bytes | None:
    if token is None or len(token) != 43 or not token.isascii():
        return None
    return hashlib.sha256(token.encode("ascii")).digest()


async def require_credentials(store: Store) -> None:
    if await store.credentials() is None:
        raise ConfigError(SETUP_REQUIRED)


def check_auth(config: LoungeConfig) -> None:
    if config.auth.enabled and not Store.check_credentials(config.server.data_dir):
        raise ConfigError(SETUP_REQUIRED)


@dataclass
class FailureWindow:
    failures: deque[float] = field(default_factory=deque)
    locked_until: float = 0.0

    def prune(self, now: float, span: int) -> None:
        while self.failures and self.failures[0] <= now - span:
            self.failures.popleft()

    def record(self, now: float, span: int, threshold: int) -> bool:
        self.prune(now, span)
        self.failures.append(now)
        if len(self.failures) < threshold:
            return False
        self.locked_until = now + LOCK_SECONDS
        self.failures.clear()
        return True


class Auth:
    def __init__(self, store: Store, session_days: int) -> None:
        self.store = store
        self.max_age = session_days * 86400
        self._ips: dict[str, FailureWindow] = {}
        self._global = FailureWindow()
        # Count and enforce failures in order, including overlapping login requests.
        self._login_lock = asyncio.Lock()

    async def session_expiry(self, digest: bytes | None) -> float | None:
        if digest is None:
            return None
        return await self.store.session_expiry(digest, time.time())

    def _retry_after(self, ip: str, now: float) -> int:
        for address, window in list(self._ips.items()):
            window.prune(now, LOCK_SECONDS)
            if window.locked_until <= now and not window.failures:
                del self._ips[address]
        window = self._ips.get(ip)
        locked_until = max(self._global.locked_until, window.locked_until if window else 0)
        return max(0, math.ceil(locked_until - now))

    def _record_failure(self, ip: str, now: float) -> None:
        log.warning("login failed from %s", ip)
        if self._ips.setdefault(ip, FailureWindow()).record(now, LOCK_SECONDS, 5):
            log.warning("IP login lock triggered from %s", ip)
        if self._global.record(now, GLOBAL_WINDOW, 20):
            log.warning("room login lock triggered from %s", ip)

    async def login(self, ip: str, password: str, code: str) -> tuple[str | None, int]:
        async with self._login_lock:
            retry = self._retry_after(ip, time.monotonic())
            if retry:
                return None, retry
            credentials = await self.store.credentials()
            if credentials is not None:
                valid_password = await asyncio.to_thread(
                    verify_password, password, credentials.password_hash
                )
                now = time.time()
                counter = matching_counter(credentials.totp_secret, code, now)
                if valid_password and counter is not None:
                    token = secrets.token_urlsafe(32)
                    digest = hashlib.sha256(token.encode("ascii")).digest()
                    if await self.store.open_session(
                        credentials, counter, digest, now, now + self.max_age
                    ):
                        return token, 0
            self._record_failure(ip, time.monotonic())
            return None, 0
