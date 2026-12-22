"""Controlled PR proposal service with deterministic level enforcement, RGPD & link gates."""

from __future__ import annotations

import datetime as dt
import html
import os
import re
import sqlite3
import unicodedata
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from digest.mailer import Mailer, MailerError
from proposer.backends import ENTITY_DIR_MAP, PRStagingBackend, PullRequestResult
from schemas.db_contract import DEFAULT_FALLBACK_LEVEL, ENTITY_TYPES
from schemas.loader import get_field_min_level, get_validator
from validator.parser import (
    ParsedDocument,
    ParseError,
    extract_frontmatter_references,
    extract_wikilinks,
    parse_markdown_text,
)
from validator.rgpd import scan_document

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_FIELDS: tuple[str, ...] = ("date", "date_fin", "echeance", "date_versement")
_VALID_LEVELS: tuple[int, ...] = (1, 2, 3)


def _validate_level(value: int, *, label: str = "level") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in _VALID_LEVELS:
        raise PermissionError(f"Invalid {label} {value!r}; expected 1, 2, or 3.")
    return value


def _slugify(text: str, *, max_length: int = 48, default: str = "note") -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    if len(slug) > max_length:
        slug = slug[:max_length].rstrip("-")
    return slug or default


def _normalize_value(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_value(item) for item in value]
    return value


def _is_valid_iso_date(value: Any) -> bool:
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        return False
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _truncate_words(text: str, max_words: int = 45) -> str:
    words = text.split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words]).rstrip(",;:.") + "…"


def _starts_with_frontmatter(text: str) -> bool:
    stripped = text.lstrip("\ufeff").lstrip()
    if not stripped.startswith("---"):
        return False
    first_line = stripped.splitlines()[0].strip() if stripped.splitlines() else ""
    return first_line == "---"


def _render_markdown(frontmatter: Mapping[str, Any], body: str) -> str:
    yaml_block = yaml.safe_dump(
        dict(frontmatter),
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).strip()
    clean_body = body.strip()
    if clean_body:
        return f"---\n{yaml_block}\n---\n\n{clean_body}\n"
    return f"---\n{yaml_block}\n---\n"


def _readonly_sqlite_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _load_known_entity_min_levels(db_dir: Path | None, max_level: int) -> dict[str, int] | None:
    """Read existing entity IDs -> minimum level strictly from `n1.db..n{max_level}.db` read-only."""
    if db_dir is None:
        return None
    valid_max = _validate_level(max_level, label="max_level")
    min_levels: dict[str, int] = {}
    for lvl in range(1, valid_max + 1):
        db_path = db_dir / f"n{lvl}.db"
        if not os.path.lexists(db_path):
            continue
        conn = sqlite3.connect(_readonly_sqlite_uri(db_path), uri=True)
        try:
            conn.execute("PRAGMA query_only = ON;")
            rows = conn.execute("SELECT id FROM entities").fetchall()
            for (entity_id,) in rows:
                if isinstance(entity_id, str) and entity_id not in min_levels:
                    min_levels[entity_id] = lvl
        finally:
            conn.close()
    return min_levels


@dataclass
class _FacetDraft:
    entity_type: str
    frontmatter: dict[str, Any]
    body: str
    raw_markdown: str = ""
    claimed_level: int | None = None
    effective_level: int = DEFAULT_FALLBACK_LEVEL
    max_field_min_level: int = 1
    elevated: bool = False
    parsed: ParsedDocument | None = None


def _build_raw_note_draft(raw_text: str) -> _FacetDraft:
    cleaned = raw_text.strip()
    today = dt.date.today().isoformat()
    first_words = " ".join(cleaned.split()[:6])
    slug = _slugify(first_words, max_length=40, default="note")
    entity_id = f"note/{today}-{slug}"
    title = _truncate_words(cleaned.splitlines()[0].lstrip("#").strip() or "Note", max_words=10)
    resume = _truncate_words(cleaned, max_words=45)
    frontmatter: dict[str, Any] = {
        "id": entity_id,
        "type": "note",
        "niveau": DEFAULT_FALLBACK_LEVEL,
        "date": today,
        "titre": title,
        "resume": resume,
    }
    return _FacetDraft(
        entity_type="note",
        frontmatter=frontmatter,
        body=cleaned,
    )


