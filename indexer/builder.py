"""Atomic per-level SQLite FTS5 index builder for Company Brain."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from indexer.embeddings import (
    EmbeddingProvider,
    get_embedding_provider_from_env,
    l2_normalize,
    pack_vector,
)
from indexer.github_projects import TaskRecord
from schemas.db_contract import (
    DEFAULT_FALLBACK_LEVEL,
    ENTITY_TYPES,
    RELATION_FIELDS,
    SQLITE_DDL,
)

logger = logging.getLogger(__name__)

VALID_LEVELS: tuple[int, ...] = (1, 2, 3)

_LEVEL_LABELS: dict[int, str] = {
    1: "Membres",
    2: "Leaders",
    3: "Exécutif",
}

_INACTIVE_PROJECT_STATUSES: frozenset[str] = frozenset(
    {
        "archive",
        "archivé",
        "archived",
        "termine",
        "terminé",
        "done",
        "completed",
        "cloture",
        "clôturé",
        "closed",
        "annule",
        "annulé",
        "cancelled",
        "canceled",
    }
)

_ENTITY_TYPE_PATTERN = "|".join(re.escape(t) for t in ENTITY_TYPES)
_WIKILINK_RE = re.compile(
    rf"\[\[(({_ENTITY_TYPE_PATTERN})/[a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._-]+)*)(?:\|[^\]]*)?\]\]"
)
_WRAPPED_LINK_RE = re.compile(r"^\[\[(.+?)(?:\|[^\]]*)?\]\]$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")

_BUILD_LOCKS_GUARD = threading.Lock()
_BUILD_LOCKS: dict[tuple[str, int], threading.Lock] = {}


class LevelMismatchError(ValueError):
    """Raised in strict mode when a document's `niveau` does not match the target DB level."""


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    """Validated Markdown + YAML frontmatter entity ready for SQLite insertion."""

    id: str
    type: str
    niveau: int
    date: str | None
    title: str
    resume: str
    frontmatter: dict[str, Any]
    frontmatter_json: str
    frontmatter_text: str
    body_md: str
    raw_md: str
    source_path: str


@dataclass(frozen=True, slots=True)
class BuildResult:
    """Summary metadata returned after building a level's SQLite index."""

    level: int
    db_path: Path
    entity_count: int
    edge_count: int
    task_count: int
    built_at: str
    skipped_files: tuple[str, ...] = ()


def _get_build_lock(output_dir: Path, level: int) -> threading.Lock:
    key = (str(output_dir.resolve()), level)
    with _BUILD_LOCKS_GUARD:
        lock = _BUILD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _BUILD_LOCKS[key] = lock
        return lock


def _normalize_yaml_value(value: Any) -> Any:
    """Recursively convert YAML values (including date/datetime) into JSON-safe types."""
    if isinstance(value, dt.datetime):
        return value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _normalize_yaml_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_yaml_value(item) for item in value]
    return value


def parse_frontmatter(raw_md: str, *, source_path: str = "<memory>") -> tuple[dict[str, Any], str]:
    """Split and parse YAML frontmatter (`--- ... ---`) and Markdown body."""
    cleaned = raw_md.lstrip("\ufeff")
    lines = cleaned.splitlines(keepends=True)

    if not lines or lines[0].rstrip("\r\n") != "---":
        raise ValueError(f"Missing YAML frontmatter opening delimiter '---' in {source_path}")

    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].rstrip("\r\n") == "---":
            closing_idx = idx
            break

    if closing_idx is None:
        raise ValueError(f"Missing YAML frontmatter closing delimiter '---' in {source_path}")

    yaml_block = "".join(lines[1:closing_idx])
    body_md = "".join(lines[closing_idx + 1 :]).lstrip("\r\n")

    try:
        loaded = yaml.safe_load(yaml_block)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML frontmatter in {source_path}: {exc}") from exc

    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise TypeError(
            f"YAML frontmatter in {source_path} must be a mapping, got {type(loaded).__name__}"
        )

    normalized = _normalize_yaml_value(loaded)
    assert isinstance(normalized, dict)
    return normalized, body_md


