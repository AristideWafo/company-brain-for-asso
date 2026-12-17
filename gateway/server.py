"""MCP server (tools & brain://index resource) and Starlette HTTP/OAuth ASGI app."""

from __future__ import annotations

import os
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import anyio
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from gateway.audit import AuditLogger, resolve_audit_log_path
from gateway.auth import (
    JWT_TTL_SECONDS,
    AuthError,
    AuthPrincipal,
    TokenAuthenticator,
    create_oauth_state,
    exchange_github_oauth_code,
    issue_session_token,
    load_static_tokens,
    require_current_principal,
    reset_current_principal,
    set_current_principal,
    validate_jwt_secret,
    verify_github_access_token,
    verify_oauth_state,
)
from gateway.facets import chercher, chronologie, contexte, get_index, lire

_OAUTH_NONCE_COOKIE = "brain_oauth_nonce"
VALID_AUTH_MODES: frozenset[str] = frozenset({"github", "static", "hybrid"})

_PUBLIC_PATHS: frozenset[str] = frozenset(
    {
        "/healthz",
        "/oauth/github/login",
        "/oauth/github/callback",
        "/oauth/token",
    }
)


def get_gateway_version() -> str:
    """Resolve package version from VERSION file or installed package metadata."""
    version_file = Path(__file__).resolve().parent.parent / "VERSION"
    if version_file.is_file():
        content = version_file.read_text(encoding="utf-8").strip()
        if content:
            return content
    try:
        return pkg_version("company-brain-for-asso")
    except PackageNotFoundError:
        return "0.1.0"


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    """Runtime configuration for the read-only multi-level MCP gateway."""

    db_dir: Path
    audit_log: Path | None = None
    auth_mode: str = "hybrid"
    jwt_secret: str | None = None
    static_tokens_json: str | None = None
    github_org: str | None = None
    github_client_id: str | None = None
    github_client_secret: str | None = None
    github_redirect_uri: str | None = None
    public_url: str | None = None
    github_api_base: str = "https://api.github.com"
    github_oauth_base: str = "https://github.com"
    github_transport: httpx.AsyncBaseTransport | None = None
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        normalized_mode = self.auth_mode.strip().lower() if isinstance(self.auth_mode, str) else ""
        if normalized_mode not in VALID_AUTH_MODES:
            raise ValueError(
                f"Invalid AUTH_MODE {self.auth_mode!r}; expected one of: github, static, hybrid."
            )
        object.__setattr__(self, "auth_mode", normalized_mode)

        has_static = bool(self.static_tokens_json and self.static_tokens_json.strip())
        if normalized_mode == "github" and has_static:
            raise ValueError(
                "AUTH_MODE=github cannot be enabled while BRAIN_STATIC_TOKENS_JSON is non-empty."
            )
        if normalized_mode in ("github", "hybrid") and self.jwt_secret:
            validate_jwt_secret(self.jwt_secret, required=False)

    @classmethod
    def from_env(
        cls,
        *,
        db_dir: Path | str | None = None,
        audit_log: Path | str | None = None,
    ) -> GatewayConfig:
        resolved_db = Path(db_dir) if db_dir is not None else Path(os.environ.get("BRAIN_DB_DIR", "db"))
        resolved_audit = Path(audit_log) if audit_log is not None else None
        raw_static = os.environ.get("BRAIN_STATIC_TOKENS_JSON")
        has_static = bool(raw_static and raw_static.strip())
        raw_mode = os.environ.get("AUTH_MODE", "").strip().lower()
        resolved_mode = raw_mode if raw_mode else ("hybrid" if has_static else "github")

        raw_hosts = os.environ.get("BRAIN_ALLOWED_HOSTS", "").strip()
        allowed_hosts = tuple(h.strip() for h in raw_hosts.split(",") if h.strip()) if raw_hosts else ()
        raw_origins = os.environ.get("BRAIN_ALLOWED_ORIGINS", "").strip()
        allowed_origins = (
            tuple(o.strip().rstrip("/") for o in raw_origins.split(",") if o.strip())
            if raw_origins
            else ()
        )
        raw_jwt = os.environ.get("BRAIN_JWT_SECRET")
        raw_public = os.environ.get("BRAIN_PUBLIC_URL", "").strip() or None
        return cls(
            db_dir=resolved_db,
            audit_log=resolved_audit,
            auth_mode=resolved_mode,
            jwt_secret=raw_jwt if raw_jwt else None,
            static_tokens_json=raw_static,
            github_org=os.environ.get("GITHUB_ORG") or None,
            github_client_id=os.environ.get("GITHUB_CLIENT_ID") or None,
            github_client_secret=os.environ.get("GITHUB_CLIENT_SECRET") or None,
            github_redirect_uri=os.environ.get("GITHUB_REDIRECT_URI") or None,
            public_url=raw_public,
            github_api_base=os.environ.get("GITHUB_API_BASE", "https://api.github.com"),
            github_oauth_base=os.environ.get("GITHUB_OAUTH_BASE", "https://github.com"),
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        )


