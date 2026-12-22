"""Deterministic schema-level guardrails and level-isolated per-facet summary generation."""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

import yaml

from schemas.db_contract import DEFAULT_FALLBACK_LEVEL, ENTITY_TYPES
from schemas.loader import get_field_min_level

VALID_LEVELS: tuple[int, ...] = (1, 2, 3)
MAX_RESUME_WORDS: int = 45

ALWAYS_LEVEL_3_FIELDS: frozenset[str] = frozenset(
    {
        "montant",
        "budget",
        "contrat",
        "arbitrage",
        "partenaires_non_signes",
        "date_versement",
        "devise",
        "conditions",
        "confidentiel",
        "organisation_contributrice",
    }
)

_CORE_IDENTITY_FIELDS: frozenset[str] = frozenset({"id", "type", "niveau", "resume", "body_md", "body"})
_COPYABLE_CORE_FIELDS: frozenset[str] = frozenset({"titre", "nom", "date"})
_DATE_FIELDS: frozenset[str] = frozenset({"date", "date_fin", "echeance", "date_versement"})
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

TYPE_FOLDERS: dict[str, str] = {
    "personne": "personnes",
    "organisation": "organisations",
    "evenement": "evenements",
    "projet": "projets",
    "reunion": "reunions",
    "decision": "decisions",
    "contribution": "contributions",
    "note": "notes",
}

_CURRENCY_AMOUNT_RE = re.compile(
    r"(?:"
    r"€|£"
    r"|\d[\d\s.,]*\s*(?:€|£|eur|euros?|usd|gbp|chf|fcfa|xaf|xof)\b"
    r"|\b(?:chf|gbp|usd|eur|fcfa|xaf|xof)\s*\d"
    r"|\$\s*\d"
    r"|\b\d+\s*k\s*(?:€|£|eur|euros?|chf|gbp)\b"
    r")"
)

_LEVEL3_KEYWORD_RE = re.compile(
    r"\b(?:"
    r"budget\w*"
    r"|montant\w*"
    r"|versement\w*"
    r"|contrat\w*"
    r"|arbitrag\w*"
    r"|confidentiel\w*"
    r"|secret\w*"
    r"|exclusivit\w*"
    r"|non[\s-]+signe\w*"
    r"|partenaires_non_signes"
    r"|organisation_contributrice"
    r"|subvention\w*"
    r"|dotation\w*"
    r"|financement\w*"
    r"|factur\w*"
    r"|devis"
    r"|plafond\w*"
    r"|negociat\w*"
    r"|tresorer\w*"
    r"|bancair\w*"
    r"|iban"
    r"|cotisation\w*"
    r"|sponsoring"
    r"|recette\w*"
    r"|depense\w*"
    r"|salaire\w*"
    r"|remuneration\w*"
    r"|honoraires"
    r"|caution\w*"
    r"|litige\w*"
    r"|contentieux"
    r"|penalit\w*"
    r"|clause\w*"
    r"|contribution/[a-z0-9-]+"
    r")\b"
)

_LEVEL2_KEYWORD_RE = re.compile(
    r"\b(?:"
    r"logistiqu\w*"
    r"|traiteur\w*"
    r"|organisateur\w*"
    r"|tache\w*"
    r"|comite\w*"
    r"|communication\w*"
    r"|retroplanning"
    r"|planning"
    r"|prestatair\w*"
    r"|sonorisation"
    r"|installation"
    r"|badge\w*"
    r"|coordination"
    r"|pole\w*"
    r"|echeance\w*"
    r"|compte[\s-]+rendu\w*"
    r"|participant\w*"
    r"|benevol\w*"
    r"|assigne\w*"
    r"|relance\w*"
    r"|atelier\s+interne"
    r"|salle\s+a\s+reserver"
    r"|decision/[a-z0-9-]+"
    r"|reunion/[a-z0-9-]+"
    r")\b"
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-ZÀ-ÖØ-Þ0-9\[\-\*])")
_ABBREV_END_RE = re.compile(r"(?:\b(?:M|Mme|Mlle|Dr|Pr|etc|ex|cf|p|n)\.$)", re.IGNORECASE)
_WIKILINK_STRIP_RE = re.compile(r"\[\[(?:[^|\]]+\|)?([^\]]+)\]\]")


@dataclass(frozen=True, slots=True)
class ProposedFacet:
    """Level-isolated entity facet ready for validation and PR staging."""

    entity_id: str
    entity_type: str
    niveau: int
    frontmatter: dict[str, Any]
    body_md: str
    raw_md: str
    target_path: str


