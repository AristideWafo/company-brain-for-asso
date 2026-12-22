"""MCP server (tools & brain://index resource) and Starlette HTTP/OAuth ASGI app."""

from __future__ import annotations

import html
import json
import logging
import os
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, urlencode

import anyio
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from contacts.magic_link import MagicLinkError, MagicLinkManager
from contacts.store import ContactsVault
from digest.mailer import Mailer, MailerError, SMTPConfig
from gateway.audit import AuditLogger, AuditStatus, resolve_audit_log_path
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
from proposer.backends import (
    DEFAULT_REPO_NAMES,
    GitHubPRBackend,
    LocalGitPRBackend,
    PRStagingBackend,
)
from proposer.service import ProposalService
from staging_ai.splitter import FactSplitter, PIIBlockedError, get_llm_provider_from_env

logger = logging.getLogger(__name__)

_OAUTH_NONCE_COOKIE = "brain_oauth_nonce"
VALID_AUTH_MODES: frozenset[str] = frozenset({"github", "static", "hybrid"})
VALID_PROPOSER_BACKENDS: frozenset[str] = frozenset({"local_git", "github"})
_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})

_PUBLIC_PATHS: frozenset[str] = frozenset(
    {
        "/healthz",
        "/oauth/github/login",
        "/oauth/github/callback",
        "/oauth/token",
        "/oauth/magic-link/request",
        "/oauth/magic-link/verify",
    }
)


def _default_repo_names() -> dict[int, str]:
    return dict(DEFAULT_REPO_NAMES)


def _default_validator_emails() -> dict[int, list[str]]:
    return {1: [], 2: [], 3: []}


def _parse_optional_bool_env(name: str) -> bool | None:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return None
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid boolean value for {name}: expected true/false.")


def _parse_csv_env(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _parse_positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid integer value for {name}: {raw!r}.") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value}.")
    return value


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
    proposer_backend: str = "local_git"
    staging_dir: Path | None = None
    enable_proposer: bool | None = None
    github_write_token: str = ""
    repo_names: dict[int, str] = field(default_factory=_default_repo_names)
    validator_emails: dict[int, list[str]] = field(default_factory=_default_validator_emails)
    contacts_db_path: Path | None = None
    contacts_master_key: str = ""
    magic_link_ttl_seconds: int = 900
    allowed_email_domains: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        normalized_mode = self.auth_mode.strip().lower() if isinstance(self.auth_mode, str) else ""
        if normalized_mode not in VALID_AUTH_MODES:
            raise ValueError(
                f"Invalid AUTH_MODE {self.auth_mode!r}; expected one of: github, static, hybrid."
            )
        object.__setattr__(self, "auth_mode", normalized_mode)

        normalized_backend = (
            self.proposer_backend.strip().lower() if isinstance(self.proposer_backend, str) else ""
        )
        if normalized_backend not in VALID_PROPOSER_BACKENDS:
            raise ValueError(
                f"Invalid PROPOSER_BACKEND {self.proposer_backend!r}; "
                "expected 'local_git' or 'github'."
            )
        object.__setattr__(self, "proposer_backend", normalized_backend)

        if (
            isinstance(self.magic_link_ttl_seconds, bool)
            or not isinstance(self.magic_link_ttl_seconds, int)
            or self.magic_link_ttl_seconds <= 0
        ):
            raise ValueError(
                f"magic_link_ttl_seconds must be a positive integer, "
                f"got {self.magic_link_ttl_seconds!r}."
            )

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
        raw_staging = os.environ.get("BRAIN_STAGING_DIR", "").strip()
        raw_contacts_db = os.environ.get("BRAIN_CONTACTS_DB", "").strip()
        raw_write_token = (
            os.environ.get("GITHUB_WRITE_TOKEN", "") or os.environ.get("GITHUB_TOKEN", "")
        ).strip()
        repo_names = {
            lvl: os.environ.get(f"REPO_N{lvl}_NAME", "").strip() or DEFAULT_REPO_NAMES[lvl]
            for lvl in (1, 2, 3)
        }
        validator_emails = {
            lvl: _parse_csv_env(f"VALIDATOR_EMAILS_N{lvl}") for lvl in (1, 2, 3)
        }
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
            proposer_backend=os.environ.get("PROPOSER_BACKEND", "local_git").strip().lower()
            or "local_git",
            staging_dir=Path(raw_staging) if raw_staging else None,
            enable_proposer=_parse_optional_bool_env("ENABLE_PROPOSER"),
            github_write_token=raw_write_token,
            repo_names=repo_names,
            validator_emails=validator_emails,
            contacts_db_path=Path(raw_contacts_db) if raw_contacts_db else None,
            contacts_master_key=os.environ.get("BRAIN_CONTACTS_MASTER_KEY", ""),
            magic_link_ttl_seconds=_parse_positive_int_env("MAGIC_LINK_TTL_SECONDS", 900),
            allowed_email_domains=tuple(_parse_csv_env("BRAIN_ALLOWED_EMAIL_DOMAINS")),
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


