"""Users, PINs, sessions, trusted proxies, CSRF, access tokens, and log redaction."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import httpx
from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError
from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings
from app.db import Database, now_ms

log = logging.getLogger(__name__)

COOKIE = "nightstand_session"
SESSION_MS = 180 * 24 * 3600 * 1000
FREE_ATTEMPTS = 5
MAX_LOCK_MS = 3600 * 1000
PIN_RE = re.compile(r"[0-9]{6,64}")
TOKEN_RE = re.compile(r"[0-9a-f]{64}")

# -- Errors ------------------------------------------------------------------------------------


class ApiError(Exception):
    """An error with the shape of section 6.1. `error_handler` turns it into JSON."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.retryable, self.details, self.headers = retryable, details or {}, headers


def error_response(error: ApiError) -> JSONResponse:
    body = {
        "code": error.code,
        "message": error.message,
        "retryable": error.retryable,
        "details": error.details,
    }
    return JSONResponse({"error": body}, error.status, headers=error.headers)


async def error_handler(_: Request, error: Exception) -> Response:
    assert isinstance(error, ApiError)
    return error_response(error)


# -- Log redaction -----------------------------------------------------------------------------

_TOKEN_PATH = re.compile(r"(/(?:kobo|opds)/)[^/?#\s\"']+")
_TOKEN_QUERY = re.compile(r"([?&](?:token|key|apikey|api_key|access_token)=)[^&#\s\"']+", re.IGNORECASE)


def redact(text: str) -> str:
    """Hide the device tokens in `/kobo/...` and `/opds/...`, and secrets in query strings."""
    return _TOKEN_QUERY.sub(r"\1***", _TOKEN_PATH.sub(r"\1***", text))


def _redact_arg(value: Any) -> Any:
    if isinstance(value, int | float | None):
        return value
    text = str(value)
    clean = redact(text)
    return value if clean == text else clean