def flatten_frontmatter_text(frontmatter: Mapping[str, Any]) -> str:
    """Flatten scalar string/number/list values from frontmatter for FTS5 search.

    Excludes internal keys (`id`, `type`, `niveau`) so structural metadata does not
    pollute full-text search results.
    """
    excluded = {"id", "type", "niveau"}
    parts: list[str] = []

    def _collect(value: Any) -> None:
        if value is None or isinstance(value, bool):
            return
        if isinstance(value, (str, int, float)):
            text = str(value).strip()
            if text:
                parts.append(text)
        elif isinstance(value, list):
            for item in value:
                _collect(item)
        elif isinstance(value, dict):
            for nested_val in value.values():
                _collect(nested_val)

    for key, value in frontmatter.items():
        if key in excluded:
            continue
        _collect(value)

    return " ".join(parts)


def _resolve_title(frontmatter: Mapping[str, Any], entity_id: str) -> str:
    for key in ("titre", "nom", "id"):
        val = frontmatter.get(key)
        if val is not None:
            text = str(val).strip()
            if text:
                return text
    return entity_id


def _resolve_date(frontmatter: Mapping[str, Any]) -> str | None:
    for key in ("date", "echeance", "date_versement"):
        val = frontmatter.get(key)
        if val is not None:
            text = str(val).strip()
            if text:
                return text
    return None


def parse_markdown_file(path: Path, repo_dir: Path) -> ParsedDocument:
    """Read and parse a single Markdown entity file relative to `repo_dir`."""
    rel_path = path.relative_to(repo_dir).as_posix()
    raw_md = path.read_text(encoding="utf-8")
    frontmatter, body_md = parse_frontmatter(raw_md, source_path=rel_path)

    raw_id = frontmatter.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValueError(f"Missing or invalid required frontmatter 'id' in {rel_path}")
    entity_id = raw_id.strip()

    raw_type = frontmatter.get("type")
    if not isinstance(raw_type, str) or raw_type not in ENTITY_TYPES:
        raise ValueError(
            f"Invalid frontmatter 'type' {raw_type!r} in {rel_path}; expected one of {ENTITY_TYPES}"
        )

    raw_niveau = frontmatter.get("niveau")
    if isinstance(raw_niveau, bool) or not isinstance(raw_niveau, int) or raw_niveau not in VALID_LEVELS:
        raise ValueError(
            f"Invalid frontmatter 'niveau' {raw_niveau!r} in {rel_path}; expected 1, 2, or 3"
        )

    resume_raw = frontmatter.get("resume")
    resume = str(resume_raw).strip() if resume_raw is not None else ""

    title = _resolve_title(frontmatter, entity_id)
    date = _resolve_date(frontmatter)
    frontmatter_json = json.dumps(frontmatter, ensure_ascii=False, sort_keys=True)
    frontmatter_text = flatten_frontmatter_text(frontmatter)

    return ParsedDocument(
        id=entity_id,
        type=raw_type,
        niveau=raw_niveau,
        date=date,
        title=title,
        resume=resume,
        frontmatter=frontmatter,
        frontmatter_json=frontmatter_json,
        frontmatter_text=frontmatter_text,
        body_md=body_md,
        raw_md=raw_md,
        source_path=rel_path,
    )


