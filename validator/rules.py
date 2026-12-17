"""Validation rules for YAML schemas, field security levels, links, sourcing, and RGPD."""

from __future__ import annotations

import datetime
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from schemas.db_contract import ENTITY_TYPES
from schemas.loader import get_field_min_level, get_validator
from validator.parser import ParsedDocument, ParseError, parse_markdown_file
from validator.rgpd import scan_document

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_FIELDS: tuple[str, ...] = ("date", "date_fin", "echeance", "date_versement")


@dataclass(frozen=True)
class ValidationIssue:
    """Single validation diagnostic emitted for a Markdown document."""

    path: str
    level: int | None
    rule: str
    field: str | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the diagnostic to a JSON-compatible dictionary."""
        return {
            "path": self.path,
            "level": self.level,
            "rule": self.rule,
            "field": self.field,
            "message": self.message,
        }


@dataclass(frozen=True)
class ValidationReport:
    """Aggregate validation result across one or more level directories."""

    valid: bool
    checked_files: int
    levels: dict[int, str]
    issues: tuple[ValidationIssue, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the validation report to a JSON-compatible dictionary."""
        return {
            "valid": self.valid,
            "checked_files": self.checked_files,
            "levels": {str(level): path for level, path in sorted(self.levels.items())},
            "errors": [issue.to_dict() for issue in self.issues],
            "error_count": len(self.issues),
        }