def _draft_from_mapping(
    data: Mapping[str, Any],
    *,
    explicit_entity_type: str | None,
) -> tuple[_FacetDraft | None, dict[str, Any] | None]:
    fm = _normalize_value(dict(data))
    body_raw = fm.pop("body", None)
    body_md_raw = fm.pop("body_md", None)
    body = ""
    if isinstance(body_md_raw, str):
        body = body_md_raw
    elif isinstance(body_raw, str):
        body = body_raw

    raw_type = fm.get("type")
    if explicit_entity_type is not None and explicit_entity_type != "auto":
        if raw_type is not None and raw_type != explicit_entity_type:
            return None, {
                "rule": "schema",
                "field": "type",
                "entity_id": fm.get("id"),
                "message": (
                    f"Frontmatter type {raw_type!r} does not match requested "
                    f"entity_type {explicit_entity_type!r}."
                ),
            }
        etype = explicit_entity_type
        fm["type"] = etype
    else:
        if not isinstance(raw_type, str) or raw_type not in ENTITY_TYPES:
            return None, {
                "rule": "schema",
                "field": "type",
                "entity_id": fm.get("id"),
                "message": (
                    f"Invalid or missing entity 'type' {raw_type!r}; "
                    f"expected one of {', '.join(ENTITY_TYPES)}."
                ),
            }
        etype = raw_type

    return _FacetDraft(entity_type=etype, frontmatter=fm, body=body), None


def _draft_from_markdown(
    markdown: str,
    *,
    explicit_entity_type: str | None,
) -> tuple[_FacetDraft | None, dict[str, Any] | None]:
    try:
        parsed = parse_markdown_text(markdown, path=Path("<proposal>"))
    except ParseError as exc:
        return None, {
            "rule": "yaml_syntax",
            "field": None,
            "entity_id": None,
            "message": str(exc),
        }
    merged = dict(parsed.frontmatter)
    merged["body_md"] = parsed.body
    return _draft_from_mapping(merged, explicit_entity_type=explicit_entity_type)


def _draft_from_splitter_item(item: Any) -> tuple[_FacetDraft | None, dict[str, Any] | None]:
    """Duck-typed adapter supporting dicts, Markdown strings, or dataclass facet proposals."""
    if isinstance(item, str):
        if _starts_with_frontmatter(item):
            return _draft_from_markdown(item, explicit_entity_type="auto")
        return _build_raw_note_draft(item), None

    if isinstance(item, Mapping):
        if "frontmatter" in item and isinstance(item["frontmatter"], Mapping):
            fm = _normalize_value(dict(item["frontmatter"]))
            etype = item.get("entity_type") or item.get("type") or fm.get("type")
            if etype is not None and "type" not in fm:
                fm["type"] = etype
            if "level" in item and "niveau" not in fm:
                fm["niveau"] = item["level"]
            if "niveau" in item and "niveau" not in fm:
                fm["niveau"] = item["niveau"]
            body = item.get("body_md") if isinstance(item.get("body_md"), str) else item.get("body", "")
            fm["body_md"] = body if isinstance(body, str) else ""
            explicit = etype if isinstance(etype, str) and etype in ENTITY_TYPES else "auto"
            return _draft_from_mapping(fm, explicit_entity_type=explicit)
        return _draft_from_mapping(item, explicit_entity_type="auto")

    # Duck-typed object (e.g., staging_ai FacetProposal dataclass).
    if hasattr(item, "frontmatter") and isinstance(item.frontmatter, Mapping):
        fm = _normalize_value(dict(item.frontmatter))
        etype = getattr(item, "entity_type", None) or getattr(item, "type", None) or fm.get("type")
        if etype is not None and "type" not in fm:
            fm["type"] = etype
        lvl = getattr(item, "niveau", None)
        if lvl is None:
            lvl = getattr(item, "level", None)
        if lvl is not None and "niveau" not in fm:
            fm["niveau"] = lvl
        body = getattr(item, "body_md", None)
        if not isinstance(body, str):
            body = getattr(item, "body", "")
        fm["body_md"] = body if isinstance(body, str) else ""
        explicit = etype if isinstance(etype, str) and etype in ENTITY_TYPES else "auto"
        return _draft_from_mapping(fm, explicit_entity_type=explicit)

    if hasattr(item, "raw_markdown") and isinstance(item.raw_markdown, str):
        return _draft_from_markdown(item.raw_markdown, explicit_entity_type="auto")

    return None, {
        "rule": "splitter",
        "field": None,
        "entity_id": None,
        "message": f"Unsupported facet item type returned by splitter: {type(item).__name__}.",
    }