def _fold_for_match(text: str) -> str:
    normalized = text.replace("\u00a0", " ").replace("\u202f", " ")
    decomposed = unicodedata.normalize("NFKD", normalized)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.lower()


def _slugify(value: str) -> str:
    folded = _fold_for_match(value)
    slug = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
    return slug or "entite"


def _is_valid_iso_date(value: Any) -> bool:
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        return False
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _collect_text_fragments(value: Any) -> list[str]:
    fragments: list[str] = []
    if value is None or isinstance(value, bool):
        return fragments
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            fragments.append(stripped)
    elif isinstance(value, (list, tuple)):
        for item in value:
            fragments.extend(_collect_text_fragments(item))
    elif isinstance(value, dict):
        for k, v in value.items():
            fragments.append(str(k))
            fragments.extend(_collect_text_fragments(v))
    return fragments


def contains_level3_marker(text: str) -> bool:
    """Return True if `text` contains financial, contractual, or confidential level-3 markers."""
    folded = _fold_for_match(text)
    return bool(_CURRENCY_AMOUNT_RE.search(folded) or _LEVEL3_KEYWORD_RE.search(folded))


def contains_level2_marker(text: str) -> bool:
    """Return True if `text` contains operational or internal coordination level-2 markers."""
    folded = _fold_for_match(text)
    return bool(_LEVEL2_KEYWORD_RE.search(folded))


def classify_text_level(text: str, *, default_level: int = DEFAULT_FALLBACK_LEVEL) -> int:
    """Classify a sentence or snippet into its minimum required security level (1, 2, or 3)."""
    if contains_level3_marker(text):
        return 3
    if contains_level2_marker(text):
        return max(default_level, 2)
    return default_level if default_level in VALID_LEVELS else DEFAULT_FALLBACK_LEVEL


def split_sentences(text: str) -> list[str]:
    """Split Markdown prose into clean standalone lines/sentences preserving bullet items."""
    sentences: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(("- ", "* ", "• ")):
            sentences.append(line)
            continue
        chunks = _SENTENCE_SPLIT_RE.split(line)
        buffer = ""
        for chunk in chunks:
            part = chunk.strip()
            if not part:
                continue
            if buffer:
                if _ABBREV_END_RE.search(buffer):
                    buffer = f"{buffer} {part}"
                    continue
                sentences.append(buffer)
            buffer = part
        if buffer:
            sentences.append(buffer)
    return sentences


def serialize_markdown(frontmatter: dict[str, Any], body_md: str) -> str:
    """Serialize frontmatter dict and Markdown body into canonical YAML + Markdown."""
    yaml_text = yaml.safe_dump(
        frontmatter,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).strip()
    body = body_md.strip()
    if body:
        return f"---\n{yaml_text}\n---\n\n{body}\n"
    return f"---\n{yaml_text}\n---\n"


def compute_required_field_level(
    entity_type: str,
    field_name: str,
    value: Any = None,
) -> int:
    """Return the deterministic minimum security level (1, 2, or 3) for a field & value.

    - All fields of ``contribution`` entities require level 3.
    - Fields in ``ALWAYS_LEVEL_3_FIELDS`` always require level 3.
    - Unknown fields fall back to ``DEFAULT_FALLBACK_LEVEL`` (3) via ``schemas.loader``.
    - String values containing level-3 financial markers (or level-2 operational markers)
      are automatically promoted so sensitive facts cannot be smuggled inside public fields.
    """
    if entity_type == "contribution":
        return 3
    if field_name in ALWAYS_LEVEL_3_FIELDS:
        return 3

    base_level = max(1, get_field_min_level(entity_type, field_name))
    if base_level >= 3 or value is None:
        return min(3, base_level)

    if field_name in ("id", "type", "niveau") or field_name in _DATE_FIELDS:
        return base_level

    for text in _collect_text_fragments(value):
        if contains_level3_marker(text):
            return 3
        if base_level < 2 and contains_level2_marker(text):
            base_level = 2

    return base_level


def _format_value_for_summary(value: Any) -> str:
    if isinstance(value, bool):
        return "oui" if value else "non"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return _WIKILINK_STRIP_RE.sub(r"\1", value.strip())
    if isinstance(value, list):
        items = [_format_value_for_summary(item) for item in value]
        return ", ".join(item for item in items if item)
    if isinstance(value, dict):
        pairs = [f"{k}: {_format_value_for_summary(v)}" for k, v in value.items()]
        return ", ".join(p for p in pairs if p)
    return str(value)