class BearerAuthMiddleware:
    """ASGI middleware enforcing Bearer authentication on MCP routes and binding ContextVar."""

    def __init__(self, app: ASGIApp, authenticator: TokenAuthenticator) -> None:
        self.app = app
        self.authenticator = authenticator

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in _PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        token = _extract_bearer_from_scope(scope)
        principal = self.authenticator.authenticate_bearer(token) if token else None
        if principal is None:
            resp = JSONResponse(
                {"error": "unauthorized", "detail": "Valid Bearer token required."},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        ctx_token = set_current_principal(principal)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_current_principal(ctx_token)


def _extract_bearer_from_scope(scope: Scope) -> str | None:
    for name, value in scope.get("headers", ()):
        if name.lower() == b"authorization":
            decoded = value.decode("latin-1").strip()
            if len(decoded) > 7 and decoded[:7].lower() == "bearer ":
                token = decoded[7:].strip()
                return token or None
            return None
    return None


def _has_explicit_port(host_entry: str) -> bool:
    if host_entry.startswith("["):
        if "]:" in host_entry:
            port_part = host_entry.rsplit("]:", 1)[1]
            return port_part == "*" or port_part.isdigit()
        return False
    if ":" in host_entry:
        port_part = host_entry.rsplit(":", 1)[1]
        return port_part == "*" or port_part.isdigit()
    return False


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _build_transport_security(
    allowed_hosts: tuple[str, ...],
    allowed_origins: tuple[str, ...] = (),
) -> TransportSecuritySettings:
    if not allowed_hosts:
        # Reverse proxies (Caddy / Traefik) terminate TLS and forward external Host headers.
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)

    expanded_hosts: list[str] = []
    for host in allowed_hosts:
        expanded_hosts.append(host)
        if not _has_explicit_port(host):
            expanded_hosts.append(f"{host}:*")

    if allowed_origins:
        resolved_origins = _dedupe_preserve_order(list(allowed_origins))
    else:
        derived: list[str] = []
        for host in allowed_hosts:
            if host.endswith(":*"):
                bare = host[:-2]
                derived.extend(
                    [f"https://{bare}", f"https://{bare}:*", f"http://{bare}", f"http://{bare}:*"]
                )
            elif _has_explicit_port(host):
                derived.extend([f"https://{host}", f"http://{host}"])
            else:
                derived.extend(
                    [f"https://{host}", f"https://{host}:*", f"http://{host}", f"http://{host}:*"]
                )
        resolved_origins = _dedupe_preserve_order(derived)

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_dedupe_preserve_order(expanded_hosts),
        allowed_origins=resolved_origins,
    )


def _is_https_request(request: Request, config: GatewayConfig) -> bool:
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return (
        request.url.scheme == "https"
        or forwarded_proto == "https"
        or bool(config.public_url and config.public_url.lower().startswith("https://"))
    )


def _resolve_redirect_uri(request: Request, config: GatewayConfig) -> str:
    if config.github_redirect_uri:
        return config.github_redirect_uri
    if config.public_url:
        return f"{config.public_url.rstrip('/')}/oauth/github/callback"
    return str(request.url_for("oauth_github_callback"))


