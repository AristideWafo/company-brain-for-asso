"""Authentication, 1-hour JWT session tokens, GitHub OAuth team mapping, and ContextVar."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
import jwt

from gateway.db import VALID_LEVELS, validate_user_level

JWT_ALGORITHM = "HS256"
JWT_TTL_SECONDS = 3600
JWT_ISSUER = "company-brain-for-asso"
MIN_JWT_SECRET_BYTES = 32
GITHUB_TEAM_LEVELS: tuple[tuple[str, int], ...] = (
    ("niveau-3", 3),
    ("niveau-2", 2),
    ("niveau-1", 1),
)


def validate_jwt_secret(secret: str | None, *, required: bool = False) -> str:
    """Validate that a configured JWT secret has >= 32 bytes and is not a CHANGE_ME placeholder."""
    if not secret:
        if required:
            raise OAuthConfigError("BRAIN_JWT_SECRET is required to sign or verify tokens.")
        return ""
    if secret.strip().upper().startswith("CHANGE_ME"):
        raise ValueError("BRAIN_JWT_SECRET must not use a CHANGE_ME placeholder.")
    if len(secret.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
        raise ValueError(f"BRAIN_JWT_SECRET must be at least {MIN_JWT_SECRET_BYTES} bytes.")
    return secret


class AuthError(Exception):
    """Base authentication/authorization error mapped to an HTTP status code."""

    def __init__(self, message: str, *, status_code: int, error_code: str) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code


class InvalidCredentialsError(AuthError):
    """Raised when credentials or tokens are missing, malformed, or expired (HTTP 401)."""

    def __init__(self, message: str = "Invalid or expired credentials.") -> None:
        super().__init__(message, status_code=401, error_code="invalid_token")


class AccessDeniedError(AuthError):
    """Raised when an authenticated user lacks required GitHub team membership (HTTP 403)."""

    def __init__(self, message: str = "User is not authorized for any access level.") -> None:
        super().__init__(message, status_code=403, error_code="access_denied")


class OAuthConfigError(AuthError):
    """Raised when OAuth/JWT server configuration is incomplete (HTTP 503)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=503, error_code="oauth_not_configured")