def _truncate_words(text: str, max_words: int = MAX_RESUME_WORDS) -> str:
    cleaned = _WIKILINK_STRIP_RE.sub(r"\1", text)
    cleaned = " ".join(cleaned.split())
    words = cleaned.split()
    if len(words) <= max_words:
        return cleaned
    return " ".join(words[: max_words - 1]).rstrip(",;:") + "…"


def _strip_forbidden_clauses(text: str, level: int) -> str:
    if level >= 3:
        return text
    safe_sentences = [
        sent for sent in split_sentences(text) if not contains_level3_marker(sent)
    ]
    return " ".join(safe_sentences).strip()


def synthesize_facet_resume(
    entity_type: str,
    level: int,
    level_frontmatter: dict[str, Any],
    level_body: str,
) -> str:
    """Synthesize a concise French summary (<= 45 words) strictly from ONE level's data.

    Accepts exclusively `level_frontmatter` and `level_body` for `level`. If `level < 3`,
    any sentence or clause containing forbidden financial/executive level-3 markers is
    excluded from the generated summary so sensitive details never leak downward.
    """
    if type(level) is not int or level not in VALID_LEVELS:
        raise ValueError(f"Invalid facet level {level!r}; expected 1, 2, or 3.")

    parts: list[str] = []

    title = level_frontmatter.get("titre") or level_frontmatter.get("nom")
    date_val = level_frontmatter.get("date")
    if isinstance(title, str) and title.strip():
        clean_title = title.strip()
        title_allowed = level >= 3 or (
            not contains_level3_marker(clean_title)
            and (level >= 2 or not contains_level2_marker(clean_title))
        )
        if title_allowed:
            if isinstance(date_val, str) and date_val.strip():
                parts.append(f"{clean_title} ({date_val.strip()})")
            else:
                parts.append(clean_title)
    elif isinstance(date_val, str) and date_val.strip():
        parts.append(f"{entity_type.capitalize()} du {date_val.strip()}")

    skip_keys = {"id", "type", "niveau", "resume", "titre", "nom", "date"}
    if level == 3 and "montant" in level_frontmatter:
        montant = level_frontmatter["montant"]
        devise = level_frontmatter.get("devise", "EUR")
        parts.append(f"montant : {montant} {devise}")
        skip_keys.add("montant")
        skip_keys.add("devise")

    if level == 3:
        field_prefix = "Volet exécutif"
    elif level == 2:
        field_prefix = "Volet opérationnel"
    else:
        field_prefix = ""

    meta_bits: list[str] = []
    for key, val in level_frontmatter.items():
        if key in skip_keys or val is None or val == "" or val == []:
            continue
        rendered = _format_value_for_summary(val)
        if not rendered:
            continue
        if level < 3 and contains_level3_marker(f"{key} {rendered}"):
            continue
        if compute_required_field_level(entity_type, key, val) > level:
            continue
        meta_bits.append(f"{key.replace('_', ' ')} : {rendered}")

    if meta_bits:
        joined_meta = " ; ".join(meta_bits)
        parts.append(f"{field_prefix} — {joined_meta}" if field_prefix else joined_meta)

    if level_body.strip():
        safe_body_sentences: list[str] = []
        for sent in split_sentences(level_body):
            stripped_sent = sent.lstrip("-*• ").strip()
            if not stripped_sent:
                continue
            if level < 3 and contains_level3_marker(stripped_sent):
                continue
            if level == 1 and contains_level2_marker(stripped_sent):
                continue
            safe_body_sentences.append(stripped_sent)
        if safe_body_sentences:
            parts.append(" ".join(safe_body_sentences))

    summary = ". ".join(p.rstrip(".") for p in parts if p.strip())
    if summary:
        summary += "."

    # Final anti-leak scan on the synthesized summary before returning.
    if level < 3 and contains_level3_marker(summary):
        summary = _strip_forbidden_clauses(summary, level)

    summary = _truncate_words(summary, MAX_RESUME_WORDS)
    if not summary or (level < 3 and contains_level3_marker(summary)):
        return f"Volet niveau {level} de la fiche {entity_type}."
    return summary