def _apply_deterministic_level(draft: _FacetDraft) -> dict[str, Any] | None:
    fm = draft.frontmatter
    raw_level = fm.get("niveau")
    if raw_level is None:
        claimed_level: int | None = None
        base_level = DEFAULT_FALLBACK_LEVEL
    elif isinstance(raw_level, bool) or not isinstance(raw_level, int) or raw_level not in _VALID_LEVELS:
        return {
            "rule": "schema",
            "field": "niveau",
            "entity_id": fm.get("id"),
            "message": f"Invalid 'niveau' {raw_level!r}; expected integer 1, 2, or 3.",
        }
    else:
        claimed_level = raw_level
        base_level = raw_level

    max_field_min = 1
    for field_name in fm:
        field_min = get_field_min_level(draft.entity_type, field_name)
        max_field_min = max(max_field_min, field_min)

    effective_level = max(base_level, max_field_min)
    fm["niveau"] = effective_level

    draft.claimed_level = claimed_level
    draft.effective_level = effective_level
    draft.max_field_min_level = max_field_min
    draft.elevated = claimed_level is not None and effective_level > claimed_level
    return None


def _build_pr_body(draft: _FacetDraft, *, author: str, author_level: int) -> str:
    entity_id = str(draft.frontmatter.get("id", ""))
    lines = [
        "## Proposition Company Brain",
        "",
        f"- **Entité** : `{entity_id}`",
        f"- **Type** : `{draft.entity_type}`",
        f"- **Niveau effectif** : **{draft.effective_level}** (`brain-n{draft.effective_level}`)",
        f"- **Auteur** : `{author}` (niveau {author_level})",
    ]
    if draft.claimed_level is None:
        lines.append(
            f"- **Règle de sécurité** : niveau absent → fixé par défaut à **{draft.effective_level}** (règle anti-fuite)."
        )
    elif draft.elevated:
        lines.append(
            f"- **Élévation automatique** : demandé niveau {draft.claimed_level} → relevé à "
            f"**niveau {draft.effective_level}** par le schéma JSON (champ sensible détecté)."
        )

    lines.extend(
        [
            "",
            "### Contrôles automatiques pré-PR",
            "- [x] Validation du schéma JSON",
            "- [x] Résumé ≤ 50 mots",
            "- [x] Contrôle RGPD (e-mail, téléphone, IBAN) : aucune donnée personnelle détectée",
            "- [x] Contrôle anti-fuite des liens inter-niveaux",
            "",
            "### Checklist de validation humaine",
            "- [ ] Exactitude factuelle et source vérifiées",
            "- [ ] Niveau d'accès approprié confirmé",
            "- [ ] Aucune donnée personnelle résiduelle",
        ]
    )
    return "\n".join(lines) + "\n"