def _iter_entity_markdown_files(repo_dir: Path) -> list[Path]:
    """Recursively find all entity `.md` files in `repo_dir`, skipping README.md and dot-paths."""
    discovered: list[Path] = []
    for path in repo_dir.rglob("*.md"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(repo_dir).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        if path.name.lower() == "readme.md":
            continue
        discovered.append(path)
    discovered.sort(key=lambda p: p.relative_to(repo_dir).as_posix())
    return discovered


def _normalize_relation_target(raw_target: Any) -> str | None:
    if raw_target is None or isinstance(raw_target, (bool, dict, list)):
        return None
    text = str(raw_target).strip()
    if not text:
        return None
    wrapped = _WRAPPED_LINK_RE.match(text)
    if wrapped:
        text = wrapped.group(1).strip()
    return text or None


def _iter_non_fenced_lines(body_md: str) -> list[str]:
    """Return Markdown lines outside fenced code blocks (``` or ~~~)."""
    lines: list[str] = []
    active_char: str | None = None
    active_len = 0

    for line in body_md.splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if active_char is None:
                active_char = marker[0]
                active_len = len(marker)
                continue
            if (
                marker[0] == active_char
                and len(marker) >= active_len
                and not line[fence_match.end() :].strip()
            ):
                active_char = None
                active_len = 0
                continue

        if active_char is not None:
            continue

        lines.append(line)

    return lines


def extract_edges(doc: ParsedDocument) -> list[tuple[str, str, str, int]]:
    """Extract deduplicated `(source_id, target_id, relation, niveau)` graph edges."""
    seen: set[tuple[str, str, str, int]] = set()

    for field in RELATION_FIELDS:
        raw_val = doc.frontmatter.get(field)
        if raw_val is None:
            continue
        items = raw_val if isinstance(raw_val, list) else [raw_val]
        for item in items:
            target_id = _normalize_relation_target(item)
            if target_id:
                seen.add((doc.id, target_id, field, doc.niveau))

    for line in _iter_non_fenced_lines(doc.body_md):
        for match in _WIKILINK_RE.finditer(line):
            target_id = match.group(1).strip()
            if target_id:
                seen.add((doc.id, target_id, "wikilink", doc.niveau))

    return sorted(seen)


def _normalize_task_item(raw: Mapping[str, Any], *, default_niveau: int) -> TaskRecord:
    task_id = str(raw.get("task_id") or raw.get("id") or "").strip()
    projet_id = str(raw.get("projet_id") or "").strip()
    title = str(raw.get("title") or "").strip()
    status = str(raw.get("status") or "Todo").strip() or "Todo"

    if not task_id or not projet_id or not title:
        raise ValueError(
            f"Task record must include non-empty task_id, projet_id, and title; got {dict(raw)!r}"
        )

    raw_niveau = raw.get("niveau")
    if raw_niveau is None:
        niveau = default_niveau
    elif isinstance(raw_niveau, bool) or not isinstance(raw_niveau, int) or raw_niveau not in VALID_LEVELS:
        raise ValueError(f"Invalid task niveau {raw_niveau!r} for task {task_id!r}")
    else:
        niveau = raw_niveau

    assignee_raw = raw.get("assignee")
    assignee = str(assignee_raw).strip() if assignee_raw is not None and str(assignee_raw).strip() else None

    due_date_raw = raw.get("due_date")
    due_date = str(due_date_raw).strip() if due_date_raw is not None and str(due_date_raw).strip() else None

    url_raw = raw.get("url")
    url = str(url_raw).strip() if url_raw is not None and str(url_raw).strip() else None

    return TaskRecord(
        task_id=task_id,
        projet_id=projet_id,
        title=title,
        status=status,
        assignee=assignee,
        due_date=due_date,
        url=url,
        niveau=niveau,
    )


def load_tasks_json(repo_dir: Path, level: int) -> list[TaskRecord]:
    """Load optional `tasks.json` from `repo_dir`, keeping only tasks for `level`."""
    tasks_file = repo_dir / "tasks.json"
    if not tasks_file.is_file():
        return []

    try:
        payload = json.loads(tasks_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {tasks_file}: {exc}") from exc

    if isinstance(payload, dict):
        raw_items = payload.get("tasks", [])
    elif isinstance(payload, list):
        raw_items = payload
    else:
        raise TypeError(f"tasks.json in {repo_dir} must be a list or an object with 'tasks'")

    if not isinstance(raw_items, list):
        raise TypeError(f"'tasks' in {tasks_file} must be a list")

    records: list[TaskRecord] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            raise TypeError(f"Each task entry in {tasks_file} must be an object")
        record = _normalize_task_item(item, default_niveau=DEFAULT_FALLBACK_LEVEL)
        if record["niveau"] == level:
            records.append(record)
    return records


def _truncate_text(text: str, limit: int = 160) -> str:
    single_line = " ".join(text.split())
    if len(single_line) <= limit:
        return single_line
    return single_line[: limit - 1].rstrip() + "…"


def _format_index_entry(
    doc: ParsedDocument,
    *,
    task_counts: Mapping[str, int] | None = None,
) -> str:
    details: list[str] = []
    statut = doc.frontmatter.get("statut")
    if statut is not None and str(statut).strip():
        details.append(f"statut: {str(statut).strip()}")
    if doc.date:
        details.append(doc.date)
    if doc.type == "projet" and task_counts:
        count = task_counts.get(doc.id, 0)
        if count > 0:
            details.append(f"{count} tâche{'s' if count > 1 else ''}")

    suffix = f" ({', '.join(details)})" if details else ""
    summary = _truncate_text(doc.resume) if doc.resume else ""
    if summary:
        return f"- `{doc.id}` — **{doc.title}**{suffix} : {summary}"
    return f"- `{doc.id}` — **{doc.title}**{suffix}"


def generate_index_markdown(
    level: int,
    docs: Sequence[ParsedDocument],
    tasks: Sequence[TaskRecord] | None = None,
) -> str:
    """Build a compact, level-isolated Markdown INDEX summary strictly from `docs`."""
    label = _LEVEL_LABELS.get(level, f"Niveau {level}")

    task_counts: dict[str, int] = {}
    if tasks:
        for task in tasks:
            if task["niveau"] == level:
                pid = task["projet_id"]
                task_counts[pid] = task_counts.get(pid, 0) + 1

    projets = [
        d
        for d in docs
        if d.type == "projet"
        and str(d.frontmatter.get("statut") or "").strip().lower() not in _INACTIVE_PROJECT_STATUSES
    ]
    projets.sort(key=lambda d: (d.date or "9999-99-99", d.id))

    evenements = [d for d in docs if d.type == "evenement"]
    evenements.sort(key=lambda d: (d.date or "", d.id), reverse=True)

    decisions_reunions = [d for d in docs if d.type in ("decision", "reunion")]
    decisions_reunions.sort(key=lambda d: (d.date or "", d.id), reverse=True)

    personnes_orgs = [d for d in docs if d.type in ("personne", "organisation")]
    personnes_orgs.sort(key=lambda d: (d.type, d.title.lower(), d.id))

    lines: list[str] = [
        f"# INDEX — Niveau {level} ({label})",
        "",
        f"_Entités indexées : {len(docs)}_",
        "",
        "## Projets actifs",
    ]
    if projets:
        lines.extend(_format_index_entry(d, task_counts=task_counts) for d in projets[:20])
    else:
        lines.append("_Aucun projet actif._")

    lines.extend(["", "## Événements à venir / récents"])
    if evenements:
        lines.extend(_format_index_entry(d) for d in evenements[:15])
    else:
        lines.append("_Aucun événement._")

    lines.extend(["", "## Décisions et réunions récentes"])
    if decisions_reunions:
        lines.extend(_format_index_entry(d) for d in decisions_reunions[:15])
    else:
        lines.append("_Aucune décision ou réunion._")

    lines.extend(["", "## Personnes et organisations clés"])
    if personnes_orgs:
        lines.extend(_format_index_entry(d) for d in personnes_orgs[:25])
    else:
        lines.append("_Aucune personne ou organisation._")

    return "\n".join(lines) + "\n"


def _cleanup_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()


def rebuild_level(
    level: int,
    repo_dir: Path | str,
    output_dir: Path | str,
    *,
    strict: bool = True,
    tasks: Sequence[TaskRecord] | None = None,
    embedding_provider: EmbeddingProvider | None = None,
) -> BuildResult:
    """Atomically rebuild `n{level}.db` from `repo_dir` into `output_dir`.

    When `strict=True` (default), raises `LevelMismatchError` (subclass of `ValueError`)
    if any Markdown document declares `niveau != level`. When `strict=False`, mismatched
    documents are skipped and never written to the index.
    """
    if level not in VALID_LEVELS:
        raise ValueError(f"Invalid level {level!r}; expected one of {VALID_LEVELS}")

    repo_path = Path(repo_dir)
    if not repo_path.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {repo_path}")

    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    docs: list[ParsedDocument] = []
    seen_ids: dict[str, str] = {}
    skipped_files: list[str] = []

    for md_path in _iter_entity_markdown_files(repo_path):
        doc = parse_markdown_file(md_path, repo_path)
        if doc.niveau != level:
            msg = (
                f"Level mismatch in {doc.source_path}: document {doc.id!r} has "
                f"niveau={doc.niveau}, expected niveau={level}"
            )
            if strict:
                raise LevelMismatchError(msg)
            logger.warning("Skipping mismatched document: %s", msg)
            skipped_files.append(doc.source_path)
            continue

        if doc.id in seen_ids:
            raise ValueError(
                f"Duplicate entity id {doc.id!r} in {doc.source_path} and {seen_ids[doc.id]}"
            )
        seen_ids[doc.id] = doc.source_path
        docs.append(doc)

    # Collect edges strictly from validated documents of this level.
    all_edges_set: set[tuple[str, str, str, int]] = set()
    for doc in docs:
        all_edges_set.update(extract_edges(doc))
    all_edges = sorted(all_edges_set)

    # Merge local tasks.json (if present) and passed tasks, keeping strictly level == task.niveau.
    merged_tasks: dict[str, TaskRecord] = {}
    for local_task in load_tasks_json(repo_path, level):
        merged_tasks[local_task["task_id"]] = local_task

    if tasks:
        for raw_task in tasks:
            normalized_task = _normalize_task_item(
                raw_task,
                default_niveau=DEFAULT_FALLBACK_LEVEL,
            )
            if normalized_task["niveau"] == level:
                merged_tasks[normalized_task["task_id"]] = normalized_task

    level_tasks = sorted(merged_tasks.values(), key=lambda t: (t["projet_id"], t["task_id"]))

    built_at = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_markdown = generate_index_markdown(level, docs, level_tasks)

    # Compute embeddings strictly from THIS level's validated documents before opening SQLite.
    provider = (
        embedding_provider if embedding_provider is not None else get_embedding_provider_from_env()
    )
    embedding_rows: list[tuple[str, str, int, bytes]] = []
    if docs:
        embedding_texts = [
            f"{doc.title}\n{doc.resume}\n{doc.body_md}\n{doc.frontmatter_text}" for doc in docs
        ]
        vectors = provider.embed_texts(embedding_texts)
        if len(vectors) != len(docs):
            raise ValueError(
                f"Embedding provider returned {len(vectors)} vectors for {len(docs)} documents."
            )
        embedding_dim = len(vectors[0])
        if embedding_dim <= 0:
            raise ValueError("Embedding provider returned empty vectors.")
        for doc, raw_vec in zip(docs, vectors, strict=True):
            if len(raw_vec) != embedding_dim:
                raise ValueError(
                    f"Embedding vector dimension mismatch for {doc.id!r}: "
                    f"{len(raw_vec)} != {embedding_dim}"
                )
            norm_vec = l2_normalize(raw_vec)
            embedding_rows.append(
                (doc.id, provider.model_name, embedding_dim, pack_vector(norm_vec))
            )
    else:
        embedding_dim = provider.dim

    meta_rows = [
        ("level", str(level)),
        ("built_at", built_at),
        ("entity_count", str(len(docs))),
        ("index_markdown", index_markdown),
        ("embedding_model", provider.model_name),
        ("embedding_dim", str(embedding_dim)),
    ]

    entity_rows = [
        (
            doc.id,
            doc.type,
            doc.niveau,
            doc.date,
            doc.title,
            doc.resume,
            doc.frontmatter_json,
            doc.body_md,
            doc.raw_md,
            doc.source_path,
        )
        for doc in docs
    ]

    fts_rows = [
        (
            doc.id,
            doc.type,
            doc.title,
            doc.resume,
            doc.body_md,
            doc.frontmatter_text,
        )
        for doc in docs
    ]

    task_rows = [
        (
            task["task_id"],
            task["projet_id"],
            task["title"],
            task["status"],
            task["assignee"],
            task["due_date"],
            task["url"],
            task["niveau"],
        )
        for task in level_tasks
    ]

    lock = _get_build_lock(out_path, level)
    with lock:
        tmp_path = out_path / f"n{level}.db.tmp-{os.getpid()}"
        final_path = out_path / f"n{level}.db"

        if tmp_path.exists():
            tmp_path.unlink()
        _cleanup_sidecars(tmp_path)

        conn = sqlite3.connect(str(tmp_path))
        try:
            conn.executescript(SQLITE_DDL)

            with conn:
                conn.executemany(
                    "INSERT INTO meta (key, value) VALUES (?, ?)",
                    meta_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO entities (
                        id, type, niveau, date, title, resume,
                        frontmatter_json, body_md, raw_md, source_path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    entity_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO edges (source_id, target_id, relation, niveau)
                    VALUES (?, ?, ?, ?)
                    """,
                    all_edges,
                )
                conn.executemany(
                    """
                    INSERT INTO tasks (
                        task_id, projet_id, title, status,
                        assignee, due_date, url, niveau
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    task_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO entities_fts (
                        id, type, title, resume, body_md, frontmatter_text
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    fts_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO entity_embeddings (id, model, dim, vector_blob)
                    VALUES (?, ?, ?, ?)
                    """,
                    embedding_rows,
                )
                conn.execute("INSERT INTO entities_fts(entities_fts) VALUES('optimize')")

            # Switch to DELETE journal mode so gateway can open `mode=ro` on read-only dirs
            # without needing write access for `-wal` / `-shm` sidecar files.
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.execute("PRAGMA journal_mode = DELETE;")
            conn.close()
        except Exception:
            conn.close()
            if tmp_path.exists():
                tmp_path.unlink()
            _cleanup_sidecars(tmp_path)
            raise

        _cleanup_sidecars(tmp_path)
        os.replace(tmp_path, final_path)
        _cleanup_sidecars(final_path)

    return BuildResult(
        level=level,
        db_path=final_path,
        entity_count=len(docs),
        edge_count=len(all_edges),
        task_count=len(level_tasks),
        built_at=built_at,
        skipped_files=tuple(skipped_files),
    )


def rebuild_all(
    repo_dirs: Mapping[int, Path | str],
    output_dir: Path | str,
    *,
    strict: bool = True,
    tasks: Sequence[TaskRecord] | None = None,
    embedding_provider: EmbeddingProvider | None = None,
) -> dict[int, BuildResult]:
    """Rebuild all configured levels in ascending order (1, 2, 3)."""
    results: dict[int, BuildResult] = {}
    for level in sorted(repo_dirs):
        results[level] = rebuild_level(
            level=level,
            repo_dir=repo_dirs[level],
            output_dir=output_dir,
            strict=strict,
            tasks=tasks,
            embedding_provider=embedding_provider,
        )
    return results