class UpstreamAuthError(AuthError):
    """Raised when GitHub API returns an unexpected upstream error (HTTP 502/503)."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message, status_code=status_code, error_code="upstream_error")


@dataclass(frozen=True, slots=True)
class AuthPrincipal:
    """Authenticated caller identity bound to a single access level (1, 2, or 3)."""

    user: str
    level: int
    auth_source: str
    expires_at: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.user, str) or not self.user.strip():
            raise ValueError("Principal user must be a non-empty string.")
        validate_user_level(self.level)


@dataclass(frozen=True, slots=True)
class StaticTokenEntry:
    """Pre-shared static token mapped to a fixed user and access level."""

    token: str
    user: str
    level: int


_PRINCIPAL_VAR: ContextVar[AuthPrincipal | None] = ContextVar("brain_principal", default=None)


def get_current_principal() -> AuthPrincipal | None:
    """Return the AuthPrincipal bound to the current async execution context."""
    return _PRINCIPAL_VAR.get()


def require_current_principal() -> AuthPrincipal:
    """Return the bound AuthPrincipal or fail closed with PermissionError."""
    principal = _PRINCIPAL_VAR.get()
    if principal is None:
        raise PermissionError("Unauthenticated request: no AuthPrincipal bound to context.")
    return principal


def set_current_principal(principal: AuthPrincipal) -> Token[AuthPrincipal | None]:
    """Bind an AuthPrincipal to the current async context."""
    return _PRINCIPAL_VAR.set(principal)


def reset_current_principal(token: Token[AuthPrincipal | None]) -> None:
    """Reset the ContextVar using its prior token."""
    _PRINCIPAL_VAR.reset(token)


@contextmanager
def principal_context(principal: AuthPrincipal) -> Iterator[AuthPrincipal]:
    """Context manager binding an AuthPrincipal for the duration of a block."""
    token = set_current_principal(principal)
    try:
        yield principal
    finally:
        reset_current_principal(token)


def issue_session_token(
    user: str,
    level: int,
    *,
    secret: str,
    ttl_seconds: int = JWT_TTL_SECONDS,
    now: int | None = None,
) -> tuple[str, int]:
    """Issue an HS256 JWT valid for up to 3600 seconds (1 hour)."""
    if not isinstance(user, str) or not user.strip():
        raise ValueError("Cannot issue token for empty user.")
    validate_user_level(level)
    validated_secret = validate_jwt_secret(secret, required=True)
    if ttl_seconds <= 0 or ttl_seconds > JWT_TTL_SECONDS:
        raise ValueError(f"Session TTL must be between 1 and {JWT_TTL_SECONDS} seconds.")

    issued_at = int(time.time()) if now is None else int(now)
    expires_at = issued_at + int(ttl_seconds)
    payload = {
        "iss": JWT_ISSUER,
        "sub": user.strip(),
        "level": level,
        "iat": issued_at,
        "exp": expires_at,
    }
    encoded = jwt.encode(payload, validated_secret, algorithm=JWT_ALGORITHM)
    return encoded, expires_at


def verify_session_token(
    token: str,
    *,
    secret: str,
    now: int | None = None,
) -> AuthPrincipal | None:
    """Verify an HS256 session JWT; returns None on any invalid, tampered, or expired token."""
    if not token or not secret:
        return None
    validated_secret = validate_jwt_secret(secret, required=False)
    try:
        options: dict[str, Any] = {"require": ["exp", "iat", "iss", "sub", "level"]}
        if now is not None:
            # Allow deterministic clock testing while still validating exp below.
            options["verify_exp"] = False
        payload = jwt.decode(
            token,
            validated_secret,
            algorithms=[JWT_ALGORITHM],
            issuer=JWT_ISSUER,
            options=options,
            leeway=0,
        )
    except jwt.InvalidTokenError:
        return None

    if not isinstance(payload, dict):
        return None
    if payload.get("purpose") is not None:
        # Reject OAuth state tokens from being used as Bearer session tokens.
        return None

    sub = payload.get("sub")
    level = payload.get("level")
    exp = payload.get("exp")
    iat = payload.get("iat")

    if not isinstance(sub, str) or not sub.strip():
        return None
    if isinstance(level, bool) or not isinstance(level, int) or level not in VALID_LEVELS:
        return None
    if isinstance(exp, bool) or not isinstance(exp, int):
        return None
    if isinstance(iat, bool) or not isinstance(iat, int):
        return None

    current_time = int(time.time()) if now is None else int(now)
    if exp <= current_time:
        return None
    if iat > exp or (exp - iat) > JWT_TTL_SECONDS:
        return None

    return AuthPrincipal(user=sub.strip(), level=level, auth_source="jwt", expires_at=exp)


def create_oauth_state(*, secret: str, ttl_seconds: int = 600) -> tuple[str, str]:
    """Create a short-lived HMAC-signed state JWT and its bound random nonce."""
    validated_secret = validate_jwt_secret(secret, required=True)
    now = int(time.time())
    nonce = secrets.token_urlsafe(24)
    payload = {
        "iss": JWT_ISSUER,
        "purpose": "github_oauth_state",
        "nonce": nonce,
        "iat": now,
        "exp": now + ttl_seconds,
    }
    encoded = jwt.encode(payload, validated_secret, algorithm=JWT_ALGORITHM)
    return encoded, nonce


def issue_oauth_state(*, secret: str, ttl_seconds: int = 600) -> str:
    """Create a short-lived HMAC-signed state token to mitigate OAuth CSRF."""
    state, _ = create_oauth_state(secret=secret, ttl_seconds=ttl_seconds)
    return state


def verify_oauth_state(
    state: str,
    *,
    secret: str,
    expected_nonce: str | None = None,
) -> bool:
    """Verify an HMAC-signed OAuth state token and optionally bind against a cookie nonce."""
    if not state or not secret:
        return False
    validated_secret = validate_jwt_secret(secret, required=False)
    try:
        payload = jwt.decode(
            state,
            validated_secret,
            algorithms=[JWT_ALGORITHM],
            issuer=JWT_ISSUER,
            options={"require": ["exp", "iat", "iss", "purpose", "nonce"]},
            leeway=0,
        )
    except jwt.InvalidTokenError:
        return False
    if not isinstance(payload, dict) or payload.get("purpose") != "github_oauth_state":
        return False
    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        return False
    if expected_nonce is not None:
        if not expected_nonce:
            return False
        return hmac.compare_digest(nonce.encode("utf-8"), expected_nonce.encode("utf-8"))
    return True


def load_static_tokens(raw_json: str | None) -> tuple[StaticTokenEntry, ...]:
    """Parse BRAIN_STATIC_TOKENS_JSON. Returns empty tuple when unset or empty."""
    if raw_json is None or not raw_json.strip():
        return ()

    parsed = json.loads(raw_json)
    entries: list[StaticTokenEntry] = []

    if isinstance(parsed, dict):
        for tok, meta in parsed.items():
            if not isinstance(tok, str) or not tok.strip():
                raise ValueError("Static token key must be a non-empty string.")
            if not isinstance(meta, dict):
                raise TypeError("Static token mapping value must be an object.")
            user = meta.get("user") or meta.get("sub")
            level = meta.get("level")
            if not isinstance(user, str) or not user.strip():
                raise ValueError("Static token 'user' (or 'sub') must be a non-empty string.")
            validate_user_level(level)
            entries.append(StaticTokenEntry(token=tok, user=user.strip(), level=level))
    elif isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict):
                raise TypeError("Static token list items must be objects.")
            tok = item.get("token")
            user = item.get("user") or item.get("sub")
            level = item.get("level")
            if not isinstance(tok, str) or not tok.strip():
                raise ValueError("Static token 'token' must be a non-empty string.")
            if not isinstance(user, str) or not user.strip():
                raise ValueError("Static token 'user' (or 'sub') must be a non-empty string.")
            validate_user_level(level)
            entries.append(StaticTokenEntry(token=tok, user=user.strip(), level=level))
    else:
        raise TypeError("BRAIN_STATIC_TOKENS_JSON must be a JSON object or list.")

    return tuple(entries)


def verify_static_token(token: str, entries: Sequence[StaticTokenEntry]) -> AuthPrincipal | None:
    """Compare SHA-256 digests of static tokens using constant-time hmac.compare_digest."""
    if not token or not entries:
        return None
    presented_digest = hashlib.sha256(token.encode("utf-8")).digest()
    matched: StaticTokenEntry | None = None
    # Iterate across all entries without short-circuiting to keep timing uniform.
    for entry in entries:
        entry_digest = hashlib.sha256(entry.token.encode("utf-8")).digest()
        if hmac.compare_digest(presented_digest, entry_digest):
            matched = entry
    if matched is None:
        return None
    return AuthPrincipal(user=matched.user, level=matched.level, auth_source="static", expires_at=None)


class TokenAuthenticator:
    """Verifies Bearer tokens against static tokens (if enabled) and 1h HS256 JWTs."""

    def __init__(
        self,
        *,
        jwt_secret: str | None = None,
        static_tokens: Sequence[StaticTokenEntry] = (),
    ) -> None:
        self.jwt_secret = validate_jwt_secret(jwt_secret, required=False)
        self.static_tokens = tuple(static_tokens)

    def authenticate_bearer(self, token: str, *, now: int | None = None) -> AuthPrincipal | None:
        if not token:
            return None
        static_match = verify_static_token(token, self.static_tokens)
        if static_match is not None:
            return static_match
        if self.jwt_secret:
            return verify_session_token(token, secret=self.jwt_secret, now=now)
        return None


async def verify_github_access_token(
    github_token: str,
    *,
    github_org: str,
    api_base: str = "https://api.github.com",
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[str, int]:
    """Verify a GitHub access token and map active team membership in ``github_org`` to level 1/2/3."""
    if not github_token or not github_token.strip():
        raise InvalidCredentialsError("Missing GitHub access token.")
    if not github_org or not github_org.strip():
        raise OAuthConfigError("GITHUB_ORG must be configured for GitHub authentication.")

    headers = {
        "Authorization": f"Bearer {github_token.strip()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "company-brain-for-asso-gateway",
    }
    base = api_base.rstrip("/")
    org_escaped = quote(github_org.strip(), safe="")

    client_kwargs: dict[str, Any] = {"timeout": 10.0}
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            user_resp = await client.get(f"{base}/user", headers=headers)
            if user_resp.status_code in (401, 403):
                raise InvalidCredentialsError("GitHub access token is invalid or revoked.")
            if user_resp.status_code == 429:
                raise UpstreamAuthError("GitHub /user rate limited (HTTP 429).", status_code=503)
            if user_resp.status_code >= 500:
                raise UpstreamAuthError(f"GitHub /user failed with HTTP {user_resp.status_code}.")
            if user_resp.status_code != 200:
                raise InvalidCredentialsError(f"GitHub /user returned HTTP {user_resp.status_code}.")

            user_data = user_resp.json()
            login = user_data.get("login") if isinstance(user_data, dict) else None
            if not isinstance(login, str) or not login.strip():
                raise InvalidCredentialsError("GitHub /user response missing login.")
            login = login.strip()
            login_escaped = quote(login, safe="")

            for team_slug, level in GITHUB_TEAM_LEVELS:
                team_url = f"{base}/orgs/{org_escaped}/teams/{team_slug}/memberships/{login_escaped}"
                team_resp = await client.get(team_url, headers=headers)
                if team_resp.status_code == 200:
                    team_data = team_resp.json()
                    if isinstance(team_data, dict) and team_data.get("state") == "active":
                        return login, level
                elif team_resp.status_code == 401:
                    raise InvalidCredentialsError("GitHub access token rejected during team check.")
                elif team_resp.status_code == 429:
                    raise UpstreamAuthError(
                        "GitHub team membership lookup rate limited (HTTP 429).",
                        status_code=503,
                    )
                elif team_resp.status_code >= 500:
                    raise UpstreamAuthError(
                        f"GitHub team membership lookup failed with HTTP {team_resp.status_code}."
                    )
                elif team_resp.status_code in (403, 404):
                    continue
    except AuthError:
        raise
    except httpx.HTTPError as exc:
        raise UpstreamAuthError(f"Failed to contact GitHub API: {exc}") from exc

    raise AccessDeniedError(
        f"User '{login}' is not an active member of niveau-1, niveau-2, or niveau-3 in '{github_org}'."
    )


async def exchange_github_oauth_code(
    code: str,
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str | None = None,
    oauth_base: str = "https://github.com",
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Exchange a GitHub OAuth authorization code for a GitHub access token."""
    if not code or not code.strip():
        raise InvalidCredentialsError("Missing OAuth authorization code.")
    if not client_id or not client_secret:
        raise OAuthConfigError("GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET are required.")

    payload: dict[str, str] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code.strip(),
    }
    if redirect_uri:
        payload["redirect_uri"] = redirect_uri

    client_kwargs: dict[str, Any] = {"timeout": 10.0}
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(
                f"{oauth_base.rstrip('/')}/login/oauth/access_token",
                headers={"Accept": "application/json"},
                data=payload,
            )
            if resp.status_code == 429:
                raise UpstreamAuthError("GitHub OAuth token endpoint rate limited (HTTP 429).", status_code=503)
            if resp.status_code >= 500:
                raise UpstreamAuthError(f"GitHub OAuth token endpoint returned HTTP {resp.status_code}.")
            if resp.status_code != 200:
                raise InvalidCredentialsError("Failed to exchange GitHub OAuth code.")
            data = resp.json()
            token = data.get("access_token") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token.strip():
                raise InvalidCredentialsError("GitHub OAuth exchange did not return an access_token.")
            return token.strip()
    except AuthError:
        raise
    except httpx.HTTPError as exc:
        raise UpstreamAuthError(f"Failed to contact GitHub OAuth endpoint: {exc}") from exc


def resolve_stdio_principal(
    user: str | None = None,
    level: int | str | None = None,
) -> AuthPrincipal:
    """Resolve explicit stdio principal from arguments or BRAIN_STDIO_USER / BRAIN_STDIO_LEVEL."""
    resolved_user = (user if user is not None else os.environ.get("BRAIN_STDIO_USER", "local-dev")).strip()
    if not resolved_user:
        resolved_user = "local-dev"

    raw_level: int | str | None = level if level is not None else os.environ.get("BRAIN_STDIO_LEVEL")
    if raw_level is None or (isinstance(raw_level, str) and not raw_level.strip()):
        raise PermissionError("Stdio mode requires explicit --level or BRAIN_STDIO_LEVEL in (1, 2, 3).")

    if isinstance(raw_level, bool):
        raise PermissionError("Invalid stdio level: boolean is not allowed.")
    try:
        parsed_level = int(raw_level)
    except (TypeError, ValueError) as exc:
        raise PermissionError(f"Invalid stdio level {raw_level!r}; expected 1, 2, or 3.") from exc

    validate_user_level(parsed_level)
    return AuthPrincipal(user=resolved_user, level=parsed_level, auth_source="stdio", expires_at=None)