def _build_validator_notification(pr: PullRequestResult, draft: _FacetDraft) -> tuple[str, str, str]:
    """Build validator notification email; strictly redacts N3 details from subject & body."""
    if pr.level == 3:
        # Security rule: NEVER include confidential amounts, resume, title, or body in N3 email transit.
        subject = f"[Company Brain][N3] PR à valider : {pr.pr_id} ({pr.entity_type})"
        text_body = (
            "Une nouvelle pull request de niveau 3 (Exécutif) attend une validation humaine.\n\n"
            f"- PR : {pr.pr_id}\n"
            f"- Entité : {pr.entity_id}\n"
            f"- Type : {pr.entity_type}\n"
            f"- Niveau : {pr.level}\n"
            f"- Auteur : {pr.author}\n"
            f"- Lien : {pr.url}\n\n"
            "Conformément aux règles anti-fuite, aucun contenu ou montant confidentiel "
            "n'est inclus dans cet e-mail.\n"
        )
        html_body = (
            "<html><body>"
            "<p>Une nouvelle pull request de <strong>niveau 3 (Exécutif)</strong> "
            "attend une validation humaine.</p>"
            "<ul>"
            f"<li><strong>PR</strong> : {html.escape(pr.pr_id)}</li>"
            f"<li><strong>Entité</strong> : <code>{html.escape(pr.entity_id)}</code></li>"
            f"<li><strong>Type</strong> : {html.escape(pr.entity_type)}</li>"
            f"<li><strong>Niveau</strong> : {pr.level}</li>"
            f"<li><strong>Auteur</strong> : {html.escape(pr.author)}</li>"
            f"<li><strong>Lien</strong> : {html.escape(pr.url)}</li>"
            "</ul>"
            "<p><em>Conformément aux règles anti-fuite, aucun contenu ou montant "
            "confidentiel n'est inclus dans cet e-mail.</em></p>"
            "</body></html>"
        )
        return subject, text_body, html_body

    title = str(draft.frontmatter.get("titre") or draft.frontmatter.get("nom") or pr.entity_id)
    resume = str(draft.frontmatter.get("resume") or "").strip()
    subject = f"[Company Brain][N{pr.level}] PR à valider : {pr.pr_id} ({pr.entity_type})"
    text_lines = [
        f"Une nouvelle pull request de niveau {pr.level} attend une validation humaine.",
        "",
        f"- PR : {pr.pr_id}",
        f"- Entité : {pr.entity_id}",
        f"- Type : {pr.entity_type}",
        f"- Titre : {title}",
        f"- Niveau : {pr.level}",
        f"- Auteur : {pr.author}",
        f"- Lien : {pr.url}",
    ]
    if resume:
        text_lines.append(f"- Résumé : {resume}")
    text_body = "\n".join(text_lines) + "\n"

    resume_html = f"<li><strong>Résumé</strong> : {html.escape(resume)}</li>" if resume else ""
    html_body = (
        "<html><body>"
        f"<p>Une nouvelle pull request de <strong>niveau {pr.level}</strong> "
        "attend une validation humaine.</p>"
        "<ul>"
        f"<li><strong>PR</strong> : {html.escape(pr.pr_id)}</li>"
        f"<li><strong>Entité</strong> : <code>{html.escape(pr.entity_id)}</code></li>"
        f"<li><strong>Type</strong> : {html.escape(pr.entity_type)}</li>"
        f"<li><strong>Titre</strong> : {html.escape(title)}</li>"
        f"<li><strong>Niveau</strong> : {pr.level}</li>"
        f"<li><strong>Auteur</strong> : {html.escape(pr.author)}</li>"
        f"<li><strong>Lien</strong> : {html.escape(pr.url)}</li>"
        f"{resume_html}"
        "</ul>"
        "</body></html>"
    )
    return subject, text_body, html_body


