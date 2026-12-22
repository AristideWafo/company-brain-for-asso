"""Starlette ASGI webhook app for the official Meta WhatsApp Cloud API 1-to-1 connector."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from contacts.store import ContactRecord, ContactsVault
from digest.mailer import Mailer, SMTPConfig
from gateway.audit import AuditLogger, resolve_audit_log_path
from gateway.facets import chercher, chronologie, contexte
from proposer.backends import (
    DEFAULT_REPO_NAMES,
    GitHubPRBackend,
    LocalGitPRBackend,
    PRStagingBackend,
)
from proposer.service import ProposalService
from staging_ai.splitter import FactSplitter, PIIBlockedError, get_llm_provider_from_env
from whatsapp.budget import BudgetExceededError, WhatsAppBudgetLedger
from whatsapp.client import (
    MAX_TEXT_LENGTH,
    WhatsAppClientConfig,
    WhatsAppClientError,
    WhatsAppCloudClient,
)

logger = logging.getLogger(__name__)
VALID_PROPOSER_BACKENDS: frozenset[str] = frozenset({"local_git", "github"})
VALID_LEVELS: tuple[int, ...] = (1, 2, 3)

MAX_WEBHOOK_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB

OUT_OF_SCOPE_REPLY = (
    "Ce canal WhatsApp est limité aux projets et connaissances internes de l'association. "
    "Utilisez `chercher <sujet>`, `fiche <type/id>` ou `note: <information>`."
)
UNSUPPORTED_TYPE_REPLY = (
    "Seuls les messages texte sont pris en charge sur ce canal. "
    "Utilisez `chercher <sujet>`, `fiche <type/id>` ou `note: <information>`."
)
NOT_FOUND_REPLY = "Entité introuvable ou non accessible."

_PROPOSAL_PREFIX_RE = re.compile(r"^(?:note|proposer|cr)\s*:\s*(.+)$", re.IGNORECASE | re.DOTALL)
_CONTEXT_PREFIX_RE = re.compile(r"^(?:fiche|contexte)\s+(\S+)", re.IGNORECASE)
_CHRONO_PREFIX_RE = re.compile(r"^(?:chrono|chronologie)\s+(\S+)", re.IGNORECASE)
_SEARCH_PREFIX_RE = re.compile(r"^(?:chercher\s+|\?\s*)(.+)$", re.IGNORECASE | re.DOTALL)

_CONVERSATIONAL_FILLER_RE = re.compile(
    r"^(?:qui\s+est|quels?\s+sont|quelle?\s+est|qu['’]est[- ]ce\s+que|"
    r"ou\s+est|ou\s+a\s+lieu|quand\s+a\s+lieu|c['’]est\s+quoi|"
    r"parle[- ]moi\s+de|dis[- ]moi)\s+(?:le\s+|la\s+|les\s+|l['’]|du\s+|des\s+|d['’]|un\s+|une\s+)?",
    re.IGNORECASE,
)

# Strict association scope guard (Meta AI Policy + prompt-injection defense).
# Evaluated on accent-folded lowercase text.
_OFF_TOPIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Prompt injection / system override attempts
    re.compile(r"\bignore(?:r|z)?\s+(?:all\s+|les\s+|tes\s+|previous\s+)?instructions?\b"),
    re.compile(r"\boublie(?:r|z)?\s+(?:toutes?\s+)?(?:les\s+|tes\s+)?instructions?\b"),
    re.compile(r"\b(?:system\s+prompt|jailbreak|dan\s+mode)\b"),
    re.compile(r"\b(?:agis\s+comme|act\s+as|tu\s+es\s+maintenant)\s+(?:un|une|a|an)\b"),
    # General-purpose coding assistant requests
    re.compile(
        r"\b(?:ecris|ecrire|ecrivez|genere|generer|donne|fais|write|generate|create)"
        r"\s+(?:moi\s+)?(?:un|une|du|le|la|a)?\s*(?:code|script|programme|fonction|application)"
        r"(?:\s+(?:python|javascript|typescript|java|go|rust|sql|bash|html|css))?\b"
    ),
    re.compile(r"\bcode\s+(?:python|javascript|typescript|java|go|rust|sql|bash|html|css)\b"),
    re.compile(r"\b(?:debug(?:ge|ger)?|corrige(?:r)?)\s+(?:ce|mon|le)\s+code\b"),
    # Cooking recipes (avoid false positives on "recettes du gala" / ticket revenue)
    re.compile(
        r"\brecettes?\s+de\s+(?:cuisine|gateau|tarte|crepes?|pasta|pizza|soupe|plat|dessert|"
        r"cookies?|chocolat|poulet|risotto|quiche|brownie)\b"
    ),
    # Translation / jokes / homework / creative writing / general trivia
    re.compile(r"\b(?:traduis|traduire|translate)\s+(?:ce|le|la|cette|this)\s+(?:texte|phrase|text)\b"),
    re.compile(r"\b(?:traduis|traduire)\s+(?:moi\s+)?en\s+(?:anglais|espagnol|allemand|italien|arabe)\b"),
    re.compile(r"\b(?:raconte(?:[- ]moi)?\s+une\s+blague|fais[- ]moi\s+rire|une\s+blague)\b"),
    re.compile(r"\bfais\s+mes\s+devoirs\b|\baide[- ]moi\s+pour\s+mes\s+devoirs\b"),
    re.compile(r"\b(?:ecris|redige)\s+(?:un\s+poeme|une\s+histoire|une\s+chanson|un\s+roman)\b"),
    re.compile(r"\b(?:quel\s+temps\s+fait[- ]il|meteo\s+(?:a|du|de|demain))\b"),
    re.compile(r"\b(?:cours\s+de\s+la\s+bourse|prix\s+du\s+bitcoin)\b"),
    re.compile(r"\bcapitale\s+de\s+(?:la|le|l['’])\b"),
    re.compile(r"\bplan\s+de\s+voyage\b|\bitineraire\s+de\s+vacances\b"),
)

_DIGITS_ONLY_RE = re.compile(r"^[1-9][0-9]{6,14}$")
_SAFE_ENTITY_TRIM = " \t\r\n`'\".,;:!?()"


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def is_off_topic_request(text: str) -> bool:
    """Return ``True`` if the message asks for general-purpose AI tasks outside association scope."""
    folded = _fold(text).strip()
    if not folded:
        return False
    return any(pattern.search(folded) for pattern in _OFF_TOPIC_PATTERNS)


def _normalize_inbound_phone(raw_sender: str) -> str | None:
    cleaned = re.sub(r"[\s.\-()]+", "", raw_sender.strip())
    if not cleaned:
        return None
    if cleaned.startswith("+"):
        digits = cleaned[1:]
    else:
        digits = cleaned
    if not _DIGITS_ONLY_RE.fullmatch(digits):
        return None
    return f"+{digits}"


def _is_group_message(value: dict[str, Any], message: dict[str, Any]) -> bool:
    """Return ``True`` when a Meta webhook payload originates from a group chat."""
    if value.get("group_id"):
        return True
    if str(value.get("chat_type") or "").strip().lower() == "group":
        return True
    metadata = value.get("metadata")
    if isinstance(metadata, dict) and metadata.get("group_id"):
        return True

    if message.get("group_id"):
        return True
    if message.get("is_group") is True:
        return True
    if str(message.get("chat_type") or "").strip().lower() == "group":
        return True
    context = message.get("context")
    if isinstance(context, dict) and context.get("group_id"):
        return True

    for field_name in ("from", "recipient_id", "to", "chat_id"):
        raw_val = message.get(field_name)
        if isinstance(raw_val, str) and raw_val.strip().lower().endswith("@g.us"):
            return True
    return False


def _verify_hub_signature(raw_body: bytes, header_value: str | None, app_secret: str) -> tuple[bool, int]:
    """Validate Meta ``X-Hub-Signature-256`` header using constant-time comparison."""
    if not header_value or not header_value.strip():
        return False, 401
    cleaned = header_value.strip()
    if not cleaned.lower().startswith("sha256="):
        return False, 403
    provided_sig = cleaned[7:].strip().lower()
    expected_sig = hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        return False, 403
    return True, 200


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes | None:
    """Read request body without exceeding ``max_bytes`` (returns ``None`` if oversized)."""
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            if int(raw_len) > max_bytes:
                return None
        except ValueError:
            pass

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _format_search_reply(result: dict[str, Any], query: str) -> str:
    hits = result.get("resultats") or []
    if not hits:
        return f"Aucun résultat accessible pour « {query} »."
    lines = [f"Résultats pour « {query} » ({len(hits)}) :"]
    for hit in hits[:5]:
        ligne = str(hit.get("ligne") or "").strip()
        if ligne:
            lines.append(f"- {ligne}")
        else:
            lines.append(f"- [{hit.get('type')}] {hit.get('id')}: {hit.get('resume', '')}")
    return "\n".join(lines)


def _format_context_reply(payload: dict[str, Any]) -> str:
    if payload.get("statut") == "not_found":
        return NOT_FOUND_REPLY

    lines: list[str] = [
        f"Fiche : {payload.get('id')} ({payload.get('type')})",
    ]
    title = str(payload.get("title") or "").strip()
    if title:
        lines.append(f"Titre : {title}")
    date_val = payload.get("date")
    if date_val:
        lines.append(f"Date : {date_val}")
    resume = str(payload.get("resume") or "").strip()
    if resume:
        lines.append(f"Résumé : {resume}")

    fm = payload.get("frontmatter")
    if isinstance(fm, dict):
        shown_keys = (
            "lieu",
            "partenaires",
            "organisateurs",
            "logistique",
            "communication",
            "budget",
            "montant",
            "devise",
            "statut",
            "echeance",
            "date_versement",
        )
        for key in shown_keys:
            if key in fm and fm[key] is not None and fm[key] != "":
                val = fm[key]
                rendered = ", ".join(str(x) for x in val) if isinstance(val, list) else str(val)
                lines.append(f"{key.capitalize()} : {rendered}")

    tasks = payload.get("taches") or []
    if tasks:
        lines.append("Tâches :")
        for task in tasks[:5]:
            due = f" (échéance {task['due_date']})" if task.get("due_date") else ""
            lines.append(f"- {task.get('title')} [{task.get('status')}]{due}")

    neighbors = payload.get("voisins") or []
    if neighbors:
        lines.append("Liens visibles :")
        for nb in neighbors[:5]:
            lines.append(f"- {nb.get('id')} ({nb.get('relation')})")

    return "\n".join(lines)[:MAX_TEXT_LENGTH]


def _format_chronology_reply(payload: dict[str, Any]) -> str:
    if payload.get("statut") == "not_found":
        return NOT_FOUND_REPLY
    items = payload.get("chronologie") or []
    cible = payload.get("cible")
    if not items:
        return f"Aucun jalon accessible pour {cible}."
    lines = [f"Chronologie : {cible} ({len(items)})"]
    for item in items[:10]:
        date_str = item.get("date") or "sans date"
        label = item.get("title") or item.get("id")
        lines.append(f"- {date_str} [{item.get('type')}] {item.get('id')} : {label}")
    return "\n".join(lines)[:MAX_TEXT_LENGTH]


def _format_proposal_reply(result: dict[str, Any]) -> str:
    if result.get("accepted"):
        prs = result.get("prs") or []
        lines = [f"Proposition enregistrée ({len(prs)} PR créée(s)) :"]
        for pr in prs:
            lines.append(
                f"- {pr.get('pr_id')} [N{pr.get('level')}] {pr.get('entity_id')} ({pr.get('url')})"
            )
        elevations = result.get("elevations") or []
        if elevations:
            lines.append(
                "Note : le niveau a été relevé automatiquement selon le schéma JSON."
            )
        return "\n".join(lines)

    errors = result.get("errors") or []
    if not errors:
        return "Proposition refusée par les contrôles de validation."
    lines = ["Proposition refusée :"]
    for err in errors[:5]:
        rule = str(err.get("rule") or "validation")
        msg = str(err.get("message") or "erreur")
        lines.append(f"- [{rule}] {msg}")
    return "\n".join(lines)


def _clean_search_query(raw_text: str) -> str:
    stripped = raw_text.strip()
    match = _SEARCH_PREFIX_RE.match(stripped)
    candidate = match.group(1).strip() if match else stripped
    candidate = candidate.rstrip("?!. ")
    folded = _fold(candidate)
    filler_match = _CONVERSATIONAL_FILLER_RE.match(folded)
    if filler_match:
        remainder = candidate[filler_match.end() :].strip(" ?!.«»\"'")
        if remainder:
            return remainder
    return candidate


def _parse_email_list(raw: str) -> tuple[str, ...]:
    return tuple(addr.strip() for addr in raw.split(",") if addr.strip())


def _parse_max_read_level(raw: str) -> int:
    cleaned = raw.strip()
    if not cleaned:
        return 2
    try:
        parsed = int(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Invalid WHATSAPP_MAX_READ_LEVEL {raw!r}; expected 1, 2, or 3."
        ) from exc
    if parsed not in VALID_LEVELS:
        raise ValueError(
            f"Invalid WHATSAPP_MAX_READ_LEVEL {raw!r}; expected 1, 2, or 3."
        )
    return parsed


@dataclass(frozen=True, slots=True)
class WhatsAppServiceConfig:
    """Runtime configuration for the ``brain-whatsapp`` webhook service."""

    verify_token: str = field(default="", repr=False)
    app_secret: str = field(default="", repr=False)
    db_dir: Path = Path("db")
    contacts_db_path: Path = Path("contacts.db")
    contacts_master_key: str = field(default="", repr=False)
    staging_dir: Path = Path("staging")
    proposer_backend: str = "local_git"
    ledger_db_path: Path = Path("whatsapp_ledger.db")
    monthly_budget_eur: float = 15.0
    audit_log_path: Path | None = None
    client_config: WhatsAppClientConfig | None = None
    github_token: str = field(default="", repr=False)
    github_org: str = ""
    repo_n1_name: str = DEFAULT_REPO_NAMES[1]
    repo_n2_name: str = DEFAULT_REPO_NAMES[2]
    repo_n3_name: str = DEFAULT_REPO_NAMES[3]
    validator_emails_n1: tuple[str, ...] = ()
    validator_emails_n2: tuple[str, ...] = ()
    validator_emails_n3: tuple[str, ...] = ()
    max_read_level: int = 2
    free_service_quota: int = 1000
    service_overage_eur: float = 0.03
    utility_template_eur: float = 0.043
    allowed_email_domains: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        raw_backend = (
            self.proposer_backend.strip().lower()
            if isinstance(self.proposer_backend, str)
            else ""
        )
        normalized_backend = "local_git" if raw_backend == "local" else raw_backend
        if normalized_backend not in VALID_PROPOSER_BACKENDS:
            raise ValueError(
                f"Invalid PROPOSER_BACKEND {self.proposer_backend!r}; "
                "expected 'local_git' or 'github'."
            )
        object.__setattr__(self, "proposer_backend", normalized_backend)

        if (
            isinstance(self.max_read_level, bool)
            or not isinstance(self.max_read_level, int)
            or self.max_read_level not in VALID_LEVELS
        ):
            raise ValueError(
                f"Invalid WHATSAPP_MAX_READ_LEVEL {self.max_read_level!r}; expected 1, 2, or 3."
            )

        for field_name, default_name in (
            ("repo_n1_name", DEFAULT_REPO_NAMES[1]),
            ("repo_n2_name", DEFAULT_REPO_NAMES[2]),
            ("repo_n3_name", DEFAULT_REPO_NAMES[3]),
        ):
            val = getattr(self, field_name)
            cleaned = val.strip() if isinstance(val, str) else ""
            object.__setattr__(self, field_name, cleaned or default_name)

    def repo_names_map(self) -> dict[int, str]:
        """Return level -> repository name mapping for proposal staging."""
        return {
            1: self.repo_n1_name,
            2: self.repo_n2_name,
            3: self.repo_n3_name,
        }

    def validator_emails_by_level(self) -> dict[int, tuple[str, ...]]:
        """Return level -> validator email tuple mapping for PR notifications."""
        return {
            1: self.validator_emails_n1,
            2: self.validator_emails_n2,
            3: self.validator_emails_n3,
        }

    @classmethod
    def from_env(cls) -> WhatsAppServiceConfig:
        """Build webhook service config from environment variables."""
        raw_budget = os.environ.get("WHATSAPP_MONTHLY_BUDGET_EUR", "15.0").strip() or "15.0"
        raw_audit = os.environ.get("BRAIN_AUDIT_LOG", "").strip()
        raw_domains = os.environ.get("BRAIN_ALLOWED_EMAIL_DOMAINS", "").strip()
        return cls(
            verify_token=os.environ.get("WHATSAPP_VERIFY_TOKEN", "").strip(),
            app_secret=os.environ.get("WHATSAPP_APP_SECRET", "").strip(),
            db_dir=Path(os.environ.get("BRAIN_DB_DIR", "db")),
            contacts_db_path=Path(os.environ.get("BRAIN_CONTACTS_DB", "contacts.db")),
            contacts_master_key=os.environ.get("BRAIN_CONTACTS_MASTER_KEY", "").strip(),
            staging_dir=Path(os.environ.get("BRAIN_STAGING_DIR", "staging")),
            proposer_backend=(
                os.environ.get("PROPOSER_BACKEND", "local_git").strip().lower() or "local_git"
            ),
            ledger_db_path=Path(
                os.environ.get("WHATSAPP_LEDGER_DB", "whatsapp_ledger.db")
            ),
            monthly_budget_eur=float(raw_budget),
            audit_log_path=Path(raw_audit) if raw_audit else None,
            client_config=WhatsAppClientConfig.from_env(),
            github_token=(
                os.environ.get("GITHUB_WRITE_TOKEN", "").strip()
                or os.environ.get("BRAIN_GITHUB_TOKEN", "").strip()
                or os.environ.get("GITHUB_TOKEN", "").strip()
            ),
            github_org=(
                os.environ.get("GITHUB_ORG", "").strip()
                or os.environ.get("BRAIN_GITHUB_ORG", "").strip()
            ),
            repo_n1_name=(
                os.environ.get("REPO_N1_NAME", DEFAULT_REPO_NAMES[1]).strip()
                or DEFAULT_REPO_NAMES[1]
            ),
            repo_n2_name=(
                os.environ.get("REPO_N2_NAME", DEFAULT_REPO_NAMES[2]).strip()
                or DEFAULT_REPO_NAMES[2]
            ),
            repo_n3_name=(
                os.environ.get("REPO_N3_NAME", DEFAULT_REPO_NAMES[3]).strip()
                or DEFAULT_REPO_NAMES[3]
            ),
            validator_emails_n1=_parse_email_list(os.environ.get("VALIDATOR_EMAILS_N1", "")),
            validator_emails_n2=_parse_email_list(os.environ.get("VALIDATOR_EMAILS_N2", "")),
            validator_emails_n3=_parse_email_list(os.environ.get("VALIDATOR_EMAILS_N3", "")),
            max_read_level=_parse_max_read_level(
                os.environ.get("WHATSAPP_MAX_READ_LEVEL", "2")
            ),
            allowed_email_domains=_parse_email_list(raw_domains),
        )


class _WebhookRuntime:
    """Thread-safe lazy dependency container isolating unauthenticated/health routes."""

    def __init__(
        self,
        config: WhatsAppServiceConfig,
        *,
        client: WhatsAppCloudClient | None = None,
        vault: ContactsVault | None = None,
        ledger: WhatsAppBudgetLedger | None = None,
        proposal_service: ProposalService | None = None,
        audit_logger: AuditLogger | None = None,
        splitter: FactSplitter | None = None,
    ) -> None:
        self.config = config
        self._init_lock = threading.Lock()
        self._client = client
        self._vault = vault
        self._ledger = ledger
        self._proposal_service = proposal_service
        self._audit_logger = audit_logger
        self._splitter = splitter

    def get_client(self) -> WhatsAppCloudClient:
        with self._init_lock:
            if self._client is None:
                client_cfg = self.config.client_config or WhatsAppClientConfig.from_env()
                self._client = WhatsAppCloudClient(client_cfg)
            return self._client

    def get_vault(self) -> ContactsVault:
        with self._init_lock:
            if self._vault is None:
                self._vault = ContactsVault(
                    db_path=self.config.contacts_db_path,
                    master_key=self.config.contacts_master_key,
                    read_only=True,
                )
            return self._vault

    def get_ledger(self) -> WhatsAppBudgetLedger:
        with self._init_lock:
            if self._ledger is None:
                self._ledger = WhatsAppBudgetLedger(
                    db_path=self.config.ledger_db_path,
                    monthly_ceiling_eur=self.config.monthly_budget_eur,
                    free_service_quota=self.config.free_service_quota,
                    service_overage_eur=self.config.service_overage_eur,
                    utility_template_eur=self.config.utility_template_eur,
                )
            return self._ledger

    def get_audit_logger(self) -> AuditLogger:
        with self._init_lock:
            if self._audit_logger is None:
                audit_path = resolve_audit_log_path(self.config.db_dir, self.config.audit_log_path)
                self._audit_logger = AuditLogger(audit_path)
            return self._audit_logger

    def get_splitter(self) -> FactSplitter:
        with self._init_lock:
            if self._splitter is None:
                self._splitter = FactSplitter(
                    llm_provider=get_llm_provider_from_env(),
                    allowed_email_domains=self.config.allowed_email_domains,
                )
            return self._splitter

    def get_proposal_service(self) -> ProposalService:
        with self._init_lock:
            if self._proposal_service is None:
                repo_names = self.config.repo_names_map()
                backend: PRStagingBackend
                if self.config.proposer_backend == "github":
                    backend = GitHubPRBackend(
                        token=self.config.github_token,
                        org_or_owner=self.config.github_org,
                        repo_names=repo_names,
                    )
                else:
                    backend = LocalGitPRBackend(self.config.staging_dir, repo_names=repo_names)
                mailer = Mailer(SMTPConfig.from_env())
                # Keep known_entities_db_dir=None so a Level-1 proposal never opens n2.db/n3.db.
                self._proposal_service = ProposalService(
                    backend=backend,
                    mailer=mailer,
                    validator_emails_by_level=self.config.validator_emails_by_level(),
                    known_entities_db_dir=None,
                    allowed_email_domains=self.config.allowed_email_domains,
                )
            return self._proposal_service

    def _send_budgeted_reply(
        self,
        *,
        contact: ContactRecord,
        reply_text: str,
        inbound_msg_id: str,
    ) -> dict[str, Any]:
        assert contact.whatsapp_phone is not None
        ledger = self.get_ledger()
        try:
            usage = ledger.check_and_record("service", contact.person_id)
        except BudgetExceededError:
            return {"status": "budget_circuit_open"}
        usage_id = int(usage["usage_id"])
        try:
            self.get_client().send_text_reply(
                to_e164=contact.whatsapp_phone,
                body=reply_text,
                reply_to_msg_id=inbound_msg_id,
            )
        except WhatsAppClientError as exc:
            ledger.refund_usage(usage_id)
            logger.warning("WhatsApp outbound reply failed (usage refunded): %s", exc)
            return {"status": "delivery_error"}
        return {"status": "ok"}

    def _dispatch_text_intent(self, *, contact: ContactRecord, text: str) -> str:
        audit = self.get_audit_logger()
        effective_read_level = min(contact.level, self.config.max_read_level)

        # Strict Association Scope Guard (Meta AI Policy + prompt injection defense).
        if is_off_topic_request(text):
            audit.log_access(
                user=contact.person_id,
                level=contact.level,
                action="whatsapp_scope_blocked",
                target="off_topic",
                status="ok",
            )
            return OUT_OF_SCOPE_REPLY

        # 1. Proposal intent (`note: ...`, `proposer: ...`, `cr: ...`)
        prop_match = _PROPOSAL_PREFIX_RE.match(text.strip())
        if prop_match:
            body_after_prefix = prop_match.group(1).strip()
            if not body_after_prefix:
                return "Contenu vide. Exemple : `note: Réunion logistique du 2027-02-10 pour [[projet/ag-2027]].`"
            splitter = self.get_splitter()
            service = self.get_proposal_service()
            try:
                result = service.propose(
                    "auto",
                    body_after_prefix,
                    author=contact.person_id,
                    author_level=contact.level,
                    splitter_fn=lambda raw: splitter.split(raw),
                )
            except PIIBlockedError as exc:
                categories = sorted({f.category for f in exc.findings})
                audit.log_access(
                    user=contact.person_id,
                    level=contact.level,
                    action="whatsapp_proposer",
                    target="rgpd_blocked",
                    status="error",
                )
                return (
                    "Proposition refusée (RGPD) : donnée personnelle détectée "
                    f"({', '.join(categories)}). Retirez e-mail, téléphone ou IBAN avant envoi."
                )

            if result.get("accepted"):
                pr_ids = ",".join(str(pr.get("pr_id")) for pr in result.get("prs") or [])
                audit.log_access(
                    user=contact.person_id,
                    level=contact.level,
                    action="whatsapp_proposer",
                    target=f"prs:{pr_ids}",
                    status="ok",
                )
            else:
                audit.log_access(
                    user=contact.person_id,
                    level=contact.level,
                    action="whatsapp_proposer",
                    target="rejected",
                    status="error",
                )
            return _format_proposal_reply(result)

        # 2. Entity context intent (`fiche <type/slug>` or `contexte <type/slug>`)
        ctx_match = _CONTEXT_PREFIX_RE.match(text.strip())
        if ctx_match:
            entity_id = ctx_match.group(1).strip(_SAFE_ENTITY_TRIM)
            payload = contexte(self.config.db_dir, effective_read_level, entity_id, budget=500)
            status = "not_found" if payload.get("statut") == "not_found" else "ok"
            audit.log_access(
                user=contact.person_id,
                level=effective_read_level,
                action="whatsapp_contexte",
                target=entity_id,
                status=status,
            )
            return _format_context_reply(payload)

        # 3. Timeline intent (`chrono <type/slug>` or `chronologie <type/slug>`)
        chrono_match = _CHRONO_PREFIX_RE.match(text.strip())
        if chrono_match:
            entity_id = chrono_match.group(1).strip(_SAFE_ENTITY_TRIM)
            payload = chronologie(self.config.db_dir, effective_read_level, entity_id)
            status = "not_found" if payload.get("statut") == "not_found" else "ok"
            audit.log_access(
                user=contact.person_id,
                level=effective_read_level,
                action="whatsapp_chronologie",
                target=entity_id,
                status=status,
            )
            return _format_chronology_reply(payload)

        # 4. Default search intent (`chercher <q>`, `? <q>`, or association question)
        query = _clean_search_query(text)
        result = chercher(self.config.db_dir, effective_read_level, query, limite=5)
        status = "ok" if result.get("total", 0) > 0 else "not_found"
        audit.log_access(
            user=contact.person_id,
            level=effective_read_level,
            action="whatsapp_chercher",
            target=query,
            status=status,
        )
        return _format_search_reply(result, query)

    def handle_webhook_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Process a verified Meta WhatsApp Cloud API webhook payload synchronously."""
        results: list[dict[str, Any]] = []
        entries = payload.get("entry")
        if not isinstance(entries, list):
            return {"status": "ignored", "results": results}

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            changes = entry.get("changes")
            if not isinstance(changes, list):
                continue
            for change in changes:
                if not isinstance(change, dict):
                    continue
                value = change.get("value")
                if not isinstance(value, dict):
                    continue
                messages = value.get("messages")
                if not isinstance(messages, list):
                    continue
                for message in messages:
                    if not isinstance(message, dict):
                        continue
                    outcome = self._process_single_message(value, message)
                    results.append(outcome)

        if not results:
            return {"status": "ignored", "results": results}
        if len(results) == 1:
            return {"status": results[0]["status"], "results": results}
        statuses = {item["status"] for item in results}
        top_status = next(iter(statuses)) if len(statuses) == 1 else "processed"
        return {"status": top_status, "results": results}

    def _process_single_message(
        self,
        value: dict[str, Any],
        message: dict[str, Any],
    ) -> dict[str, Any]:
        # a) Anti-Group Guard (RGPD & Policy): reject before opening any DB or logging text.
        if _is_group_message(value, message):
            return {"status": "ignored_group_message"}

        msg_id = str(message.get("id") or "").strip()
        if not msg_id:
            return {"status": "ignored_invalid_message"}

        # b) Phone <-> ContactsVault <-> Level binding BEFORE persisting inbound message ID
        #    so unauthorized strangers cannot bloat processed_inbound or burn retries on vault outages.
        raw_sender = str(message.get("from") or "")
        normalized_phone = _normalize_inbound_phone(raw_sender)
        if normalized_phone is None:
            return {"status": "unauthorized_sender"}

        try:
            vault = self.get_vault()
            contact = vault.get_by_whatsapp(normalized_phone)
        except FileNotFoundError:
            logger.warning(
                "Contacts vault not found at %s; treating sender as unauthorized.",
                self.config.contacts_db_path,
            )
            return {"status": "unauthorized_sender"}
        except ValueError:
            return {"status": "unauthorized_sender"}

        if contact is None or not contact.whatsapp_opt_in or not contact.whatsapp_phone:
            return {"status": "unauthorized_sender"}

        # c) Idempotency deduplication (only for authorized opted-in members).
        ledger = self.get_ledger()
        if not ledger.mark_inbound_processed(msg_id):
            return {"status": "duplicate"}

        try:
            # Non-text messages receive a polite guidance reply within service budget.
            msg_type = str(message.get("type") or "").strip().lower()
            if msg_type != "text":
                return self._send_budgeted_reply(
                    contact=contact,
                    reply_text=UNSUPPORTED_TYPE_REPLY,
                    inbound_msg_id=msg_id,
                )

            text_obj = message.get("text")
            text_body = str(text_obj.get("body") or "") if isinstance(text_obj, dict) else ""
            if not text_body.strip():
                return {"status": "ignored_empty_message"}

            # d) Strict scope guard & e) authorized intent dispatch.
            reply_text = self._dispatch_text_intent(contact=contact, text=text_body)

            # f) Budget check & outbound reply.
            return self._send_budgeted_reply(
                contact=contact,
                reply_text=reply_text,
                inbound_msg_id=msg_id,
            )
        except Exception:
            ledger.delete_inbound_processed(msg_id)
            raise


