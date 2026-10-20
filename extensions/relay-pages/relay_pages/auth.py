"""Username and password login for the reading pages.

Accounts live in .runtime/users.json with scrypt hashes and are managed with
`relay-page user …`. A one-day signed session is renewed with an HttpOnly refresh
cookie, valid for a year since its last use. Refresh tokens rotate and only their
keyed hashes live on disk. Password changes, account deletion and logout revoke
the associated sessions; replacing .runtime/secret.key logs out every browser.
Failed logins are limited per client address and site-wide.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SESSION_COOKIE = "rp_session"
SESSION_SECONDS = 86400
REFRESH_COOKIE = "rp_refresh"
REFRESH_SECONDS = 365 * 86400
REFRESH_GRACE_SECONDS = 30
MAX_REFRESH_SESSIONS = 20
REFRESH_TOKEN = re.compile(r"^r1\.([a-f0-9]{32})\.[A-Za-z0-9_-]{43}$")
USERNAME = re.compile(r"^[a-z0-9_-]{1,32}$")
PASSWORD_MIN_LENGTH = 8
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
FAILURE_WINDOW = 15 * 60
FAILURES_PER_ADDRESS = 5
FAILURES_SITE_WIDE = 50
GENERATED_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def load_secret(path: Path) -> bytes:
    try:
        secret = path.read_bytes()
        if len(secret) >= 32:
            return secret
    except OSError:
        pass
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    secret = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(secret)
    return secret


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(secret: bytes, message: str) -> str:
    return _b64(hmac.new(secret, message.encode(), hashlib.sha256).digest())


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=SCRYPT_MAXMEM, dklen=32
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(stored: str | None, password: str) -> bool:
    if not stored:
        hash_password(password)  # same cost for unknown users, so timing says nothing
        return False
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = _unb64(digest)
        candidate = hashlib.scrypt(
            password.encode(), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
            maxmem=SCRYPT_MAXMEM, dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, expected)


def fingerprint(stored: str) -> str:
    return hashlib.sha256(stored.encode()).hexdigest()[:12]


def generate_password() -> str:
    """Four groups of five unambiguous characters (about 115 bits)."""
    return "-".join(
        "".join(secrets.choice(GENERATED_ALPHABET) for _ in range(5)) for _ in range(4)
    )


class Users:
    """users.json, read on every check so `relay-page user …` applies without a restart."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        users = data.get("users") if isinstance(data, dict) else None
        return users if isinstance(users, dict) else {}

    def _save(self, users: dict[str, Any]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".users-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"users": users}, handle, indent=1)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def names(self) -> list[str]:
        return sorted(self._load())

    def hash_of(self, username: str) -> str | None:
        record = self._load().get(username)
        return str(record.get("hash")) if isinstance(record, dict) and record.get("hash") else None

    def set_password(self, username: str, password: str) -> None:
        if not USERNAME.match(username):
            raise ValueError("username: 1-32 characters of a-z, 0-9, _ or -")
        if len(password) < PASSWORD_MIN_LENGTH:
            raise ValueError(f"password: at least {PASSWORD_MIN_LENGTH} characters")
        with self._lock:
            users = self._load()
            users[username] = {
                "hash": hash_password(password),
                "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            self._save(users)

    def delete(self, username: str) -> bool:
        with self._lock:
            users = self._load()
            if users.pop(username, None) is None:
                return False
            self._save(users)
            return True

    def authenticate(self, username: str, password: str) -> bool:
        stored = self.hash_of(username) if USERNAME.match(username) else None
        return verify_password(stored, password)


def make_session(
    secret: bytes, username: str, stored_hash: str, now: float | None = None,
    *, session_id: str | None = None,
) -> str:
    expires = int((time.time() if now is None else now) + SESSION_SECONDS)
    payload = (
        f"s3.{username}.{expires}.{fingerprint(stored_hash)}.{session_id}"
        if session_id else f"s2.{username}.{expires}.{fingerprint(stored_hash)}"
    )
    return f"{payload}.{_sign(secret, payload)}"


def check_session(
    secret: bytes, value: str | None, users: Users, now: float | None = None,
    *, sessions: RefreshSessions | None = None,
) -> str | None:
    """The account behind a valid cookie; a deleted account or new password ends it."""
    if not value or not value.isascii():
        return None
    parts = value.split(".")
    if not ((len(parts) == 5 and parts[0] == "s2") or (len(parts) == 6 and parts[0] == "s3")):
        return None
    if not USERNAME.fullmatch(parts[1]):
        return None
    payload = ".".join(parts[:-1])
    if not hmac.compare_digest(_sign(secret, payload), parts[-1]):
        return None
    try:
        expires = int(parts[2])
    except ValueError:
        return None
    if expires <= (time.time() if now is None else now):
        return None
    stored = users.hash_of(parts[1])
    if stored is None or not hmac.compare_digest(fingerprint(stored), parts[3]):
        return None
    if parts[0] == "s3" and (sessions is None or not sessions.active(parts[4], parts[1], now=now)):
        return None
    return parts[1]


@dataclass(frozen=True)
class RefreshedSession:
    username: str
    session_id: str
    token: str | None


class RefreshSessions:
    """Bounded, revocable browser sessions. One server owns this private file."""

    def __init__(self, path: Path, users: Users, secret: bytes) -> None:
        self.path = path
        self.users = users
        self.secret = secret
        self._lock = threading.Lock()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        sessions = data.get("sessions") if isinstance(data, dict) else None
        return sessions if isinstance(sessions, dict) else {}

    def _save(self, sessions: dict[str, Any]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".sessions-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"sessions": sessions}, handle, indent=1)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def _digest(self, token: str) -> str:
        return hmac.new(self.secret, token.encode(), hashlib.sha256).hexdigest()

    def _valid(self, record: Any, now: float) -> bool:
        if not isinstance(record, dict):
            return False
        expiry = record.get("expires_at")
        if not isinstance(expiry, (int, float)) or expiry <= now:
            return False
        if not isinstance(record.get("username"), str) or not isinstance(record.get("fingerprint"), str):
            return False
        stored = self.users.hash_of(record.get("username", ""))
        return stored is not None and hmac.compare_digest(fingerprint(stored), record.get("fingerprint", ""))

    def create(self, username: str, stored_hash: str, now: float | None = None) -> RefreshedSession | None:
        now = time.time() if now is None else now
        with self._lock:
            if self.users.hash_of(username) != stored_hash:
                return None
            sessions = {key: record for key, record in self._load().items() if self._valid(record, now)}
            owned = sorted(
                (key for key, record in sessions.items() if record["username"] == username),
                key=lambda key: sessions[key]["updated_at"],
            )
            for key in owned[:max(0, len(owned) - MAX_REFRESH_SESSIONS + 1)]:
                del sessions[key]
            session_id = secrets.token_hex(16)
            token = f"r1.{session_id}.{secrets.token_urlsafe(32)}"
            sessions[session_id] = {
                "username": username, "fingerprint": fingerprint(stored_hash),
                "digest": self._digest(token), "previous_digest": "", "previous_until": 0,
                "expires_at": int(now + REFRESH_SECONDS), "updated_at": now,
            }
            self._save(sessions)
            return RefreshedSession(username, session_id, token)

    def active(self, session_id: str, username: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            record = self._load().get(session_id)
            return self._valid(record, now) and record["username"] == username

    def rotate(self, token: str | None, now: float | None = None) -> RefreshedSession | None:
        match = REFRESH_TOKEN.fullmatch(token or "")
        if match is None:
            return None
        now = time.time() if now is None else now
        session_id = match[1]
        with self._lock:
            sessions = self._load()
            record = sessions.get(session_id)
            if not self._valid(record, now):
                return None
            digest = self._digest(token or "")
            if hmac.compare_digest(record["digest"], digest):
                fresh = f"r1.{session_id}.{secrets.token_urlsafe(32)}"
                record.update(
                    previous_digest=record["digest"], previous_until=now + REFRESH_GRACE_SECONDS,
                    digest=self._digest(fresh), expires_at=int(now + REFRESH_SECONDS), updated_at=now,
                )
                self._save({key: value for key, value in sessions.items() if self._valid(value, now)})
                return RefreshedSession(record["username"], session_id, fresh)
            if record.get("previous_until", 0) > now and hmac.compare_digest(record.get("previous_digest", ""), digest):
                # Concurrent page/image requests may arrive with the preceding cookie.
                # Do not overwrite the fresh refresh cookie with another rotation.
                return RefreshedSession(record["username"], session_id, None)
            return None

    def revoke_session(self, session_id: str) -> None:
        with self._lock:
            sessions = self._load()
            if sessions.pop(session_id, None) is not None:
                self._save(sessions)

    def revoke(self, token: str | None) -> None:
        match = REFRESH_TOKEN.fullmatch(token or "")
        if match is None:
            return
        with self._lock:
            sessions = self._load()
            record = sessions.get(match[1])
            if record is None:
                return
            digest = self._digest(token or "")
            if any(hmac.compare_digest(record.get(key, ""), digest) for key in ("digest", "previous_digest")):
                del sessions[match[1]]
                self._save(sessions)


class FailureLimiter:
    """Failed logins per client address, plus a site-wide ceiling."""

    def __init__(
        self,
        per_address: int = FAILURES_PER_ADDRESS,
        site_wide: int = FAILURES_SITE_WIDE,
        window: float = FAILURE_WINDOW,
    ) -> None:
        self.per_address = per_address
        self.site_wide = site_wide
        self.window = window
        self._by_address: dict[str, deque[float]] = {}
        self._all: deque[float] = deque()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        while self._all and now - self._all[0] >= self.window:
            self._all.popleft()
        for address in list(self._by_address):
            failures = self._by_address[address]
            while failures and now - failures[0] >= self.window:
                failures.popleft()
            if not failures:
                del self._by_address[address]

    def retry_after(self, address: str, now: float | None = None) -> float:
        """0 when a login attempt is allowed, else seconds to wait."""
        now = time.monotonic() if now is None else now
        with self._lock:
            self._prune(now)
            failures = self._by_address.get(address)
            if failures and len(failures) >= self.per_address:
                return self.window - (now - failures[0])
            if len(self._all) >= self.site_wide:
                return self.window - (now - self._all[0])
            return 0.0

    def record(self, address: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._by_address.setdefault(address, deque()).append(now)
            self._all.append(now)

    def clear(self, address: str) -> None:
        with self._lock:
            self._by_address.pop(address, None)