class ProposalService:
    """Validates proposals, enforces deterministic schema levels, opens PRs, and notifies validators."""

    def __init__(
        self,
        backend: PRStagingBackend,
        mailer: Mailer | None = None,
        validator_emails_by_level: Mapping[int, Sequence[str]] | None = None,
        known_entities_db_dir: Path | str | None = None,
        allowed_email_domains: Sequence[str] = (),
    ) -> None:
        self.backend = backend
        self.mailer = mailer
        self.validator_emails_by_level: dict[int, list[str]] = {}
        if validator_emails_by_level is not None:
            for lvl, addrs in validator_emails_by_level.items():
                valid_lvl = _validate_level(int(lvl), label="validator level")
                self.validator_emails_by_level[valid_lvl] = [a.strip() for a in addrs if a.strip()]
        self.known_entities_db_dir = (
            Path(known_entities_db_dir) if known_entities_db_dir is not None else None
        )
        self.allowed_email_domains = tuple(allowed_email_domains)

    def _reject(self, errors: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "status": "rejected",
            "accepted": False,
            "prs": [],
            "notifications": [],
            "elevations": [],
            "errors": errors,
        }

    def _validate_draft(self, draft: _FacetDraft) -> list[dict[str, Any]]:
        errors: list[dict[str, Any]] = []
        fm = draft.frontmatter
        entity_id = fm.get("id")

        level_err = _apply_deterministic_level(draft)
        if level_err is not None:
            errors.append(level_err)
            return errors

        # Render full Markdown with resolved niveau so RGPD scans exact YAML scalars + body.
        raw_md = _render_markdown(fm, draft.body)
        draft.raw_markdown = raw_md
        try:
            body_start_line = len(raw_md.splitlines()) - len(draft.body.splitlines()) + 1
            refs = tuple(
                extract_frontmatter_references(fm)
                + extract_wikilinks(draft.body, start_line=max(1, body_start_line))
            )
            parsed_doc = ParsedDocument(
                path=Path("<proposal>"),
                raw_text=raw_md,
                frontmatter=dict(fm),
                body=draft.body,
                references=refs,
            )
        except (ParseError, ValueError, TypeError, yaml.YAMLError) as exc:
            errors.append(
                {
                    "rule": "yaml_syntax",
                    "field": None,
                    "entity_id": entity_id,
                    "message": str(exc),
                }
            )
            return errors

        draft.parsed = parsed_doc

        # 1. RGPD PII scan (blocks personal emails, phones, IBANs).
        for finding in scan_document(parsed_doc, allowed_email_domains=self.allowed_email_domains):
            errors.append(
                {
                    "rule": "rgpd",
                    "field": finding.location,
                    "entity_id": entity_id,
                    "message": finding.message,
                }
            )

        # 2. JSON Schema validation.
        validator = get_validator(draft.entity_type)
        for err in sorted(validator.iter_errors(fm), key=lambda e: (list(e.absolute_path), e.message)):
            err_field = ".".join(str(part) for part in err.absolute_path) or None
            errors.append(
                {
                    "rule": "schema",
                    "field": err_field,
                    "entity_id": entity_id,
                    "message": f"Schema validation error: {err.message}",
                }
            )

        # 3. Strict calendar date check on ISO date fields.
        for date_field in _DATE_FIELDS:
            if (
                date_field in fm
                and isinstance(fm[date_field], str)
                and _ISO_DATE_RE.match(fm[date_field])
                and not _is_valid_iso_date(fm[date_field])
            ):
                errors.append(
                    {
                        "rule": "schema",
                        "field": date_field,
                        "entity_id": entity_id,
                        "message": f"Invalid calendar date in '{date_field}': {fm[date_field]!r}.",
                    }
                )

        # 4. Resume length check (<= 50 words, non-empty).
        resume = fm.get("resume")
        if isinstance(resume, str):
            stripped = resume.strip()
            if not stripped:
                errors.append(
                    {
                        "rule": "resume_length",
                        "field": "resume",
                        "entity_id": entity_id,
                        "message": "'resume' must not be empty or whitespace-only.",
                    }
                )
            else:
                word_count = len(stripped.split())
                if word_count > 50:
                    errors.append(
                        {
                            "rule": "resume_length",
                            "field": "resume",
                            "entity_id": entity_id,
                            "message": f"'resume' exceeds 50-word limit ({word_count} words).",
                        }
                    )

        return errors

    def _validate_cross_level_links(
        self,
        drafts: Sequence[_FacetDraft],
        known_entity_min_levels: Mapping[str, int] | None,
        *,
        max_author_level: int,
    ) -> list[dict[str, Any]]:
        if known_entity_min_levels is None:
            return []

        batch_min_levels: dict[str, int] = {}
        for draft in drafts:
            eid = draft.frontmatter.get("id")
            if isinstance(eid, str) and eid.strip():
                prev = batch_min_levels.get(eid)
                if prev is None or draft.effective_level < prev:
                    batch_min_levels[eid] = draft.effective_level

        errors: list[dict[str, Any]] = []
        for draft in drafts:
            if draft.parsed is None:
                continue
            # Defer link-existence validation when the facet escalates above author_level
            # so callers cannot probe N2/N3 entity existence (CI + human reviewer validate on target repo).
            if draft.effective_level > max_author_level:
                continue
            eid = draft.frontmatter.get("id")
            for ref in draft.parsed.references:
                target = ref.target_id
                db_lvl = known_entity_min_levels.get(target)
                batch_lvl = batch_min_levels.get(target)
                candidates = [lvl for lvl in (db_lvl, batch_lvl) if lvl is not None]
                min_target_level = min(candidates) if candidates else None
                if min_target_level is None or min_target_level > draft.effective_level:
                    # Uniform message avoids leaking whether the target exists at a higher level.
                    errors.append(
                        {
                            "rule": "cross_level_link",
                            "field": ref.field,
                            "entity_id": eid,
                            "message": (
                                f"Link target '{target}' is not available at level "
                                f"{draft.effective_level}."
                            ),
                        }
                    )
        return errors

    def _collect_drafts(
        self,
        entity_type: str,
        contenu: str | Mapping[str, Any],
        splitter_fn: Callable[[str], list[Any]] | None,
    ) -> tuple[list[_FacetDraft], list[dict[str, Any]]]:
        errors: list[dict[str, Any]] = []
        drafts: list[_FacetDraft] = []

        if entity_type != "auto" and entity_type not in ENTITY_TYPES:
            return [], [
                {
                    "rule": "schema",
                    "field": "type",
                    "entity_id": None,
                    "message": (
                        f"Unknown entity_type {entity_type!r}; expected 'auto' or one of "
                        f"{', '.join(ENTITY_TYPES)}."
                    ),
                }
            ]

        if isinstance(contenu, Mapping):
            draft, err = _draft_from_mapping(contenu, explicit_entity_type=entity_type)
            if err is not None:
                errors.append(err)
            elif draft is not None:
                drafts.append(draft)
            return drafts, errors

        if not isinstance(contenu, str):
            return [], [
                {
                    "rule": "input",
                    "field": None,
                    "entity_id": None,
                    "message": f"Expected str or mapping for 'contenu', got {type(contenu).__name__}.",
                }
            ]

        if not contenu.strip():
            return [], [
                {
                    "rule": "input",
                    "field": None,
                    "entity_id": None,
                    "message": "Proposal content must not be empty.",
                }
            ]

        has_frontmatter = _starts_with_frontmatter(contenu)
        is_raw_mode = entity_type == "auto" or not has_frontmatter

        if is_raw_mode and splitter_fn is not None:
            raw_items = splitter_fn(contenu)
            if not raw_items:
                return [], [
                    {
                        "rule": "splitter",
                        "field": None,
                        "entity_id": None,
                        "message": "Splitter returned no facet proposals.",
                    }
                ]
            for item in raw_items:
                draft, err = _draft_from_splitter_item(item)
                if err is not None:
                    errors.append(err)
                elif draft is not None:
                    drafts.append(draft)
            return drafts, errors

        if has_frontmatter:
            draft, err = _draft_from_markdown(contenu, explicit_entity_type=entity_type)
            if err is not None:
                errors.append(err)
            elif draft is not None:
                drafts.append(draft)
            return drafts, errors

        # Raw unstructured text without splitter_fn -> wrap as note/<date>-<slug> at level 3.
        drafts.append(_build_raw_note_draft(contenu))
        return drafts, errors

    def propose(
        self,
        entity_type: str,
        contenu: str | dict[str, Any],
        author: str,
        author_level: int,
        splitter_fn: Callable[[str], list[Any]] | None = None,
    ) -> dict[str, Any]:
        """Validate 1..N proposed facets, open PRs in staging repos, and notify level validators."""
        valid_author_level = _validate_level(author_level, label="author_level")
        clean_author = author.strip()
        if not clean_author:
            return self._reject(
                [
                    {
                        "rule": "input",
                        "field": "author",
                        "entity_id": None,
                        "message": "'author' must be non-empty.",
                    }
                ]
            )

        drafts, collect_errors = self._collect_drafts(entity_type, contenu, splitter_fn)
        if collect_errors:
            return self._reject(collect_errors)

        errors: list[dict[str, Any]] = []
        for draft in drafts:
            errors.extend(self._validate_draft(draft))
        if errors:
            return self._reject(errors)

        known_entities = (
            _load_known_entity_min_levels(self.known_entities_db_dir, valid_author_level)
            if any(draft.effective_level <= valid_author_level for draft in drafts)
            else None
        )
        link_errors = self._validate_cross_level_links(
            drafts,
            known_entities,
            max_author_level=valid_author_level,
        )
        if link_errors:
            return self._reject(link_errors)

        prs: list[dict[str, Any]] = []
        notifications: list[dict[str, Any]] = []
        elevations: list[dict[str, Any]] = []

        for draft in drafts:
            entity_id = str(draft.frontmatter["id"])
            raw_slug = entity_id.split("/", 1)[1] if "/" in entity_id else entity_id
            slug = _slugify(raw_slug, max_length=64, default="entity")
            short_id = uuid.uuid4().hex[:8]
            branch = f"proposer/{draft.entity_type}/{slug}-{short_id}"
            target_dir = ENTITY_DIR_MAP[draft.entity_type]
            target_path = f"{target_dir}/{slug}.md"
            pr_title = f"propose({draft.entity_type}): {entity_id}"
            pr_body = _build_pr_body(
                draft,
                author=clean_author,
                author_level=valid_author_level,
            )

            pr_result = self.backend.create_proposal_pr(
                level=draft.effective_level,
                branch=branch,
                target_path=target_path,
                content=draft.raw_markdown,
                entity_id=entity_id,
                entity_type=draft.entity_type,
                title=pr_title,
                body=pr_body,
                author=clean_author,
            )
            prs.append(pr_result.to_dict())

            if draft.elevated:
                elevations.append(
                    {
                        "entity_id": entity_id,
                        "claimed_level": draft.claimed_level,
                        "effective_level": draft.effective_level,
                        "pr_id": pr_result.pr_id,
                    }
                )

            recipients = self.validator_emails_by_level.get(draft.effective_level, [])
            if self.mailer is not None and recipients:
                subject, text_body, html_body = _build_validator_notification(pr_result, draft)
                try:
                    delivery = self.mailer.send_email(
                        recipients,
                        subject,
                        text_body,
                        html_body=html_body,
                    )
                    notifications.append(
                        {
                            "pr_id": pr_result.pr_id,
                            "level": pr_result.level,
                            **delivery,
                        }
                    )
                except MailerError as exc:
                    notifications.append(
                        {
                            "pr_id": pr_result.pr_id,
                            "level": pr_result.level,
                            "status": "error",
                            "error": str(exc),
                        }
                    )

        return {
            "status": "proposed",
            "accepted": True,
            "prs": prs,
            "notifications": notifications,
            "elevations": elevations,
            "errors": [],
        }