def install_log_redaction() -> None:
    """Redact at record creation, so that every handler and library is covered."""
    make = logging.getLogRecordFactory()
    if getattr(make, "redacts_tokens", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = make(*args, **kwargs)
        record.msg = _redact_arg(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: _redact_arg(arg) for key, arg in record.args.items()}
        return record

    factory.redacts_tokens = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


# -- Client address ----------------------------------------------------------------------------


def _is_trusted(settings: Settings, address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip.version == net.version and ip in net for net in settings.trusted_networks)


def client_ip(request: Request, settings: Settings) -> str:
    """The caller's address. `X-Forwarded-For` counts only behind a trusted proxy."""
    peer = request.client.host if request.client else "unknown"
    if not _is_trusted(settings, peer):
        return peer
    hops = [h.strip() for h in ",".join(request.headers.getlist("x-forwarded-for")).split(",")]
    for hop in reversed([h for h in hops if h]):
        try:
            ipaddress.ip_address(hop)
        except ValueError:
            return peer
        peer = hop
        if not _is_trusted(settings, hop):
            return hop
    return peer


class RateLimiter:
    """At most `limit` events per key in a sliding window. In memory; one process."""

    def __init__(self, limit: int, window: float) -> None:
        self.limit, self.window = limit, window
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        """Record one event. Return False when the key is over the limit."""
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > 10_000:
                self._hits = {k: v for k, v in self._hits.items() if v[-1] > now - self.window}
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True


# -- Cloudflare Access -------------------------------------------------------------------------

_SHA256_DER = bytes.fromhex("3031300d060960864801650304020105000420")


def _b64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify_rs256(signing_input: bytes, signature: bytes, n: int, e: int) -> bool:
    """RSASSA-PKCS1-v1_5 with SHA-256: compare against the one valid padded block."""
    size = (n.bit_length() + 7) // 8
    if size < 256 or len(signature) != size:
        return False
    digest = _SHA256_DER + hashlib.sha256(signing_input).digest()
    expected = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    actual = pow(int.from_bytes(signature), e, n).to_bytes(size)
    return hmac.compare_digest(actual, expected)


class CloudflareAccess:
    """Verifies `Cf-Access-Jwt-Assertion` with the public keys of the team."""

    def __init__(self, team_domain: str, audience: str) -> None:
        self.issuer = "https://" + team_domain.removeprefix("https://").strip("/")
        self.audience = audience
        self._keys: dict[str, tuple[int, int]] = {}
        self._loaded = 0.0

    def _fetch_keys(self) -> dict[str, tuple[int, int]]:
        answer = httpx.get(f"{self.issuer}/cdn-cgi/access/certs", timeout=5)
        answer.raise_for_status()
        return {
            key["kid"]: (int.from_bytes(_b64url(key["n"])), int.from_bytes(_b64url(key["e"])))
            for key in answer.json()["keys"]
            if key.get("kty") == "RSA"
        }

    def _key(self, kid: str) -> tuple[int, int] | None:
        age = time.monotonic() - self._loaded
        if not self._loaded or age > 3600 or (kid not in self._keys and age > 60):
            self._keys = self._fetch_keys()
            self._loaded = time.monotonic()
        return self._keys.get(kid)

    def identity(self, assertion: str) -> str | None:
        """The verified e-mail address in lower case, or None."""
        try:
            head, body, signature = assertion.split(".")
            header, claims = json.loads(_b64url(head)), json.loads(_b64url(body))
            key = self._key(header["kid"]) if header.get("alg") == "RS256" else None
            if key is None or not verify_rs256(f"{head}.{body}".encode(), _b64url(signature), *key):
                return None
            audience = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
            now = time.time()
            valid = (
                self.audience in audience
                and claims["iss"] == self.issuer
                and now < claims["exp"]
                and claims.get("nbf", 0) <= now + 60
            )
            return claims["email"].lower() if valid else None
        except (ValueError, KeyError, TypeError, AttributeError, httpx.HTTPError):
            log.warning("could not verify a Cloudflare Access assertion")
            return None


# -- Users and sessions ------------------------------------------------------------------------


@dataclass(frozen=True)
class User:
    id: int
    name: str
    is_admin: bool

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> User:
        return cls(row["id"], row["name"], bool(row["is_admin"]))


def new_token() -> str:
    return secrets.token_hex(32)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings, self.db = settings, db
        self._hasher = PasswordHasher()  # Argon2id
        self._dummy_hash = self._hasher.hash(secrets.token_hex(8))
        self.setup_code: str | None = None
        self._bad_tokens = RateLimiter(limit=30, window=300)
        self._basic_cache: dict[str, tuple[float, User]] = {}
        self._access = (
            CloudflareAccess(settings.cf_access_team_domain, settings.cf_access_aud or "")
            if settings.cf_access_team_domain
            else None
        )

    def startup(self) -> None:
        """Print the one-time setup code, or make the only user when there is no sign-in."""
        with self.db.write() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now_ms(),))
            if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                return
            if self.settings.auth_mode == "none":
                self.create_user(conn, "Reader", is_admin=True)
                return
        self.setup_code = secrets.token_hex(5)
        log.warning("First run. Setup code: %s", self.setup_code)

    def create_user(
        self,
        conn: sqlite3.Connection,
        name: str,
        *,
        pin: str | None = None,
        is_admin: bool = False,
        proxy_identity: str | None = None,
    ) -> User:
        row = conn.execute(
            "INSERT INTO users (name, is_admin, pin_hash, proxy_identity, kobo_token, opds_token,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *",
            (
                name,
                int(is_admin),
                self._hasher.hash(pin) if pin else None,
                proxy_identity,
                new_token(),
                new_token(),
                now_ms(),
            ),
        ).fetchone()
        return User.from_row(row)

    # -- Lockout --

    def _reserve_attempt(self, *keys: str) -> None:
        """Count the attempt before the check, so that parallel guesses cannot pass the limit."""
        now = now_ms()
        locked_until = 0
        with self.db.write() as conn:
            for key in keys:
                row = conn.execute("SELECT * FROM auth_failures WHERE ip = ?", (key,)).fetchone()
                if row and row["locked_until"] and row["locked_until"] > now:
                    locked_until = max(locked_until, row["locked_until"])
            if not locked_until:
                for key in keys:
                    count = conn.execute(
                        "INSERT INTO auth_failures (ip, count) VALUES (?, 1) "
                        "ON CONFLICT (ip) DO UPDATE SET count = count + 1 RETURNING count",
                        (key,),
                    ).fetchone()["count"]
                    if count >= FREE_ATTEMPTS:
                        lock = min(60_000 * 2 ** min(count - FREE_ATTEMPTS, 10), MAX_LOCK_MS)
                        conn.execute(
                            "UPDATE auth_failures SET locked_until = ? WHERE ip = ?",
                            (now + lock, key),
                        )
        if locked_until:
            wait = max(1, (locked_until - now + 999) // 1000)
            raise ApiError(
                429,
                "LOCKED",
                "Too many tries. Wait, then try again.",
                retryable=True,
                details={"retry_after": wait},
                headers={"Retry-After": str(wait)},
            )

    def _clear_attempts(self, *keys: str) -> None:
        with self.db.write() as conn:
            conn.executemany("DELETE FROM auth_failures WHERE ip = ?", [(key,) for key in keys])

    # -- PIN --

    def setup(self, code: str, name: str, pin: str, ip: str, identity: str | None = None) -> User:
        self._reserve_attempt(f"setup:{ip}")
        if not self.setup_code or not hmac.compare_digest(code.strip(), self.setup_code):
            raise ApiError(403, "BAD_SETUP_CODE", "That setup code is not correct.")
        self._check_pin_format(pin)
        with self.db.write() as conn:
            if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                raise ApiError(409, "ALREADY_SET_UP", "This server is already set up.")
            user = self.create_user(conn, name, pin=pin, is_admin=True, proxy_identity=identity)
        self.setup_code = None
        self._clear_attempts(f"setup:{ip}")
        return user

    @staticmethod
    def _check_pin_format(pin: str) -> None:
        if not PIN_RE.fullmatch(pin):
            raise ApiError(422, "BAD_PIN", "Use a PIN of 6 or more digits.")

    def verify_pin(self, user_id: int, pin: str, ip: str) -> User:
        keys = (f"ip:{ip}", f"user:{user_id}")
        self._reserve_attempt(*keys)
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        pin_hash = row["pin_hash"] if row else None
        try:
            self._hasher.verify(pin_hash or self._dummy_hash, pin)
        except (Argon2Error, InvalidHashError):
            pin_hash = None
        if not pin_hash:
            raise ApiError(401, "WRONG_PIN", "That PIN is not correct.", retryable=True)
        self._clear_attempts(*keys)
        return User.from_row(row)

    # -- Sessions --

    def create_session(self, user: User) -> str:
        token, now = secrets.token_urlsafe(32), now_ms()
        with self.db.write() as conn:
            conn.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?)",
                (_hash_token(token), user.id, now, now + SESSION_MS),
            )
        return token

    def end_session(self, token: str) -> None:
        with self.db.write() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash_token(token),))

    def set_cookie(self, response: Response, token: str) -> None:
        response.set_cookie(
            COOKIE,
            token,
            max_age=SESSION_MS // 1000,
            path="/",
            httponly=True,
            secure=self.settings.cookie_secure,
            samesite="lax",
        )

    def clear_cookie(self, response: Response) -> None:
        response.delete_cookie(
            COOKIE, path="/", httponly=True, secure=self.settings.cookie_secure, samesite="lax"
        )

    # -- Who is calling --

    def proxy_identity(self, request: Request) -> str | None:
        """The identity from the proxy, only when the direct peer is a trusted proxy."""
        peer = request.client.host if request.client else ""
        if self.settings.auth_mode != "proxy" or not _is_trusted(self.settings, peer):
            return None
        if self._access:
            assertion = request.headers.get("cf-access-jwt-assertion")
            return self._access.identity(assertion) if assertion else None
        identity = request.headers.get(self.settings.proxy_identity_header, "").strip().lower()
        return identity or None

    def _proxy_user(self, identity: str) -> User | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE proxy_identity = ?", (identity,)
            ).fetchone()
        return User.from_row(row) if row else None

    def authenticate(self, request: Request) -> User | None:
        mode = self.settings.auth_mode
        if mode == "proxy":
            identity = self.proxy_identity(request)
            return self._proxy_user(identity) if identity else None
        with self.db.read() as conn:
            if mode == "none":
                row = conn.execute("SELECT * FROM users ORDER BY id LIMIT 1").fetchone()
            else:
                token = request.cookies.get(COOKIE)
                row = token and conn.execute(
                    "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
                    "WHERE s.token_hash = ? AND s.expires_at > ?",
                    (_hash_token(token), now_ms()),
                ).fetchone()
        return User.from_row(row) if row else None

    # -- Device tokens --

    def user_for_token(
        self, kind: Literal["kobo", "opds"], token: str, request: Request
    ) -> User:
        """The owner of a `/kobo` or `/opds` token. A wrong token gets 404."""
        row = None
        if TOKEN_RE.fullmatch(token):
            with self.db.read() as conn:
                row = conn.execute(
                    f"SELECT * FROM users WHERE {kind}_token = ?", (token,)
                ).fetchone()
        if row:
            return User.from_row(row)
        if not self._bad_tokens.hit(client_ip(request, self.settings)):
            raise ApiError(429, "TOO_MANY_REQUESTS", "Too many requests.", retryable=True)
        raise ApiError(404, "NOT_FOUND", "Not found.")

    def rotate_token(
        self, conn: sqlite3.Connection, user_id: int, kind: Literal["kobo", "opds"]
    ) -> str:
        token = new_token()
        conn.execute(f"UPDATE users SET {kind}_token = ? WHERE id = ?", (token, user_id))
        return token

    def basic_user(self, request: Request) -> User | None:
        """HTTP Basic for OPDS: the user name with the PIN, or with the OPDS token."""
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            name, _, password = base64.b64decode(value, validate=True).decode().partition(":")
        except ValueError:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE name = ? COLLATE NOCASE", (name,)
            ).fetchone()
        if row and hmac.compare_digest(password.encode(), row["opds_token"].encode()):
            return User.from_row(row)
        # Argon2 is slow on purpose, and a reader sends Basic auth with every request.
        secret = f"{row['id'] if row else 0}\0{row['pin_hash'] if row else ''}\0{password}"
        cache_key = _hash_token(secret)
        cached = self._basic_cache.get(cache_key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            user = self.verify_pin(
                row["id"] if row else 0, password, client_ip(request, self.settings)
            )
        except ApiError as error:
            if error.status == 401:
                return None
            raise
        if len(self._basic_cache) > 100:
            self._basic_cache.clear()
        self._basic_cache[cache_key] = (time.monotonic() + 600, user)
        return user


# -- FastAPI dependencies ----------------------------------------------------------------------


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_auth(request: Request) -> Auth:
    return request.app.state.auth


def optional_user(request: Request) -> User | None:
    return get_auth(request).authenticate(request)


def current_user(user: Annotated[User | None, Depends(optional_user)]) -> User:
    if user is None:
        raise ApiError(401, "SIGN_IN", "Sign in first.")
    return user


def admin_user(user: Annotated[User, Depends(current_user)]) -> User:
    if not user.is_admin:
        raise ApiError(403, "ADMIN_ONLY", "Only an admin can do this.")
    return user


CurrentUser = Annotated[User, Depends(current_user)]
AdminUser = Annotated[User, Depends(admin_user)]


# -- CSRF --------------------------------------------------------------------------------------

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class OriginCheckMiddleware:
    """A state-changing `/api` call must come from our own origin."""

    def __init__(self, app: ASGIApp, allowed: Iterable[str]) -> None:
        self.app, self.allowed = app, frozenset(allowed)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] not in _SAFE_METHODS
            and scope["path"].startswith("/api/")
        ):
            origins = [value.decode("latin-1") for k, value in scope["headers"] if k == b"origin"]
            if len(origins) != 1 or origins[0] not in self.allowed:
                error = ApiError(403, "BAD_ORIGIN", "This request came from another site.")
                await error_response(error)(scope, receive, send)
                return
        await self.app(scope, receive, send)