def _is_valid_iso_date(value: Any) -> bool:
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _discover_markdown_files(directory: Path) -> list[Path]:
    """Return all non-hidden Markdown files under ``directory`` in deterministic order."""
    files: list[Path] = []
    for path in sorted(directory.rglob("*.md")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(directory).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        files.append(path)
    return files


def _validate_single_document(
    doc: ParsedDocument,
    *,
    repo_level: int,
    allowed_email_domains: tuple[str, ...],
) -> list[ValidationIssue]:
    """Run all single-document rules (schema, resume, level, field levels, sourcing, RGPD)."""
    issues: list[ValidationIssue] = []
    path_str = str(doc.path)
    fm = doc.frontmatter

    # RGPD scan runs regardless of schema errors so PII leaks are always surfaced.
    for finding in scan_document(doc, allowed_email_domains=allowed_email_domains):
        issues.append(
            ValidationIssue(
                path=path_str,
                level=repo_level,
                rule="rgpd",
                field=finding.location,
                message=finding.message,
            )
        )

    # Repo level alignment check (Rule c).
    doc_niveau = fm.get("niveau")
    if type(doc_niveau) is not int or doc_niveau != repo_level:
        issues.append(
            ValidationIssue(
                path=path_str,
                level=repo_level,
                rule="level_mismatch",
                field="niveau",
                message=(
                    f"Document in level-{repo_level} directory must declare "
                    f"niveau={repo_level}, got {doc_niveau!r}."
                ),
            )
        )

    # Entity type & JSON Schema check (Rule a).
    doc_type = fm.get("type")
    if not isinstance(doc_type, str) or doc_type not in ENTITY_TYPES:
        issues.append(
            ValidationIssue(
                path=path_str,
                level=repo_level,
                rule="schema",
                field="type",
                message=(
                    f"Invalid or missing entity 'type' {doc_type!r}; "
                    f"expected one of {', '.join(ENTITY_TYPES)}."
                ),
            )
        )
        return issues

    validator = get_validator(doc_type)
    schema_errors = sorted(
        validator.iter_errors(fm),
        key=lambda err: (list(err.absolute_path), err.message),
    )
    for err in schema_errors:
        err_field = ".".join(str(part) for part in err.absolute_path) or None
        issues.append(
            ValidationIssue(
                path=path_str,
                level=repo_level,
                rule="schema",
                field=err_field,
                message=f"Schema validation error: {err.message}",
            )
        )

    # Strict calendar-date check on ISO date fields.
    for date_field in _DATE_FIELDS:
        if (
            date_field in fm
            and isinstance(fm[date_field], str)
            and _ISO_DATE_RE.match(fm[date_field])
            and not _is_valid_iso_date(fm[date_field])
        ):
            issues.append(
                ValidationIssue(
                    path=path_str,
                    level=repo_level,
                    rule="schema",
                    field=date_field,
                    message=f"Invalid calendar date in '{date_field}': {fm[date_field]!r}.",
                )
            )

    # Resume word count check (Rule b).
    resume = fm.get("resume")
    if isinstance(resume, str):
        stripped = resume.strip()
        if not stripped:
            issues.append(
                ValidationIssue(
                    path=path_str,
                    level=repo_level,
                    rule="resume_length",
                    field="resume",
                    message="'resume' must not be empty or whitespace-only.",
                )
            )
        else:
            word_count = len(stripped.split())
            if word_count > 50:
                issues.append(
                    ValidationIssue(
                        path=path_str,
                        level=repo_level,
                        rule="resume_length",
                        field="resume",
                        message=f"'resume' exceeds 50-word limit ({word_count} words).",
                    )
                )

    # Field security-level check (Rule d).
    effective_level = (
        min(repo_level, doc_niveau)
        if type(doc_niveau) is int and doc_niveau in (1, 2, 3)
        else repo_level
    )
    for field_name in fm:
        min_level = get_field_min_level(doc_type, field_name)
        if min_level > effective_level:
            issues.append(
                ValidationIssue(
                    path=path_str,
                    level=repo_level,
                    rule="field_min_level",
                    field=field_name,
                    message=(
                        f"Field '{field_name}' requires minimum level {min_level} "
                        f"and cannot appear in a level-{effective_level} document."
                    ),
                )
            )

    # Decision date & Person fact sourcing rules (Rule f).
    if (
        doc_type == "decision"
        and not _is_valid_iso_date(fm.get("date"))
        and not any(i.field == "date" and i.rule == "schema" for i in issues)
    ):
        issues.append(
            ValidationIssue(
                path=path_str,
                level=repo_level,
                rule="decision_date",
                field="date",
                message="Every 'decision' document must include a valid YYYY-MM-DD 'date'.",
            )
        )

    if doc_type == "personne" and effective_level >= 2:
        has_operational_claims = any(
            field_name != "sources" and get_field_min_level("personne", field_name) >= 2
            for field_name in fm
        )
        if has_operational_claims or "sources" in fm:
            sources = fm.get("sources")
            if not isinstance(sources, list) or len(sources) == 0:
                issues.append(
                    ValidationIssue(
                        path=path_str,
                        level=repo_level,
                        rule="person_sourcing",
                        field="sources",
                        message=(
                            "Level-2/3 'personne' operational facts must cite non-empty 'sources'."
                        ),
                    )
                )
            if not _is_valid_iso_date(fm.get("date")):
                issues.append(
                    ValidationIssue(
                        path=path_str,
                        level=repo_level,
                        rule="person_sourcing",
                        field="date",
                        message="Level-2/3 'personne' operational facts must include a valid 'date'.",
                    )
                )

    return issues


def validate_directories(
    level_dirs: Mapping[int, Path],
    *,
    allowed_email_domains: Iterable[str] = (),
) -> ValidationReport:
    """Validate one or more level-designated directories and enforce cross-level link security."""
    if not level_dirs:
        raise ValueError("At least one level directory must be provided.")

    normalized_dirs: dict[int, Path] = {}
    for level, directory in sorted(level_dirs.items()):
        if level not in (1, 2, 3):
            raise ValueError(f"Invalid security level {level!r}; expected 1, 2, or 3.")
        resolved = Path(directory)
        if not resolved.exists() or not resolved.is_dir():
            raise FileNotFoundError(
                f"Directory for level {level} does not exist or is not a directory: {directory}"
            )
        normalized_dirs[level] = resolved

    allowed_domains = tuple(allowed_email_domains)
    issues: list[ValidationIssue] = []
    parsed_docs: list[tuple[int, ParsedDocument]] = []
    checked_files = 0

    for repo_level, directory in sorted(normalized_dirs.items()):
        for md_path in _discover_markdown_files(directory):
            checked_files += 1
            try:
                doc = parse_markdown_file(md_path)
            except (ParseError, OSError, UnicodeDecodeError) as exc:
                issues.append(
                    ValidationIssue(
                        path=str(md_path),
                        level=repo_level,
                        rule="yaml_syntax",
                        field=None,
                        message=str(exc),
                    )
                )
                continue

            parsed_docs.append((repo_level, doc))
            issues.extend(
                _validate_single_document(
                    doc,
                    repo_level=repo_level,
                    allowed_email_domains=allowed_domains,
                )
            )

    # Pass 2: Build global entity index across provided levels and validate link integrity / anti-leak.
    entity_levels: dict[str, set[int]] = {}
    seen_per_level: dict[tuple[int, str], Path] = {}

    for repo_level, doc in parsed_docs:
        entity_id = doc.frontmatter.get("id")
        if not isinstance(entity_id, str) or not entity_id.strip():
            continue
        key = (repo_level, entity_id)
        if key in seen_per_level:
            issues.append(
                ValidationIssue(
                    path=str(doc.path),
                    level=repo_level,
                    rule="duplicate_id",
                    field="id",
                    message=(
                        f"Duplicate entity id '{entity_id}' at level {repo_level} "
                        f"(already defined in {seen_per_level[key]})."
                    ),
                )
            )
        else:
            seen_per_level[key] = doc.path
        entity_levels.setdefault(entity_id, set()).add(repo_level)

    for repo_level, doc in parsed_docs:
        doc_niveau = doc.frontmatter.get("niveau")
        effective_doc_level = (
            min(repo_level, doc_niveau)
            if type(doc_niveau) is int and doc_niveau in (1, 2, 3)
            else repo_level
        )
        for ref in doc.references:
            target_levels = entity_levels.get(ref.target_id)
            loc_desc = (
                f"frontmatter field '{ref.field}'"
                if ref.source_kind == "frontmatter"
                else f"wikilink at line {ref.line}"
            )
            if not target_levels:
                issues.append(
                    ValidationIssue(
                        path=str(doc.path),
                        level=repo_level,
                        rule="broken_link",
                        field=ref.field,
                        message=f"Broken link to '{ref.target_id}' in {loc_desc}: entity not found.",
                    )
                )
                continue

            min_target_level = min(target_levels)
            if min_target_level > effective_doc_level:
                issues.append(
                    ValidationIssue(
                        path=str(doc.path),
                        level=repo_level,
                        rule="level_leak",
                        field=ref.field,
                        message=(
                            f"Anti-leak link violation: level-{effective_doc_level} document "
                            f"cannot link to '{ref.target_id}' "
                            f"(only exists at level {min_target_level}+) in {loc_desc}."
                        ),
                    )
                )

    return ValidationReport(
        valid=len(issues) == 0,
        checked_files=checked_files,
        levels={lvl: str(path) for lvl, path in normalized_dirs.items()},
        issues=tuple(issues),
    )