def _resolve_public_base_url(request: Request, config: GatewayConfig) -> str:
    if config.public_url:
        return config.public_url.rstrip("/")
    return str(request.base_url).rstrip("/")


def _build_proposer_backend(config: GatewayConfig) -> PRStagingBackend | None:
    should_enable = (
        config.enable_proposer
        if config.enable_proposer is not None
        else (config.staging_dir is not None or config.proposer_backend == "github")
    )
    if not should_enable:
        return None
    if config.proposer_backend == "github":
        token = config.github_write_token.strip()
        org = (config.github_org or "").strip()
        if not token or not org:
            raise ValueError(
                "PROPOSER_BACKEND=github requires GITHUB_WRITE_TOKEN (or GITHUB_TOKEN) "
                "and GITHUB_ORG."
            )
        return GitHubPRBackend(
            token=token,
            org_or_owner=org,
            repo_names=config.repo_names,
            api_base_url=config.github_api_base,
        )
    staging_root = (
        config.staging_dir if config.staging_dir is not None else config.db_dir.parent / "staging"
    )
    return LocalGitPRBackend(staging_root=staging_root, repo_names=config.repo_names)


def _run_propose_sync(
    *,
    service: ProposalService,
    entity_type: str,
    contenu: str,
    author: str,
    author_level: int,
    allowed_email_domains: tuple[str, ...] = (),
) -> dict[str, Any]:
    splitter = FactSplitter(
        llm_provider=get_llm_provider_from_env(),
        allowed_email_domains=allowed_email_domains,
    )
    return service.propose(
        entity_type,
        contenu,
        author,
        author_level,
        splitter_fn=splitter.split,
    )


def _build_magic_link_confirm_html(raw_token: str) -> str:
    escaped_token = html.escape(raw_token, quote=True)
    return (
        "<!doctype html>"
        '<html lang="fr"><head><meta charset="utf-8">'
        "<title>Company Brain — Confirmation de connexion</title></head>"
        "<body>"
        "<h1>Confirmation de connexion (Niveau 1)</h1>"
        "<p>Cliquez ci-dessous pour valider votre lien de connexion à usage unique.</p>"
        '<form method="POST" action="/oauth/magic-link/verify">'
        f'<input type="hidden" name="token" value="{escaped_token}">'
        '<button type="submit">Confirmer la connexion (Niveau 1)</button>'
        "</form>"
        "</body></html>"
    )


def _build_magic_link_email(verify_url: str, ttl_seconds: int) -> tuple[str, str, str]:
    ttl_minutes = max(1, round(ttl_seconds / 60))
    subject = "[Company Brain] Lien de connexion (Niveau 1)"
    text_body = (
        "Voici votre lien de connexion à usage unique pour Company Brain.\n\n"
        f"{verify_url}\n\n"
        f"Ce lien expire dans {ttl_minutes} minute(s) et ouvre une session "
        "strictement plafonnée au niveau 1 (Membres).\n"
        "Si vous n'êtes pas à l'origine de cette demande, ignorez cet e-mail.\n"
    )
    escaped_url = html.escape(verify_url, quote=True)
    html_body = (
        "<html><body>"
        "<p>Voici votre lien de connexion à usage unique pour <strong>Company Brain</strong>.</p>"
        f'<p><a href="{escaped_url}">Se connecter à Company Brain</a></p>'
        f"<p>Ce lien expire dans {ttl_minutes} minute(s) et ouvre une session "
        "strictement plafonnée au <strong>niveau 1 (Membres)</strong>.</p>"
        "<p><em>Si vous n'êtes pas à l'origine de cette demande, ignorez cet e-mail.</em></p>"
        "</body></html>"
    )
    return subject, text_body, html_body