def create_mcp_server(
    *,
    db_dir: Path | str,
    audit_log: Path | str | None = None,
    default_principal: AuthPrincipal | None = None,
) -> MCPServer:
    """Create and configure the read-only MCPServer with tools and brain://index resource."""
    resolved_db_dir = Path(db_dir)
    logger = AuditLogger(resolve_audit_log_path(resolved_db_dir, audit_log))
    read_only_annotations = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )

    mcp = MCPServer(
        "company-brain-for-asso",
        version=get_gateway_version(),
        instructions=(
            "Serveur MCP en lecture seule multi-niveaux. "
            "Consultez brain://index, puis chercher(), contexte(), chronologie(), et lire()."
        ),
    )

    def _active_principal() -> AuthPrincipal:
        if default_principal is not None:
            return default_principal
        return require_current_principal()

    @mcp.resource(
        "brain://index",
        name="index",
        title="Index des connaissances",
        description="Index synthétique des entités accessibles selon le niveau de l'utilisateur.",
        mime_type="text/markdown",
    )
    async def read_index_resource() -> str:
        principal = _active_principal()
        try:
            content = await anyio.to_thread.run_sync(get_index, resolved_db_dir, principal.level)
        except Exception:
            logger.log_access(
                user=principal.user,
                level=principal.level,
                action="index",
                target="brain://index",
                status="error",
            )
            raise
        logger.log_access(
            user=principal.user,
            level=principal.level,
            action="index",
            target="brain://index",
            status="ok",
        )
        return content

    @mcp.tool(
        name="chercher",
        description=(
            "Recherche plein texte (FTS5) multi-niveaux dans les fiches autorisées. "
            "Renvoie des résumés d'une ligne dédupliqués par entité."
        ),
        annotations=read_only_annotations,
    )
    async def tool_chercher(
        requete: str,
        types: list[str] | None = None,
        depuis: str | None = None,
        limite: int = 20,
    ) -> dict[str, Any]:
        principal = _active_principal()
        target_label = requete.strip() or "(filtered)"
        try:
            result = await anyio.to_thread.run_sync(
                chercher,
                resolved_db_dir,
                principal.level,
                requete,
                types,
                depuis,
                limite,
            )
        except Exception:
            logger.log_access(
                user=principal.user,
                level=principal.level,
                action="chercher",
                target=target_label,
                status="error",
            )
            raise
        logger.log_access(
            user=principal.user,
            level=principal.level,
            action="chercher",
            target=target_label,
            status="ok" if result.get("total", 0) > 0 else "not_found",
        )
        return result

    @mcp.tool(
        name="contexte",
        description=(
            "Renvoie la fiche fusionnée d'une entité, ses tâches liées et ses voisins visibles "
            "dans le graphe (profondeur 1..2), sous contrainte de budget de tokens."
        ),
        annotations=read_only_annotations,
    )
    async def tool_contexte(
        entite: str,
        profondeur: int = 1,
        budget: int = 1500,
    ) -> dict[str, Any]:
        principal = _active_principal()
        try:
            result = await anyio.to_thread.run_sync(
                contexte,
                resolved_db_dir,
                principal.level,
                entite,
                profondeur,
                budget,
            )
        except Exception:
            logger.log_access(
                user=principal.user,
                level=principal.level,
                action="contexte",
                target=entite,
                status="error",
            )
            raise
        logger.log_access(
            user=principal.user,
            level=principal.level,
            action="contexte",
            target=entite,
            status="not_found" if result.get("statut") == "not_found" else "ok",
        )
        return result

    @mcp.tool(
        name="chronologie",
        description=(
            "Renvoie la chronologie ordonnée des décisions, réunions, événements, "
            "contributions, notes et tâches liés à une entité."
        ),
        annotations=read_only_annotations,
    )
    async def tool_chronologie(
        cible: str,
        depuis: str | None = None,
    ) -> dict[str, Any]:
        principal = _active_principal()
        try:
            result = await anyio.to_thread.run_sync(
                chronologie,
                resolved_db_dir,
                principal.level,
                cible,
                depuis,
            )
        except Exception:
            logger.log_access(
                user=principal.user,
                level=principal.level,
                action="chronologie",
                target=cible,
                status="error",
            )
            raise
        logger.log_access(
            user=principal.user,
            level=principal.level,
            action="chronologie",
            target=cible,
            status="not_found" if result.get("statut") == "not_found" else "ok",
        )
        return result

    @mcp.tool(
        name="lire",
        description="Renvoie le contenu Markdown complet (raw_md) des facettes autorisées d'une entité.",
        annotations=read_only_annotations,
    )
    async def tool_lire(id: str) -> dict[str, Any]:
        principal = _active_principal()
        try:
            result = await anyio.to_thread.run_sync(lire, resolved_db_dir, principal.level, id)
        except Exception:
            logger.log_access(
                user=principal.user,
                level=principal.level,
                action="lire",
                target=id,
                status="error",
            )
            raise
        logger.log_access(
            user=principal.user,
            level=principal.level,
            action="lire",
            target=id,
            status="not_found" if result.get("statut") == "not_found" else "ok",
        )
        return result

    return mcp


