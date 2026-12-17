"""Markdown + YAML frontmatter parser and entity reference extractor."""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from schemas.db_contract import RELATION_FIELDS

_WIKILINK_RE = re.compile(r"\[\[([^\[\]\n]+?)\]\]")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


class ParseError(ValueError):
    """Raised when a Markdown document lacks valid YAML frontmatter."""


@dataclass(frozen=True)
class EntityReference:
    """Reference to another entity extracted from frontmatter or body wikilinks."""

    target_id: str
    source_kind: Literal["frontmatter", "wikilink"]
    field: str | None = None
    line: int | None = None


@dataclass(frozen=True)
class ParsedDocument:
    """Parsed Markdown entity document with normalized YAML frontmatter and extracted references."""

    path: Path
    raw_text: str
    frontmatter: dict[str, Any]
    body: str
    references: tuple[EntityReference, ...]


def _normalize_yaml_value(value: Any) -> Any:
    """Recursively convert YAML date/datetime objects into ISO-8601 strings."""
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, dict):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ParseError(
                    f"Frontmatter mapping keys must be strings, got {type(key).__name__}: {key!r}."
                )
            normalized[key] = _normalize_yaml_value(item)
        return normalized
    if isinstance(value, list):
        return [_normalize_yaml_value(item) for item in value]
    return value


def _split_frontmatter(raw_text: str) -> tuple[str, str, int]:
    """Split a Markdown document into (yaml_block, body_text, body_start_line)."""
    cleaned = raw_text.lstrip("\ufeff")
    lines = cleaned.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ParseError("Document must start with a '---' YAML frontmatter delimiter.")

    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            closing_idx = idx
            break

    if closing_idx is None:
        raise ParseError("Missing closing '---' YAML frontmatter delimiter.")

    yaml_block = "\n".join(lines[1:closing_idx])
    body_text = "\n".join(lines[closing_idx + 1 :])
    return yaml_block, body_text, closing_idx + 2


def extract_wikilinks(body: str, *, start_line: int = 1) -> list[EntityReference]:
    """Extract ``[[type/slug]]`` wikilinks from Markdown body, skipping fenced code blocks."""
    refs: list[EntityReference] = []
    active_fence: str | None = None

    for offset, line in enumerate(body.splitlines()):
        line_no = start_line + offset
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if active_fence is None:
                active_fence = marker[0]
                continue
            if marker[0] == active_fence:
                active_fence = None
                continue

        if active_fence is not None:
            continue

        for match in _WIKILINK_RE.finditer(line):
            raw_target = match.group(1).split("|", 1)[0].strip()
            if raw_target:
                refs.append(
                    EntityReference(
                        target_id=raw_target,
                        source_kind="wikilink",
                        field=None,
                        line=line_no,
                    )
                )

    return refs


def extract_frontmatter_references(frontmatter: dict[str, Any]) -> list[EntityReference]:
    """Extract entity references from all ``RELATION_FIELDS`` in frontmatter."""
    refs: list[EntityReference] = []
    for field in RELATION_FIELDS:
        if field not in frontmatter:
            continue
        value = frontmatter[field]
        if isinstance(value, str):
            target = value.strip()
            if target:
                refs.append(
                    EntityReference(
                        target_id=target,
                        source_kind="frontmatter",
                        field=field,
                    )
                )
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    target = item.strip()
                    if target:
                        refs.append(
                            EntityReference(
                                target_id=target,
                                source_kind="frontmatter",
                                field=field,
                            )
                        )
    return refs


def parse_markdown_text(raw_text: str, path: Path | None = None) -> ParsedDocument:
    """Parse Markdown text with YAML frontmatter into a ``ParsedDocument``."""
    doc_path = path if path is not None else Path("<memory>")
    yaml_block, body, body_start_line = _split_frontmatter(raw_text)

    try:
        loaded = yaml.safe_load(yaml_block)
    except yaml.YAMLError as exc:
        raise ParseError(f"Invalid YAML frontmatter: {exc}") from exc

    if loaded is None:
        raise ParseError("YAML frontmatter is empty; expected a mapping.")
    if not isinstance(loaded, dict):
        raise ParseError(
            f"YAML frontmatter must be a mapping, got {type(loaded).__name__}."
        )

    frontmatter = _normalize_yaml_value(loaded)
    references = tuple(
        extract_frontmatter_references(frontmatter)
        + extract_wikilinks(body, start_line=body_start_line)
    )

    return ParsedDocument(
        path=doc_path,
        raw_text=raw_text,
        frontmatter=frontmatter,
        body=body,
        references=references,
    )


def parse_markdown_file(path: Path) -> ParsedDocument:
    """Read and parse a Markdown file from disk."""
    raw_text = path.read_text(encoding="utf-8")
    return parse_markdown_text(raw_text, path=path)