def _issue_magic_link_sync(
    *,
    db_path: Path,
    master_key: str,
    ttl_seconds: int,
    email: str,
) -> tuple[str, str] | None:
    vault = ContactsVault(db_path, master_key)
    try:
        manager = MagicLinkManager(vault, ttl_seconds=ttl_seconds)
        try:
            issued = manager.issue_for_email(email)
        except ValueError:
            return None
        if issued is None:
            return None
        raw_token, contact = issued
        return raw_token, (contact.email or email)
    finally:
        vault.close()


def _consume_magic_link_sync(
    *,
    db_path: Path,
    master_key: str,
    ttl_seconds: int,
    raw_token: str,
) -> str:
    vault = ContactsVault(db_path, master_key)
    try:
        manager = MagicLinkManager(vault, ttl_seconds=ttl_seconds)
        contact = manager.consume(raw_token)
        return contact.person_id
    finally:
        vault.close()


def create_mcp_server(
    *,
    db_dir: Path | str,
    audit_log: Path | str | None = None,
    default_principal: AuthPrincipal | None = None,
    audit_logger: AuditLogger | None = None,
    proposer_backend: PRStagingBackend | None = None,
    validator_emails: dict[int, list[str]] | None = None,
    proposer_service: ProposalService | None = None,
    allowed_email_domains: tuple[str, ...] = (),
) -> MCPServer:
    """Create and configure the multi-level MCPServer with tools and brain://index resource."""
    resolved_db_dir = Path(db_dir)
    logger_audit = (
        audit_logger
        if audit_logger is not None
        else AuditLogger(resolve_audit_log_path(resolved_db_dir, audit_log))
    )
    read_only_annotations = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
    write_proposal_annotations = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
    proposer_enabled = proposer_service is not None or proposer_backend is not None
    instructions = (
        "Serveur MCP multi-niveaux. "
        "Consultez brain://index, puis chercher(), contexte(), chronologie(), lire()"
        + (", et proposer()." if proposer_enabled else ".")
    )

    mcp = MCPServer(
        "company-brain-for-asso",
        version=get_gateway_version(),
        instructions=instructions,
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
            logger_audit.log_access(
                user=principal.user,
                level=principal.level,
                action="index",
                target="brain://index",
                status="error",
            )
            raise
        logger_audit.log_access(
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
            "Recherche hybride (FTS5 + similarité vectorielle RRF) multi-niveaux dans les fiches "
            "autorisées. Renvoie des résumés d'une ligne dédupliqués par entité."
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
            logger_audit.log_access(
                user=principal.user,
                level=principal.level,
                action="chercher",
                target=target_label,
                status="error",
            )
            raise
        logger_audit.log_access(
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
            logger_audit.log_access(
                user=principal.user,
                level=principal.level,
                action="contexte",
                target=entite,
                status="error",
            )
            raise
        logger_audit.log_access(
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
            logger_audit.log_access(
                user=principal.user,
                level=principal.level,
                action="chronologie",
                target=cible,
                status="error",
            )
            raise
        logger_audit.log_access(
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
            logger_audit.log_access(
                user=principal.user,
                level=principal.level,
                action="lire",
                target=id,
                status="error",
            )
            raise
        logger_audit.log_access(
            user=principal.user,
            level=principal.level,
            action="lire",
            target=id,
            status="not_found" if result.get("statut") == "not_found" else "ok",
        )
        return result

    if proposer_enabled:

        @mcp.tool(
            name="proposer",
            description=(
                "Propose une nouvelle fiche (YAML structuré) ou un texte brut ('auto') "
                "découpé automatiquement via FactSplitter, validé (schéma + RGPD + anti-fuite) "
                "et ouvert sous forme de PR isolée par niveau sans écriture directe."
            ),
            annotations=write_proposal_annotations,
        )
        async def tool_proposer(type: str, contenu: str) -> str:
            principal = _active_principal()
            target_label = type.strip() or "auto"
            try:
                if proposer_service is not None:
                    service = proposer_service
                else:
                    assert proposer_backend is not None
                    service = ProposalService(
                        backend=proposer_backend,
                        mailer=Mailer(SMTPConfig.from_env()),
                        validator_emails_by_level=validator_emails,
                        known_entities_db_dir=resolved_db_dir,
                        allowed_email_domains=allowed_email_domains,
                    )
                result = await anyio.to_thread.run_sync(
                    lambda: _run_propose_sync(
                        service=service,
                        entity_type=type,
                        contenu=contenu,
                        author=principal.user,
                        author_level=principal.level,
                        allowed_email_domains=allowed_email_domains,
                    )
                )
            except (
                PIIBlockedError,
                ValueError,
                TypeError,
                PermissionError,
                FileNotFoundError,
                RuntimeError,
            ) as exc:
                logger_audit.log_access(
                    user=principal.user,
                    level=principal.level,
                    action="proposer",
                    target=target_label,
                    status=cast(AuditStatus, "rejected"),
                )
                return json.dumps(
                    {"statut": "rejete", "erreur": str(exc)},
                    ensure_ascii=False,
                )

            if not result.get("accepted"):
                error_messages = [
                    str(err.get("message") or err) for err in result.get("errors", [])
                ]
                error_summary = "; ".join(error_messages) or "Proposition rejetée."
                logger_audit.log_access(
                    user=principal.user,
                    level=principal.level,
                    action="proposer",
                    target=target_label,
                    status=cast(AuditStatus, "rejected"),
                )
                return json.dumps(
                    {"statut": "rejete", "erreur": error_summary, **result},
                    ensure_ascii=False,
                )

            logger_audit.log_access(
                user=principal.user,
                level=principal.level,
                action="proposer",
                target=target_label,
                status="ok",
            )
            return json.dumps(
                {"statut": "propose", **result},
                ensure_ascii=False,
            )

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
    audit_logger = AuditLogger(resolve_audit_log_path(config.db_dir, config.audit_log))
    proposer_backend = _build_proposer_backend(config)
    mcp = create_mcp_server(
        db_dir=config.db_dir,
        audit_log=config.audit_log,
        audit_logger=audit_logger,
        proposer_backend=proposer_backend,
        validator_emails=config.validator_emails,
        allowed_email_domains=config.allowed_email_domains,
    )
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

    @mcp.custom_route(
        "/oauth/magic-link/request",
        methods=["POST"],
        name="oauth_magic_link_request",
    )
    async def oauth_magic_link_request(request: Request) -> Response:
        if (
            config.auth_mode == "static"
            or config.contacts_db_path is None
            or not config.contacts_master_key
            or not jwt_secret
        ):
            return JSONResponse(
                {"error": "Magic link authentication is not configured"},
                status_code=503,
            )

        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return JSONResponse(
                {"error": "invalid_request", "detail": "Request body must be valid JSON."},
                status_code=400,
            )
        if not isinstance(body, dict):
            return JSONResponse(
                {"error": "invalid_request", "detail": "Request body must be a JSON object."},
                status_code=400,
            )
        raw_email = body.get("email")
        if not isinstance(raw_email, str) or not raw_email.strip():
            return JSONResponse(
                {"error": "invalid_request", "detail": "email is required."},
                status_code=400,
            )

        try:
            issued = await anyio.to_thread.run_sync(
                lambda: _issue_magic_link_sync(
                    db_path=config.contacts_db_path,  # type: ignore[arg-type]
                    master_key=config.contacts_master_key,
                    ttl_seconds=config.magic_link_ttl_seconds,
                    email=raw_email.strip(),
                )
            )
        except (ValueError, FileNotFoundError):
            logger.warning("Magic link contacts vault is misconfigured.")
            return JSONResponse(
                {"error": "Magic link authentication is misconfigured"},
                status_code=503,
            )
        if issued is not None:
            raw_token, recipient = issued
            base_url = _resolve_public_base_url(request, config)
            verify_url = f"{base_url}/oauth/magic-link/verify?token={quote(raw_token, safe='')}"
            subject, text_body, html_body = _build_magic_link_email(
                verify_url,
                config.magic_link_ttl_seconds,
            )
            mailer = Mailer(SMTPConfig.from_env())
            try:
                await anyio.to_thread.run_sync(
                    lambda: mailer.send_email(
                        [recipient],
                        subject,
                        text_body,
                        html_body=html_body,
                    )
                )
            except MailerError:
                # Keep HTTP 202 uniform to avoid leaking whether the email exists.
                logger.warning("Failed to deliver magic-link email via SMTP.")

        return JSONResponse(
            {
                "status": "accepted",
                "message": "If this address is registered, a login link has been sent.",
            },
            status_code=202,
        )

    @mcp.custom_route(
        "/oauth/magic-link/verify",
        methods=["GET", "POST"],
        name="oauth_magic_link_verify",
    )
    async def oauth_magic_link_verify(request: Request) -> Response:
        if (
            config.auth_mode == "static"
            or config.contacts_db_path is None
            or not config.contacts_master_key
            or not jwt_secret
        ):
            return JSONResponse(
                {"error": "Magic link authentication is not configured"},
                status_code=503,
            )

        if request.method == "POST":
            content_type = request.headers.get("content-type", "").lower()
            if (
                "application/x-www-form-urlencoded" in content_type
                or "multipart/form-data" in content_type
            ):
                try:
                    form = await request.form()
                except (HTTPException, MultiPartException, ValueError):
                    return JSONResponse(
                        {"error": "invalid_request", "detail": "Request form body is invalid."},
                        status_code=400,
                    )
                token_val = form.get("token")
                raw_token = token_val.strip() if isinstance(token_val, str) else ""
            else:
                try:
                    body = await request.json()
                except (ValueError, UnicodeDecodeError):
                    return JSONResponse(
                        {"error": "invalid_request", "detail": "Request body must be valid JSON."},
                        status_code=400,
                    )
                token_val = body.get("token") if isinstance(body, dict) else None
                raw_token = token_val.strip() if isinstance(token_val, str) else ""
        else:
            raw_token = request.query_params.get("token", "").strip()
            accept_header = request.headers.get("accept", "").lower()
            if raw_token and "text/html" in accept_header and request.query_params.get("consume") != "1":
                # Guard single-use tokens against email link prefetchers (SafeLinks / Proofpoint).
                return HTMLResponse(
                    _build_magic_link_confirm_html(raw_token),
                    status_code=200,
                    headers={
                        "Cache-Control": "no-store",
                        "Pragma": "no-cache",
                        "Referrer-Policy": "no-referrer",
                        "X-Content-Type-Options": "nosniff",
                    },
                )

        if not raw_token:
            return JSONResponse(
                {
                    "error": "invalid_token",
                    "detail": "Invalid, expired, or already used magic link",
                },
                status_code=401,
            )

        try:
            person_id = await anyio.to_thread.run_sync(
                lambda: _consume_magic_link_sync(
                    db_path=config.contacts_db_path,  # type: ignore[arg-type]
                    master_key=config.contacts_master_key,
                    ttl_seconds=config.magic_link_ttl_seconds,
                    raw_token=raw_token,
                )
            )
        except (ValueError, FileNotFoundError):
            logger.warning("Magic link contacts vault is misconfigured.")
            return JSONResponse(
                {"error": "Magic link authentication is misconfigured"},
                status_code=503,
            )
        except MagicLinkError as exc:
            return JSONResponse(
                {"error": "invalid_token", "detail": str(exc)},
                status_code=401,
            )

        # ADR 0002: magic-link email login is strictly capped at Level 1 (even for N2/N3 contacts).
        issued_level = 1
        jwt_token, expires_at = issue_session_token(
            person_id,
            issued_level,
            secret=jwt_secret,
            ttl_seconds=JWT_TTL_SECONDS,
        )
        audit_logger.log_access(
            user=person_id,
            level=issued_level,
            action="magic_link_login",
            target="magic_link",
            status="ok",
        )
        return JSONResponse(
            {
                "access_token": jwt_token,
                "token_type": "Bearer",
                "expires_in": JWT_TTL_SECONDS,
                "expires_at": expires_at,
                "user": person_id,
                "level": issued_level,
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
