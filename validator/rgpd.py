"""RGPD / personal-data detector for Markdown frontmatter and body."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from validator.parser import ParsedDocument

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+))(?![A-Za-z0-9._%+-])"
)

_SEP = r"[ \t\u00a0\u202f.-]"

# French national phone format: 01..09 followed by 8 digits (2-digit or 3-digit groupings,
# including Unicode NBSP/narrow NBSP, dots, hyphens, or spaces on the same line).
_FR_PHONE_RE = re.compile(
    rf"(?<![\dA-Za-zÀ-ÿ_./-])("
    rf"0[1-9](?:{_SEP}?\d{{2}}){{4}}"
    rf"|0[1-9]\d{{2}}{_SEP}\d{{3}}{_SEP}\d{{3}}"
    rf"|0[1-9]{_SEP}\d{{3}}{_SEP}\d{{3}}{_SEP}\d{{2}}"
    rf")(?![\dA-Za-zÀ-ÿ_/-])"
)

# International phone format: +<cc> or 00<cc> followed by 7..12 digits (with optional (0)).
_INTL_PHONE_RE = re.compile(
    rf"(?<![\dA-Za-zÀ-ÿ_./-])((?:\+|00{_SEP}?)[1-9]\d{{0,2}}(?:{_SEP}*\(0\))?(?:{_SEP}*\d){{7,12}})(?![\dA-Za-zÀ-ÿ_/-])"
)

# IBAN format: case-insensitive 2 country letters + 2 check digits + grouped/compact BBAN.
_IBAN_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Z]{2}\d{2}(?:[ \t\u00a0\u202f-]?[A-Z0-9]{4}){2,7}(?:[ \t\u00a0\u202f-]?[A-Z0-9]{1,4})?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RgpdFinding:
    """Single personal-data finding detected by the RGPD scanner."""

    category: Literal["email", "phone", "iban"]
    location: str
    masked_match: str
    message: str


def _normalize_allowed_domains(domains: Iterable[str]) -> frozenset[str]:
    normalized: set[str] = set()
    for domain in domains:
        for part in domain.split(","):
            cleaned = part.strip().lstrip("@").lower()
            if cleaned:
                normalized.add(cleaned)
    return frozenset(normalized)


def _mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    if len(local) <= 1:
        return f"*@{domain}"
    return f"{local[0]}***@{domain}"


def _mask_secret(value: str, *, keep_prefix: int = 4, keep_suffix: int = 2) -> str:
    compact = re.sub(r"\s+", " ", value.strip())
    if len(compact) <= keep_prefix + keep_suffix:
        return "*" * len(compact)
    return f"{compact[:keep_prefix]}***{compact[-keep_suffix:]}"


def _is_plausible_iban(candidate: str) -> bool:
    compact = re.sub(r"[\s-]+", "", candidate)
    if not (14 <= len(compact) <= 34):
        return False
    bban = compact[4:]
    digit_count = sum(ch.isdigit() for ch in bban)
    return digit_count >= 6


def _scan_line_phones(line: str, location: str) -> list[RgpdFinding]:
    """Find non-overlapping international and French phone numbers on a single line."""
    findings: list[RgpdFinding] = []
    seen_spans: list[tuple[int, int]] = []
    for pattern in (_INTL_PHONE_RE, _FR_PHONE_RE):
        for match in pattern.finditer(line):
            span = match.span(1)
            if any(not (span[1] <= s[0] or span[0] >= s[1]) for s in seen_spans):
                continue
            seen_spans.append(span)
            raw_phone = match.group(1)
            masked = _mask_secret(raw_phone, keep_prefix=3, keep_suffix=2)
            findings.append(
                RgpdFinding(
                    category="phone",
                    location=location,
                    masked_match=masked,
                    message=f"Personal data detected (phone {masked}) at {location}.",
                )
            )
    return findings


def scan_text(
    text: str,
    *,
    location_prefix: str = "body",
    allowed_email_domains: Iterable[str] = (),
) -> list[RgpdFinding]:
    """Scan a text block for emails, phone numbers, and IBANs."""
    findings: list[RgpdFinding] = []
    allowed_domains = _normalize_allowed_domains(allowed_email_domains)

    for line_idx, line in enumerate(text.splitlines(), start=1):
        location = f"{location_prefix}:{line_idx}" if location_prefix == "body" else location_prefix

        for match in _EMAIL_RE.finditer(line):
            email_addr = match.group(1)
            domain = match.group(2).lower()
            if domain in allowed_domains:
                continue
            masked = _mask_email(email_addr)
            findings.append(
                RgpdFinding(
                    category="email",
                    location=location,
                    masked_match=masked,
                    message=f"Personal data detected (email {masked}) at {location}.",
                )
            )

        findings.extend(_scan_line_phones(line, location))

        for match in _IBAN_RE.finditer(line):
            candidate = match.group(1)
            if not _is_plausible_iban(candidate):
                continue
            masked = _mask_secret(candidate, keep_prefix=4, keep_suffix=3)
            findings.append(
                RgpdFinding(
                    category="iban",
                    location=location,
                    masked_match=masked,
                    message=f"Personal data detected (IBAN {masked}) at {location}.",
                )
            )

    return findings


def _iter_frontmatter_strings(value: Any, prefix: str) -> Iterable[tuple[str, str]]:
    if isinstance(value, str):
        yield prefix, value
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            yield from _iter_frontmatter_strings(item, f"{prefix}[{idx}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield f"{prefix}.<key>", key
            yield from _iter_frontmatter_strings(item, f"{prefix}.{key}")


def scan_document(
    doc: ParsedDocument,
    *,
    allowed_email_domains: Iterable[str] = (),
) -> list[RgpdFinding]:
    """Scan both frontmatter values and Markdown body of a parsed document for personal data."""
    findings: list[RgpdFinding] = []
    allowed = tuple(allowed_email_domains)

    for field_path, text in _iter_frontmatter_strings(doc.frontmatter, "frontmatter"):
        findings.extend(
            scan_text(
                text,
                location_prefix=field_path,
                allowed_email_domains=allowed,
            )
        )

    # Also scan raw YAML frontmatter lines with both French and international phone regexes
    # so unquoted numeric scalars (e.g. 0612345678, 0612345670, 0033612345678, +33612345678)
    # that PyYAML coerces to int are still caught, while deduplicating against string matches.
    detected_phone_counts = Counter(
        finding.masked_match for finding in findings if finding.category == "phone"
    )
    cleaned_lines = doc.raw_text.lstrip("\ufeff").splitlines()
    if cleaned_lines and cleaned_lines[0].strip() == "---":
        for line_idx, line in enumerate(cleaned_lines[1:], start=2):
            if line.strip() == "---":
                break
            for phone_finding in _scan_line_phones(line, f"frontmatter:line:{line_idx}"):
                if detected_phone_counts[phone_finding.masked_match] > 0:
                    detected_phone_counts[phone_finding.masked_match] -= 1
                    continue
                findings.append(phone_finding)

    findings.extend(
        scan_text(
            doc.body,
            location_prefix="body",
            allowed_email_domains=allowed,
        )
    )
    return findings
