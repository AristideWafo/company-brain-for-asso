"""Shared constants and SQLite DDL contract between schemas, validator, indexer, and gateway."""

from __future__ import annotations

ENTITY_TYPES: tuple[str, ...] = (
    "personne",
    "organisation",
    "evenement",
    "projet",
    "reunion",
    "decision",
    "contribution",
    "note",
)

# Default security level when a field is unknown to the schema (anti-leak rule: default = 3).
DEFAULT_FALLBACK_LEVEL: int = 3

# Deterministic field-to-minimum-level mapping across entity schemas.
# A field listed at level L cannot appear in a facet with niveau < L unless explicitly overridden
# by a dedicated schema rule; unknown custom fields require niveau == 3.
FIELD_MIN_LEVELS: dict[str, int] = {
    # Core required metadata (allowed at all levels 1, 2, 3)
    "id": 1,
    "type": 1,
    "niveau": 1,
    "resume": 1,
    "titre": 1,
    "nom": 1,
    "statut": 1,
    "tags": 1,
    # Level 1 public/member fields
    "date": 1,
    "date_fin": 1,
    "lieu": 1,
    "partenaires": 1,  # announced partners only in N1
    "description_publique": 1,
    "role_public": 1,
    "categorie": 1,  # prestataire | partenaire | sponsor
    "site_web": 1,
    "projets": 1,
    "evenements": 1,
    # Level 2 operational / pole leader fields
    "organisateurs": 2,
    "responsable": 2,
    "pole": 2,
    "logistique": 2,
    "communication": 2,
    "taches": 2,
    "participants": 2,
    "decisions": 2,
    "echeance": 2,
    "objectifs": 2,
    "compte_rendu": 2,
    "sources": 2,
    "personnes": 2,
    "organisations": 2,
    # Level 3 executive / sensitive fields
    "montant": 3,
    "devise": 3,
    "budget": 3,
    "contrat": 3,
    "arbitrage": 3,
    "partenaires_non_signes": 3,
    "date_versement": 3,
    "conditions": 3,
    "confidentiel": 3,
    "organisation_contributrice": 3,
}

# Frontmatter fields that contain entity ID references (string or list[string]) for graph edges.
RELATION_FIELDS: tuple[str, ...] = (
    "participants",
    "decisions",
    "projets",
    "evenements",
    "partenaires",
    "partenaires_non_signes",
    "organisateurs",
    "responsable",
    "sources",
    "personnes",
    "organisations",
    "organisation_contributrice",
)

SQLITE_DDL: str = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    niveau INTEGER NOT NULL CHECK (niveau IN (1, 2, 3)),
    date TEXT,
    title TEXT NOT NULL,
    resume TEXT NOT NULL,
    frontmatter_json TEXT NOT NULL,
    body_md TEXT NOT NULL,
    raw_md TEXT NOT NULL,
    source_path TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entities_type ON entities(type);
CREATE INDEX IF NOT EXISTS idx_entities_date ON entities(date);

CREATE TABLE IF NOT EXISTS edges (
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    niveau INTEGER NOT NULL CHECK (niveau IN (1, 2, 3)),
    PRIMARY KEY (source_id, target_id, relation)
);

CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id);
CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    projet_id TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    assignee TEXT,
    due_date TEXT,
    url TEXT,
    niveau INTEGER NOT NULL CHECK (niveau IN (1, 2, 3))
);

CREATE INDEX IF NOT EXISTS idx_tasks_projet ON tasks(projet_id);

CREATE VIRTUAL TABLE IF NOT EXISTS entities_fts USING fts5(
    id UNINDEXED,
    type UNINDEXED,
    title,
    resume,
    body_md,
    frontmatter_text
);

CREATE TABLE IF NOT EXISTS entity_embeddings (
    id TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL CHECK (dim > 0),
    vector_blob BLOB NOT NULL
);
"""