def create_http_app(config: GatewayConfig) -> Starlette:
    """Create the Starlette ASGI app exposing /healthz, /oauth/*, and auth-guarded /mcp."""
    if config.auth_mode == "github":
        if config.static_tokens_json and config.static_tokens_json.strip():
            raise ValueError(
                "AUTH_MODE=github cannot be enabled while BRAIN_STATIC_TOKENS_JSON is non-empty."
            )
        static_tokens = ()
        jwt_secret: str | None = validate_jwt_secret(config.jwt_secret, required=False) or None
    elif config.auth_mode == "static":
        static_tokens = load_static_tokens(config.static_tokens_json)
        jwt_secret = None
    else:
        static_tokens = load_static_tokens(config.static_tokens_json)
        jwt_secret = validate_jwt_secret(config.jwt_secret, required=False) or None

    authenticator = TokenAuthenticator(
        jwt_secret=jwt_secret,
        static_tokens=static_tokens,
    )
    mcp = create_mcp_server(db_dir=config.db_dir, audit_log=config.audit_log)
    version = get_gateway_version()

    @mcp.custom_route("/healthz", methods=["GET"], name="healthz")
    async def healthz(request: Request) -> Response:
        return JSONResponse({"status": "ok", "version": version})

    @mcp.custom_route("/oauth/github/login", methods=["GET"], name="oauth_github_login")
    async def oauth_github_login(request: Request) -> Response:
        if config.auth_mode == "static":
            return JSONResponse(
                {
                    "error": "oauth_disabled",
                    "detail": "OAuth endpoints are disabled when AUTH_MODE=static.",
                },
                status_code=503,
            )
        if not config.github_client_id or not jwt_secret:
            return JSONResponse(
                {
                    "error": "oauth_not_configured",
                    "detail": "GITHUB_CLIENT_ID and BRAIN_JWT_SECRET are required.",
                },
                status_code=503,
            )
        state, nonce = create_oauth_state(secret=jwt_secret)
        redirect_uri = _resolve_redirect_uri(request, config)
        params = urlencode(
            {
                "client_id": config.github_client_id,
                "redirect_uri": redirect_uri,
                "scope": "read:org",
                "state": state,
            }
        )
        authorize_url = f"{config.github_oauth_base.rstrip('/')}/login/oauth/authorize?{params}"
        response = RedirectResponse(url=authorize_url, status_code=302)
        response.set_cookie(
            key=_OAUTH_NONCE_COOKIE,
            value=nonce,
            max_age=600,
            path="/oauth",
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request, config),
        )
        return response

    @mcp.custom_route("/oauth/github/callback", methods=["GET"], name="oauth_github_callback")
    async def oauth_github_callback(request: Request) -> Response:
        is_secure = _is_https_request(request, config)

        def _finish(resp: Response) -> Response:
            resp.delete_cookie(
                key=_OAUTH_NONCE_COOKIE,
                path="/oauth",
                httponly=True,
                samesite="lax",
                secure=is_secure,
            )
            return resp

        if config.auth_mode == "static":
            return _finish(
                JSONResponse(
                    {
                        "error": "oauth_disabled",
                        "detail": "OAuth endpoints are disabled when AUTH_MODE=static.",
                    },
                    status_code=503,
                )
            )
        if (
            not config.github_client_id
            or not config.github_client_secret
            or not config.github_org
            or not jwt_secret
        ):
            return _finish(
                JSONResponse(
                    {
                        "error": "oauth_not_configured",
                        "detail": "GitHub OAuth configuration and BRAIN_JWT_SECRET are required.",
                    },
                    status_code=503,
                )
            )

        code = request.query_params.get("code", "")
        state = request.query_params.get("state", "")
        cookie_nonce = request.cookies.get(_OAUTH_NONCE_COOKIE, "")
        if (
            not code
            or not state
            or not cookie_nonce
            or not verify_oauth_state(state, secret=jwt_secret, expected_nonce=cookie_nonce)
        ):
            return _finish(
                JSONResponse(
                    {
                        "error": "invalid_request",
                        "detail": "Invalid or expired OAuth state/code or missing CSRF cookie.",
                    },
                    status_code=400,
                )
            )

        redirect_uri = _resolve_redirect_uri(request, config)
        try:
            gh_token = await exchange_github_oauth_code(
                code,
                client_id=config.github_client_id,
                client_secret=config.github_client_secret,
                redirect_uri=redirect_uri,
                oauth_base=config.github_oauth_base,
                transport=config.github_transport,
            )
            username, level = await verify_github_access_token(
                gh_token,
                github_org=config.github_org,
                api_base=config.github_api_base,
                transport=config.github_transport,
            )
            jwt_token, expires_at = issue_session_token(
                username,
                level,
                secret=jwt_secret,
                ttl_seconds=JWT_TTL_SECONDS,
            )
        except AuthError as exc:
            return _finish(
                JSONResponse(
                    {"error": exc.error_code, "detail": exc.message},
                    status_code=exc.status_code,
                )
            )

        return _finish(
            JSONResponse(
                {
                    "access_token": jwt_token,
                    "token_type": "Bearer",
                    "expires_in": JWT_TTL_SECONDS,
                    "expires_at": expires_at,
                    "user": username,
                    "level": level,
                }
            )
        )

    @mcp.custom_route("/oauth/token", methods=["POST"], name="oauth_token")
    async def oauth_token_exchange(request: Request) -> Response:
        if config.auth_mode == "static":
            return JSONResponse(
                {
                    "error": "oauth_disabled",
                    "detail": "OAuth endpoints are disabled when AUTH_MODE=static.",
                },
                status_code=503,
            )
        if not config.github_org or not jwt_secret:
            return JSONResponse(
                {
                    "error": "oauth_not_configured",
                    "detail": "GITHUB_ORG and BRAIN_JWT_SECRET are required.",
                },
                status_code=503,
            )

        github_token = await _extract_github_token_from_request(request)
        if not github_token:
            return JSONResponse(
                {"error": "invalid_request", "detail": "github_token is required."},
                status_code=400,
            )

        try:
            username, level = await verify_github_access_token(
                github_token,
                github_org=config.github_org,
                api_base=config.github_api_base,
                transport=config.github_transport,
            )
            jwt_token, expires_at = issue_session_token(
                username,
                level,
                secret=jwt_secret,
                ttl_seconds=JWT_TTL_SECONDS,
            )
        except AuthError as exc:
            return JSONResponse(
                {"error": exc.error_code, "detail": exc.message},
                status_code=exc.status_code,
            )

        return JSONResponse(
            {
                "access_token": jwt_token,
                "token_type": "Bearer",
                "expires_in": JWT_TTL_SECONDS,
                "expires_at": expires_at,
                "user": username,
                "level": level,
            }
        )

    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=_build_transport_security(config.allowed_hosts, config.allowed_origins),
    )
    app.add_middleware(BearerAuthMiddleware, authenticator=authenticator)
    return app


async def _extract_github_token_from_request(request: Request) -> str | None:
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            body = None
        if isinstance(body, dict):
            for key in ("github_token", "access_token", "token", "subject_token"):
                val = body.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    elif "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        try:
            form = await request.form()
        except (HTTPException, MultiPartException, ValueError):
            form = None
        if form is not None:
            for key in ("github_token", "access_token", "token", "subject_token"):
                val = form.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()

    auth_header = request.headers.get("authorization", "")
    if len(auth_header) > 7 and auth_header[:7].lower() == "bearer ":
        tok = auth_header[7:].strip()
        if tok:
            return tok
    return None