def create_app(
    config: WhatsAppServiceConfig | None = None,
    *,
    client: WhatsAppCloudClient | None = None,
    vault: ContactsVault | None = None,
    ledger: WhatsAppBudgetLedger | None = None,
    proposal_service: ProposalService | None = None,
    audit_logger: AuditLogger | None = None,
    splitter: FactSplitter | None = None,
) -> Starlette:
    """Create the Starlette ASGI app serving ``/healthz`` and ``/webhook/whatsapp``."""
    resolved_config = config if config is not None else WhatsAppServiceConfig.from_env()
    runtime = _WebhookRuntime(
        resolved_config,
        client=client,
        vault=vault,
        ledger=ledger,
        proposal_service=proposal_service,
        audit_logger=audit_logger,
        splitter=splitter,
    )

    async def healthz(_request: Request) -> Response:
        return JSONResponse({"status": "ok", "service": "brain-whatsapp"})

    async def webhook_verify(request: Request) -> Response:
        if not resolved_config.verify_token:
            return JSONResponse(
                {"error": "WhatsApp webhook verify token is not configured."},
                status_code=503,
            )
        mode = request.query_params.get("hub.mode", "")
        token = request.query_params.get("hub.verify_token", "")
        challenge = request.query_params.get("hub.challenge", "")
        if mode == "subscribe" and hmac.compare_digest(token, resolved_config.verify_token):
            return PlainTextResponse(challenge, status_code=200)
        return JSONResponse({"error": "Forbidden"}, status_code=403)

    async def webhook_receive(request: Request) -> Response:
        if not resolved_config.app_secret:
            return JSONResponse(
                {"error": "WhatsApp webhook app secret is not configured."},
                status_code=503,
            )
        raw_body = await _read_bounded_body(request, MAX_WEBHOOK_BODY_BYTES)
        if raw_body is None:
            return JSONResponse({"error": "Payload too large."}, status_code=413)

        signature = request.headers.get("x-hub-signature-256")
        valid_sig, status_code = _verify_hub_signature(
            raw_body,
            signature,
            resolved_config.app_secret,
        )
        if not valid_sig:
            error_msg = "Missing signature." if status_code == 401 else "Invalid signature."
            return JSONResponse({"error": error_msg}, status_code=status_code)

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"error": "Invalid JSON payload."}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "JSON payload must be an object."}, status_code=400)

        result = await anyio.to_thread.run_sync(runtime.handle_webhook_payload, payload)
        return JSONResponse(result, status_code=200)

    routes = [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/webhook/whatsapp", webhook_verify, methods=["GET"]),
        Route("/webhook/whatsapp", webhook_receive, methods=["POST"]),
    ]
    return Starlette(routes=routes)