def _normalize_entity_id(entity_type: str, raw_candidate: dict[str, Any]) -> str:
    raw_id = raw_candidate.get("id")
    prefix = f"{entity_type}/"
    if isinstance(raw_id, str) and raw_id.strip():
        cleaned = raw_id.strip()
        if cleaned.startswith(prefix):
            slug = _slugify(cleaned[len(prefix) :])
        elif "/" in cleaned:
            slug = _slugify(cleaned.split("/", 1)[1])
        else:
            slug = _slugify(cleaned)
        return f"{prefix}{slug}"

    fallback_name = (
        raw_candidate.get("titre")
        or raw_candidate.get("nom")
        or raw_candidate.get("date")
        or "entite"
    )
    return f"{prefix}{_slugify(str(fallback_name))}"


def _build_target_path(entity_type: str, entity_id: str) -> str:
    folder = TYPE_FOLDERS[entity_type]
    slug = entity_id.split("/", 1)[1]
    return f"{folder}/{slug}.md"


def _normalize_yaml_safe(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, tuple):
        return [_normalize_yaml_safe(item) for item in value]
    if isinstance(value, list):
        return [_normalize_yaml_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _normalize_yaml_safe(v) for k, v in value.items()}
    return value


def _derive_safe_n1_title(entity_type: str, entity_id: str) -> str:
    slug = entity_id.split("/", 1)[1].replace("-", " ").strip()
    candidate = slug.capitalize() if slug else entity_type.capitalize()
    if contains_level3_marker(candidate) or contains_level2_marker(candidate):
        return entity_type.capitalize()
    return candidate


def _build_facet(
    *,
    entity_id: str,
    entity_type: str,
    level: int,
    core_fields: dict[str, Any],
    level_fields: dict[str, Any],
    sentences: list[str],
    withheld_title_key: str | None = None,
) -> ProposedFacet:
    frontmatter: dict[str, Any] = {
        "id": entity_id,
        "type": entity_type,
        "niveau": level,
    }
    if "date" in core_fields:
        frontmatter["date"] = core_fields["date"]
    for name_key in ("titre", "nom"):
        if name_key in core_fields:
            val = core_fields[name_key]
            if level >= 3 or (
                not contains_level3_marker(str(val))
                and (level >= 2 or not contains_level2_marker(str(val)))
            ):
                frontmatter[name_key] = val
    if (
        level == 1
        and withheld_title_key is not None
        and "titre" not in frontmatter
        and "nom" not in frontmatter
    ):
        frontmatter[withheld_title_key] = _derive_safe_n1_title(entity_type, entity_id)

    for key, val in level_fields.items():
        frontmatter[key] = _normalize_yaml_safe(val)

    body_md = "\n".join(sentences).strip()
    frontmatter["resume"] = synthesize_facet_resume(
        entity_type=entity_type,
        level=level,
        level_frontmatter=frontmatter,
        level_body=body_md,
    )
    raw_md = serialize_markdown(frontmatter, body_md)
    return ProposedFacet(
        entity_id=entity_id,
        entity_type=entity_type,
        niveau=level,
        frontmatter=frontmatter,
        body_md=body_md,
        raw_md=raw_md,
        target_path=_build_target_path(entity_type, entity_id),
    )


def enforce_facet_guardrails(raw_candidate: dict[str, Any]) -> list[ProposedFacet]:
    """Deterministically partition a candidate entity dict into level-isolated `ProposedFacet`s.

    Even if a caller or LLM falsely declares ``niveau: 1``, sensitive fields (e.g. ``budget``,
    ``montant``, ``arbitrage``, unknown custom fields) and sensitive body/summary sentences are
    forced into their required minimum level (defaulting unknown fields and unclassified facts
    without explicit safe public fields to ``DEFAULT_FALLBACK_LEVEL = 3``).
    """
    if not isinstance(raw_candidate, dict):
        raise TypeError(
            f"Candidate entity must be a dict, got {type(raw_candidate).__name__}."
        )

    raw_type = raw_candidate.get("type")
    if not isinstance(raw_type, str) or raw_type not in ENTITY_TYPES:
        raise ValueError(
            f"Invalid candidate entity type {raw_type!r}; expected one of {', '.join(ENTITY_TYPES)}."
        )
    entity_type = raw_type
    entity_id = _normalize_entity_id(entity_type, raw_candidate)

    raw_niveau = raw_candidate.get("niveau")
    claimed_level = (
        raw_niveau
        if type(raw_niveau) is int and raw_niveau in VALID_LEVELS
        else DEFAULT_FALLBACK_LEVEL
    )

    body_raw = raw_candidate.get("body_md")
    if body_raw is None:
        body_raw = raw_candidate.get("body")
    body_text = str(body_raw).strip() if isinstance(body_raw, str) else ""

    raw_resume = raw_candidate.get("resume")
    resume_text = str(raw_resume).strip() if isinstance(raw_resume, str) else ""

    # Hard anti-leak rule: `contribution` entities are always level 3 in their entirety.
    if entity_type == "contribution":
        core_fields: dict[str, Any] = {}
        l3_fields: dict[str, Any] = {}
        l3_sentences = split_sentences(body_text)
        for key, value in raw_candidate.items():
            if key in _CORE_IDENTITY_FIELDS:
                continue
            normalized_val = _normalize_yaml_safe(value)
            if key in _DATE_FIELDS and not _is_valid_iso_date(normalized_val):
                l3_sentences.append(f"{key} : {normalized_val}")
                continue
            if key in _COPYABLE_CORE_FIELDS:
                core_fields[key] = normalized_val
            else:
                l3_fields[key] = normalized_val

        if resume_text and not any(resume_text in sent for sent in l3_sentences):
            l3_sentences.append(resume_text)

        return [
            _build_facet(
                entity_id=entity_id,
                entity_type=entity_type,
                level=3,
                core_fields=core_fields,
                level_fields=l3_fields,
                sentences=l3_sentences,
            )
        ]

    core_fields = {}
    withheld_title_key: str | None = None
    level_fm: dict[int, dict[str, Any]] = {1: {}, 2: {}, 3: {}}
    level_sentences: dict[int, list[str]] = {1: [], 2: [], 3: []}

    for key, raw_value in raw_candidate.items():
        if key in _CORE_IDENTITY_FIELDS:
            continue
        value = _normalize_yaml_safe(raw_value)
        if value is None:
            continue

        if key in _DATE_FIELDS and not _is_valid_iso_date(value):
            level_sentences[DEFAULT_FALLBACK_LEVEL].append(f"{key} : {value}")
            continue

        if key in _COPYABLE_CORE_FIELDS:
            if key in ("titre", "nom"):
                if contains_level3_marker(str(value)):
                    level_fm[3][key] = value
                    withheld_title_key = key
                elif contains_level2_marker(str(value)):
                    level_fm[max(claimed_level, 2)][key] = value
                    withheld_title_key = key
                else:
                    core_fields[key] = value
            else:
                core_fields[key] = value
            continue

        req_lvl = max(claimed_level, compute_required_field_level(entity_type, key, value))
        level_fm[req_lvl][key] = value

    # Determine fallback level for unclassified prose sentences.
    has_explicit_safe_public_fields = bool(level_fm[1])
    if has_explicit_safe_public_fields and claimed_level in (1, 2):
        default_text_level = claimed_level
    elif bool(level_fm[2]) and claimed_level == 2:
        default_text_level = 2
    else:
        default_text_level = DEFAULT_FALLBACK_LEVEL

    seen_sentences: set[str] = set()
    for sent in split_sentences(body_text):
        lvl = classify_text_level(sent, default_level=default_text_level)
        if sent not in seen_sentences:
            level_sentences[lvl].append(sent)
            seen_sentences.add(sent)

    # Never copy candidate's raw `resume` blindly into level 1/2: re-classify it per sentence.
    if resume_text:
        for sent in split_sentences(resume_text):
            if any(sent in existing for existing in seen_sentences):
                continue
            lvl = classify_text_level(sent, default_level=default_text_level)
            level_sentences[lvl].append(sent)
            seen_sentences.add(sent)

    # Preserve sourcing on level-2/3 `personne` facets if provided.
    person_sources = level_fm[2].get("sources") or level_fm[3].get("sources")
    if (
        entity_type == "personne"
        and person_sources
        and (level_fm[3] or level_sentences[3])
        and "sources" not in level_fm[3]
    ):
        level_fm[3]["sources"] = person_sources

    facets: list[ProposedFacet] = []
    for level in VALID_LEVELS:
        if not level_fm[level] and not level_sentences[level]:
            continue
        facets.append(
            _build_facet(
                entity_id=entity_id,
                entity_type=entity_type,
                level=level,
                core_fields=core_fields,
                level_fields=level_fm[level],
                sentences=level_sentences[level],
                withheld_title_key=withheld_title_key,
            )
        )

    if not facets:
        facets.append(
            _build_facet(
                entity_id=entity_id,
                entity_type=entity_type,
                level=DEFAULT_FALLBACK_LEVEL,
                core_fields=core_fields,
                level_fields={},
                sentences=[],
                withheld_title_key=withheld_title_key,
            )
        )

    return facets
