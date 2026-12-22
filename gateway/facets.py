"""Facet merging, safe hybrid FTS5 + vector RRF search, graph traversal, chronology, and token budget."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from gateway.db import LevelDBPool
from indexer.embeddings import (
    LocalHashedNGramEmbeddingProvider,
    get_embedding_provider_from_env,
    search_vectors_in_conn,
)

TIMELINE_ENTITY_TYPES: frozenset[str] = frozenset(
    {"decision", "reunion", "evenement", "contribution", "note"}
)
_WORD_RE = re.compile(r"\w+", flags=re.UNICODE)
_ALPHA_SEMANTIC_TOKEN_RE = re.compile(r"[^\W\d_]{3,}", flags=re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")
_MIN_BUDGET_TOKENS = 150
_MAX_SEARCH_LIMIT = 100
_MAX_DEPTH = 2
_RRF_K = 60
_RRF_FTS_WEIGHT = 1.0
_RRF_VEC_WEIGHT = 0.85
_VECTOR_MIN_SCORE = 0.14
_DEFAULT_LOCAL_EMBEDDING_MODEL = "local-hashed-ngram-v1"


def not_found_response(target: str) -> dict[str, Any]:
    """Return a uniform not-found response with zero existence oracle leakage."""
    _ = target
    return {
        "statut": "not_found",
        "message": "Entité introuvable ou non accessible.",
    }


def sanitize_fts_query(requete: str) -> str | None:
    """Convert raw user query into a safe quoted FTS5 MATCH expression, or None if no tokens."""
    tokens = _WORD_RE.findall(requete)
    if not tokens:
        return None
    # Quoting every token neutralizes FTS5 operators (-, :, *, OR, NOT, NEAR, quotes).
    return " ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _compact_one_line(text: str, max_chars: int = 240) -> str:
    cleaned = _WHITESPACE_RE.sub(" ", text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1].rstrip() + "…"


def _dedupe_key(item: Any) -> Any:
    if isinstance(item, (dict, list)):
        return json.dumps(item, ensure_ascii=False, sort_keys=True)
    return (type(item), item)


def _merge_list_unique(existing: list[Any], incoming: list[Any]) -> list[Any]:
    result = list(existing)
    seen = {_dedupe_key(item) for item in result}
    for item in incoming:
        key = _dedupe_key(item)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _merge_dicts(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    for key, val in incoming.items():
        if val is None:
            continue
        if key in merged:
            prev = merged[key]
            if isinstance(prev, list) and isinstance(val, list):
                merged[key] = _merge_list_unique(prev, val)
            elif isinstance(prev, dict) and isinstance(val, dict):
                merged[key] = _merge_dicts(prev, val)
            else:
                merged[key] = val
        elif isinstance(val, list):
            merged[key] = _merge_list_unique([], val)
        elif isinstance(val, dict):
            merged[key] = _merge_dicts({}, val)
        else:
            merged[key] = val
    return merged


def _parse_frontmatter(raw_json: str) -> dict[str, Any]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _fetch_entity_facets(pool: LevelDBPool, entity_id: str) -> list[dict[str, Any]]:
    facets: list[dict[str, Any]] = []
    for level, conn in pool.items():
        row = conn.execute(
            """
            SELECT id, type, niveau, date, title, resume, frontmatter_json, body_md, raw_md, source_path
            FROM entities
            WHERE id = ?
            """,
            (entity_id,),
        ).fetchone()
        if row is not None:
            facets.append(
                {
                    "level": level,
                    "id": row["id"],
                    "type": row["type"],
                    "niveau": row["niveau"],
                    "date": row["date"],
                    "title": row["title"],
                    "resume": row["resume"],
                    "frontmatter": _parse_frontmatter(row["frontmatter_json"]),
                    "body_md": row["body_md"],
                    "raw_md": row["raw_md"],
                    "source_path": row["source_path"],
                }
            )
    return facets


def _merge_facets(facets: list[dict[str, Any]]) -> dict[str, Any]:
    frontmatter: dict[str, Any] = {}
    resumes: list[str] = []
    bodies: list[str] = []
    levels: list[int] = []

    entity_type = facets[-1]["type"]
    title = facets[-1]["title"]
    date: str | None = None

    for facet in facets:
        lvl = facet["level"]
        levels.append(lvl)
        frontmatter = _merge_dicts(frontmatter, facet["frontmatter"])
        if facet["title"]:
            title = facet["title"]
        if facet["date"] is not None:
            date = facet["date"]
        res_clean = facet["resume"].strip()
        if res_clean:
            resumes.append(f"[N{lvl}] {res_clean}" if len(facets) > 1 else res_clean)
        body_clean = facet["body_md"].strip()
        if body_clean:
            bodies.append(f"### Niveau {lvl}\n{body_clean}")

    return {
        "type": entity_type,
        "title": title,
        "date": date,
        "niveaux_fusionnes": levels,
        "frontmatter": frontmatter,
        "resume": " | ".join(resumes),
        "body_md": "\n\n".join(bodies),
    }


def _combined_one_line_resume(facets: list[dict[str, Any]]) -> str:
    seen_resumes: list[str] = []
    seen_set: set[str] = set()
    for facet in facets:
        compact = _compact_one_line(facet["resume"], max_chars=180)
        if compact and compact not in seen_set:
            seen_set.add(compact)
            seen_resumes.append(compact)
    return _compact_one_line(" ; ".join(seen_resumes), max_chars=240)


def _fetch_tasks_for_project(pool: LevelDBPool, projet_id: str) -> list[dict[str, Any]]:
    tasks_by_id: dict[str, dict[str, Any]] = {}
    for level, conn in pool.items():
        rows = conn.execute(
            """
            SELECT task_id, projet_id, title, status, assignee, due_date, url, niveau
            FROM tasks
            WHERE projet_id = ?
            """,
            (projet_id,),
        ).fetchall()
        for row in rows:
            tasks_by_id[row["task_id"]] = {
                "task_id": row["task_id"],
                "projet_id": row["projet_id"],
                "title": row["title"],
                "status": row["status"],
                "assignee": row["assignee"],
                "due_date": row["due_date"],
                "url": row["url"],
                "niveau": level,
            }
    return sorted(
        tasks_by_id.values(),
        key=lambda t: (t["due_date"] is None, t["due_date"] or "", t["task_id"]),
    )


def _estimate_tokens(payload: dict[str, Any]) -> int:
    serialized = json.dumps(payload, ensure_ascii=False, indent=2)
    return math.ceil(len(serialized) / 4)


def _trim_string_to_fit(
    payload: dict[str, Any],
    field: str,
    effective_budget: int,
    suffix: str,
) -> bool:
    original = payload[field]
    if not original:
        return _estimate_tokens(payload) <= effective_budget

    # Check whether empty string already fits; if not, clear field and move to next tier.
    payload[field] = ""
    if _estimate_tokens(payload) > effective_budget:
        return False

    low = 0
    high = len(original)
    best = ""
    while low <= high:
        mid = (low + high) // 2
        candidate = original[:mid].rstrip() + suffix if mid < len(original) else original
        payload[field] = candidate
        if _estimate_tokens(payload) <= effective_budget:
            best = candidate
            low = mid + 1
        else:
            high = mid - 1
    payload[field] = best
    return _estimate_tokens(payload) <= effective_budget


def _enforce_token_budget(payload: dict[str, Any], budget: int) -> dict[str, Any]:
    effective_budget = max(_MIN_BUDGET_TOKENS, int(budget))
    payload["tronque"] = False
    payload["tokens_estimes"] = 0

    current_est = _estimate_tokens(payload)
    if current_est <= effective_budget:
        payload["tokens_estimes"] = current_est
        if _estimate_tokens(payload) <= effective_budget:
            return payload

    payload["tronque"] = True
    # Reserve space for the final numeric value of tokens_estimes.
    payload["tokens_estimes"] = effective_budget

    # 1. Progressively trim body_md first.
    if _estimate_tokens(payload) > effective_budget:
        _trim_string_to_fit(payload, "body_md", effective_budget, "\n… [tronqué]")

    # 2. Drop low-priority neighbors from the tail (farthest hop / lowest priority first).
    while payload["voisins"] and _estimate_tokens(payload) > effective_budget:
        payload["voisins"].pop()

    # 3. If still over budget (extreme small budget with huge frontmatter/tasks), trim tasks & resume.
    while payload["taches"] and _estimate_tokens(payload) > effective_budget:
        payload["taches"].pop()

    if _estimate_tokens(payload) > effective_budget:
        _trim_string_to_fit(payload, "resume", effective_budget, "…")

    if _estimate_tokens(payload) > effective_budget and isinstance(payload["frontmatter"], dict):
        for key in list(reversed(list(payload["frontmatter"].keys()))):
            if _estimate_tokens(payload) <= effective_budget:
                break
            if key not in {"id", "type", "niveau"}:
                payload["frontmatter"].pop(key, None)

    payload["tokens_estimes"] = _estimate_tokens(payload)
    return payload


def get_index(db_dir: Path | str, user_level: int) -> str:
    """Combine ``meta.index_markdown`` across authorized levels ``1..user_level``."""
    with LevelDBPool(db_dir, user_level) as pool:
        sections: list[str] = [f"# INDEX (Niveau <= {pool.user_level})"]
        for level, conn in pool.items():
            row = conn.execute("SELECT value FROM meta WHERE key = 'index_markdown'").fetchone()
            if row is not None and str(row["value"]).strip():
                body = str(row["value"]).strip()
            else:
                entities = conn.execute(
                    "SELECT id, type, title, date FROM entities ORDER BY type ASC, id ASC LIMIT 100"
                ).fetchall()
                if entities:
                    lines = [
                        f"- `{e['id']}` ({e['type']}"
                        + (f", {e['date']}" if e["date"] else "")
                        + f"): {e['title']}"
                        for e in entities
                    ]
                    body = "\n".join(lines)
                else:
                    body = "_Aucune entrée._"
            sections.append(f"## Niveau {level}\n\n{body}")
        return "\n\n".join(sections)


def _has_entity_embeddings(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'entity_embeddings'"
    ).fetchone()
    if row is None:
        return False
    return conn.execute("SELECT 1 FROM entity_embeddings LIMIT 1").fetchone() is not None


def _get_meta_value(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row is None or row["value"] is None:
        return None
    val = str(row["value"]).strip()
    return val or None


def _is_local_ngram_model(model_name: str) -> bool:
    return model_name == _DEFAULT_LOCAL_EMBEDDING_MODEL or model_name.startswith(
        f"{_DEFAULT_LOCAL_EMBEDDING_MODEL}-"
    )


def _resolve_local_model_dim(model_name: str, conn: sqlite3.Connection, default_dim: int = 256) -> int:
    prefix = f"{_DEFAULT_LOCAL_EMBEDDING_MODEL}-"
    if model_name.startswith(prefix):
        raw_suffix = model_name[len(prefix) :]
        if raw_suffix.isdigit() and int(raw_suffix) > 0:
            return int(raw_suffix)

    meta_dim = _get_meta_value(conn, "embedding_dim")
    if meta_dim and meta_dim.isdigit() and int(meta_dim) > 0:
        return int(meta_dim)

    row = conn.execute("SELECT dim FROM entity_embeddings LIMIT 1").fetchone()
    if row is not None and isinstance(row["dim"], int) and row["dim"] > 0:
        return int(row["dim"])
    return default_dim


def _build_query_vectors(
    vector_targets: list[tuple[sqlite3.Connection, str]],
    query: str,
) -> dict[str, list[float]]:
    """Embed ``query`` once per distinct compatible embedding model (graceful fallback on errors)."""
    if not vector_targets:
        return {}

    try:
        env_provider = get_embedding_provider_from_env()
    except (ValueError, TypeError, OSError, RuntimeError):
        env_provider = None

    query_vecs: dict[str, list[float]] = {}
    local_vecs_by_dim: dict[int, list[float]] = {}

    for conn, db_model in vector_targets:
        if db_model in query_vecs:
            continue

        if _is_local_ngram_model(db_model) and not _ALPHA_SEMANTIC_TOKEN_RE.search(query):
            # Hashed character n-gram vectors cannot represent bare numeric/symbol queries
            # (e.g. "3 000") and can cause blake2b bucket collisions with unrelated French words.
            continue

        if env_provider is not None and env_provider.model_name == db_model:
            try:
                embedded = env_provider.embed_texts([query])
                if embedded and embedded[0]:
                    query_vecs[db_model] = embedded[0]
                    if isinstance(env_provider, LocalHashedNGramEmbeddingProvider):
                        local_vecs_by_dim[env_provider.dim] = embedded[0]
            except (ValueError, TypeError, httpx.HTTPError, OSError, RuntimeError):
                continue
            continue

        if _is_local_ngram_model(db_model):
            target_dim = _resolve_local_model_dim(db_model, conn)
            if target_dim not in local_vecs_by_dim:
                if (
                    isinstance(env_provider, LocalHashedNGramEmbeddingProvider)
                    and env_provider.dim == target_dim
                ):
                    provider = env_provider
                else:
                    provider = LocalHashedNGramEmbeddingProvider(dim=target_dim)
                try:
                    embedded = provider.embed_texts([query])
                    if embedded and embedded[0]:
                        local_vecs_by_dim[target_dim] = embedded[0]
                except (ValueError, TypeError, OSError, RuntimeError):
                    continue
            query_vecs[db_model] = local_vecs_by_dim[target_dim]

    return query_vecs


def chercher(
    db_dir: Path | str,
    user_level: int,
    requete: str,
    types: list[str] | None = None,
    depuis: str | None = None,
    limite: int = 20,
) -> dict[str, Any]:
    """Search authorized levels via hybrid FTS5 (with LIKE fallback) + vector cosine RRF."""
    with LevelDBPool(db_dir, user_level) as pool:
        clamped_limit = max(1, min(int(limite), _MAX_SEARCH_LIMIT))
        per_level_limit = clamped_limit * 3
        clean_types = [t for t in types if isinstance(t, str) and t.strip()] if types else []
        clean_depuis = depuis.strip() if isinstance(depuis, str) and depuis.strip() else None
        stripped_query = requete.strip()

        if not stripped_query and not clean_types and not clean_depuis:
            return {
                "statut": "ok",
                "requete": requete,
                "niveau_acces": pool.user_level,
                "total": 0,
                "resultats": [],
            }

        fts_expr = sanitize_fts_query(stripped_query) if stripped_query else None

        filter_clauses: list[str] = []
        filter_params: list[Any] = []
        if clean_types:
            placeholders = ",".join("?" for _ in clean_types)
            filter_clauses.append(f"e.type IN ({placeholders})")
            filter_params.extend(clean_types)
        if clean_depuis:
            filter_clauses.append("e.date IS NOT NULL AND e.date >= ?")
            filter_params.append(clean_depuis)

        matched_scores: dict[str, float] = {}
        fts_best_scores: dict[str, tuple[float, int]] = {}
        vector_targets: list[tuple[sqlite3.Connection, str]] = []
        seq_counter = 0

        for conn in pool.connections():
            rows: list[sqlite3.Row]
            if stripped_query and fts_expr is not None:
                where_parts = ["entities_fts MATCH ?", *filter_clauses]
                sql = (
                    "SELECT e.id, bm25(entities_fts) AS score "
                    "FROM entities_fts "
                    "JOIN entities e ON e.id = entities_fts.id "
                    f"WHERE {' AND '.join(where_parts)} "
                    "ORDER BY score ASC, e.date DESC, e.id ASC "
                    "LIMIT ?"
                )
                params: list[Any] = [fts_expr, *filter_params, per_level_limit]
                rows = conn.execute(sql, params).fetchall()
            elif stripped_query:
                like_pat = f"%{_escape_like(stripped_query)}%"
                like_clause = (
                    "(e.title LIKE ? ESCAPE '\\' OR e.resume LIKE ? ESCAPE '\\' "
                    "OR e.body_md LIKE ? ESCAPE '\\' OR e.frontmatter_json LIKE ? ESCAPE '\\' "
                    "OR e.id LIKE ? ESCAPE '\\')"
                )
                where_parts = [like_clause, *filter_clauses]
                sql = (
                    "SELECT e.id, 0.0 AS score "
                    "FROM entities e "
                    f"WHERE {' AND '.join(where_parts)} "
                    "ORDER BY e.date DESC, e.id ASC "
                    "LIMIT ?"
                )
                params = [
                    like_pat,
                    like_pat,
                    like_pat,
                    like_pat,
                    like_pat,
                    *filter_params,
                    per_level_limit,
                ]
                rows = conn.execute(sql, params).fetchall()
            else:
                where_sql = f"WHERE {' AND '.join(filter_clauses)}" if filter_clauses else ""
                sql = (
                    "SELECT e.id, 0.0 AS score "
                    f"FROM entities e {where_sql} "
                    "ORDER BY e.date DESC, e.id ASC "
                    "LIMIT ?"
                )
                params = [*filter_params, per_level_limit]
                rows = conn.execute(sql, params).fetchall()

            for row in rows:
                eid = row["id"]
                score = float(row["score"])
                if stripped_query:
                    prev = fts_best_scores.get(eid)
                    if prev is None or score < prev[0]:
                        fts_best_scores[eid] = (score, seq_counter)
                    seq_counter += 1
                elif eid not in matched_scores or score < matched_scores[eid]:
                    matched_scores[eid] = score

            if stripped_query and _has_entity_embeddings(conn):
                db_model = _get_meta_value(conn, "embedding_model") or _DEFAULT_LOCAL_EMBEDDING_MODEL
                vector_targets.append((conn, db_model))

        if stripped_query:
            vec_best_scores: dict[str, float] = {}
            if vector_targets:
                query_vecs = _build_query_vectors(vector_targets, stripped_query)
                for conn, db_model in vector_targets:
                    query_vec = query_vecs.get(db_model)
                    if query_vec is None:
                        continue
                    vec_hits = search_vectors_in_conn(
                        conn,
                        query_vec,
                        model_name=db_model,
                        types=clean_types or None,
                        depuis=clean_depuis,
                        min_score=_VECTOR_MIN_SCORE,
                        limit=per_level_limit,
                    )
                    for eid, sim in vec_hits:
                        if eid not in vec_best_scores or sim > vec_best_scores[eid]:
                            vec_best_scores[eid] = sim

            rrf_scores: dict[str, float] = {}
            fts_ranked = sorted(
                fts_best_scores.items(),
                key=lambda item: (item[1][0], item[1][1], item[0]),
            )
            for fts_rank, (eid, _) in enumerate(fts_ranked):
                rrf_scores[eid] = rrf_scores.get(eid, 0.0) + (
                    _RRF_FTS_WEIGHT / (_RRF_K + fts_rank)
                )

            vec_ranked = sorted(
                vec_best_scores.items(),
                key=lambda item: (-item[1], item[0]),
            )
            for vec_rank, (eid, _) in enumerate(vec_ranked):
                rrf_scores[eid] = rrf_scores.get(eid, 0.0) + (
                    _RRF_VEC_WEIGHT / (_RRF_K + vec_rank)
                )

            matched_scores = {eid: -score for eid, score in rrf_scores.items()}

        hits: list[dict[str, Any]] = []
        for eid, best_score in matched_scores.items():
            facets = _fetch_entity_facets(pool, eid)
            if not facets:
                continue
            visible_levels = [f["level"] for f in facets]
            highest = facets[-1]
            best_date: str | None = None
            for f in facets:
                if f["date"] is not None:
                    best_date = f["date"]
            compact_resume = _combined_one_line_resume(facets)
            levels_tag = ",".join(str(lvl) for lvl in visible_levels)
            date_part = f" ({best_date})" if best_date else ""
            one_line = (
                f"[{highest['type']}] {eid}{date_part} [N{levels_tag}]: {compact_resume}"
            )
            hits.append(
                {
                    "id": eid,
                    "type": highest["type"],
                    "date": best_date,
                    "title": highest["title"],
                    "resume": compact_resume,
                    "niveau_max": max(visible_levels),
                    "niveaux_visibles": visible_levels,
                    "ligne": _compact_one_line(one_line, max_chars=320),
                    "_score": best_score,
                }
            )

        hits.sort(
            key=lambda h: (
                h["_score"],
                h["date"] is None,
                # Negate date string lexicographically via tuple comparison fallback below if needed:
                h["id"],
            )
        )
        # Sort dated hits descending within equal relevance score while keeping deterministic id tiebreak.
        hits.sort(key=lambda h: h["id"])
        hits.sort(key=lambda h: h["date"] or "", reverse=True)
        hits.sort(key=lambda h: h["date"] is None)
        hits.sort(key=lambda h: h["_score"])

        trimmed_hits = []
        for h in hits[:clamped_limit]:
            h.pop("_score", None)
            trimmed_hits.append(h)

        return {
            "statut": "ok",
            "requete": requete,
            "niveau_acces": pool.user_level,
            "total": len(trimmed_hits),
            "resultats": trimmed_hits,
        }


def contexte(
    db_dir: Path | str,
    user_level: int,
    entite: str,
    profondeur: int = 1,
    budget: int = 1500,
) -> dict[str, Any]:
    """Return merged facets + visible graph neighbors + tasks within token budget."""
    with LevelDBPool(db_dir, user_level) as pool:
        facets = _fetch_entity_facets(pool, entite)
        if not facets:
            return not_found_response(entite)

        depth = max(1, min(int(profondeur), _MAX_DEPTH))
        merged = _merge_facets(facets)
        tasks = (
            _fetch_tasks_for_project(pool, entite)
            if merged["type"] == "projet" or entite.startswith("projet/")
            else []
        )

        visited: set[str] = {entite}
        frontier: set[str] = {entite}
        seen_edge_keys: set[tuple[str, str, str]] = set()
        neighbors_by_id: dict[str, dict[str, Any]] = {}
        visible_cache: dict[str, list[dict[str, Any]]] = {}

        for hop in range(1, depth + 1):
            if not frontier:
                break
            frontier_list = sorted(frontier)
            placeholders = ",".join("?" for _ in frontier_list)
            edge_sql = (
                f"SELECT source_id, target_id, relation FROM edges "
                f"WHERE source_id IN ({placeholders}) OR target_id IN ({placeholders})"
            )
            edge_params = [*frontier_list, *frontier_list]
            next_frontier: set[str] = set()

            for conn in pool.connections():
                rows = conn.execute(edge_sql, edge_params).fetchall()
                for row in rows:
                    src = row["source_id"]
                    dst = row["target_id"]
                    rel = row["relation"]
                    if src in frontier and dst not in visited:
                        other_id = dst
                        direction = "sortant"
                    elif dst in frontier and src not in visited:
                        other_id = src
                        direction = "entrant"
                    else:
                        continue

                    if other_id == entite:
                        continue

                    if other_id not in visible_cache:
                        visible_cache[other_id] = _fetch_entity_facets(pool, other_id)
                    other_facets = visible_cache[other_id]
                    if not other_facets:
                        # Anti-leak: never reveal a neighbor id that has no visible facet in 1..user_level.
                        continue

                    edge_key = (other_id, rel, direction)
                    if edge_key in seen_edge_keys:
                        continue
                    seen_edge_keys.add(edge_key)

                    if other_id in neighbors_by_id:
                        existing = neighbors_by_id[other_id]
                        if rel not in existing["relations"]:
                            existing["relations"].append(rel)
                        if existing["relation"] == "wikilink" and rel != "wikilink":
                            existing["relation"] = rel
                            existing["direction"] = direction
                    else:
                        other_merged = _merge_facets(other_facets)
                        neighbors_by_id[other_id] = {
                            "id": other_id,
                            "type": other_merged["type"],
                            "title": other_merged["title"],
                            "relation": rel,
                            "relations": [rel],
                            "direction": direction,
                            "distance": hop,
                            "date": other_merged["date"],
                            "resume": _combined_one_line_resume(other_facets),
                            "niveaux_visibles": other_merged["niveaux_fusionnes"],
                        }
                    next_frontier.add(other_id)

            visited |= next_frontier
            frontier = next_frontier

        neighbors = list(neighbors_by_id.values())
        neighbors.sort(
            key=lambda n: (n["distance"], n["date"] is None, n["date"] or "", n["id"], n["relation"])
        )

        payload: dict[str, Any] = {
            "statut": "ok",
            "id": entite,
            "type": merged["type"],
            "title": merged["title"],
            "date": merged["date"],
            "niveau_acces": pool.user_level,
            "niveaux_fusionnes": merged["niveaux_fusionnes"],
            "resume": merged["resume"],
            "frontmatter": merged["frontmatter"],
            "body_md": merged["body_md"],
            "taches": tasks,
            "voisins": neighbors,
            "tronque": False,
            "tokens_estimes": 0,
        }
        return _enforce_token_budget(payload, budget)


def chronologie(
    db_dir: Path | str,
    user_level: int,
    cible: str,
    depuis: str | None = None,
) -> dict[str, Any]:
    """Return chronological timeline of decisions, meetings, events, contributions, notes, and tasks."""
    with LevelDBPool(db_dir, user_level) as pool:
        cible_facets = _fetch_entity_facets(pool, cible)
        if not cible_facets:
            return not_found_response(cible)

        cible_merged = _merge_facets(cible_facets)
        clean_depuis = depuis.strip() if isinstance(depuis, str) and depuis.strip() else None

        connected_ids: set[str] = set()
        for conn in pool.connections():
            rows = conn.execute(
                "SELECT source_id, target_id FROM edges WHERE source_id = ? OR target_id = ?",
                (cible, cible),
            ).fetchall()
            for row in rows:
                other = row["target_id"] if row["source_id"] == cible else row["source_id"]
                if other != cible:
                    connected_ids.add(other)

        timeline_items: list[dict[str, Any]] = []
        candidate_ids = sorted(connected_ids)
        if cible_merged["type"] in TIMELINE_ENTITY_TYPES:
            candidate_ids.insert(0, cible)

        seen_entity_ids: set[str] = set()
        for eid in candidate_ids:
            if eid in seen_entity_ids:
                continue
            seen_entity_ids.add(eid)
            facets = cible_facets if eid == cible else _fetch_entity_facets(pool, eid)
            if not facets:
                continue
            merged = _merge_facets(facets)
            if merged["type"] not in TIMELINE_ENTITY_TYPES:
                continue
            item_date = merged["date"]
            if clean_depuis and (item_date is None or item_date < clean_depuis):
                continue
            timeline_items.append(
                {
                    "kind": "entity",
                    "id": eid,
                    "type": merged["type"],
                    "date": item_date,
                    "title": merged["title"],
                    "resume": _combined_one_line_resume(facets),
                    "niveaux_visibles": merged["niveaux_fusionnes"],
                }
            )

        # Include tasks for cible (as project) or assigned to cible (if project is visible).
        tasks_by_id: dict[str, dict[str, Any]] = {}
        visible_projects_cache: dict[str, bool] = {cible: True}
        for level, conn in pool.items():
            rows = conn.execute(
                """
                SELECT task_id, projet_id, title, status, assignee, due_date, url, niveau
                FROM tasks
                WHERE projet_id = ? OR assignee = ?
                """,
                (cible, cible),
            ).fetchall()
            for row in rows:
                proj_id = row["projet_id"]
                if proj_id not in visible_projects_cache:
                    visible_projects_cache[proj_id] = bool(_fetch_entity_facets(pool, proj_id))
                if not visible_projects_cache[proj_id]:
                    continue
                due_date = row["due_date"]
                if clean_depuis and (due_date is None or due_date < clean_depuis):
                    continue
                tasks_by_id[row["task_id"]] = {
                    "kind": "task",
                    "id": row["task_id"],
                    "type": "task",
                    "date": due_date,
                    "title": row["title"],
                    "status": row["status"],
                    "assignee": row["assignee"],
                    "projet_id": proj_id,
                    "url": row["url"],
                    "niveau": level,
                }

        timeline_items.extend(tasks_by_id.values())
        timeline_items.sort(
            key=lambda item: (item["date"] is None, item["date"] or "", item["kind"], item["id"])
        )

        return {
            "statut": "ok",
            "cible": cible,
            "type": cible_merged["type"],
            "title": cible_merged["title"],
            "date": cible_merged["date"],
            "depuis": clean_depuis,
            "niveau_acces": pool.user_level,
            "niveaux_visibles": cible_merged["niveaux_fusionnes"],
            "total": len(timeline_items),
            "chronologie": timeline_items,
        }


def lire(db_dir: Path | str, user_level: int, id: str) -> dict[str, Any]:
    """Return full raw Markdown facets of ``id`` across authorized levels ``1..user_level``."""
    with LevelDBPool(db_dir, user_level) as pool:
        facets = _fetch_entity_facets(pool, id)
        if not facets:
            return not_found_response(id)

        merged = _merge_facets(facets)
        facettes = [
            {
                "niveau": f["level"],
                "source_path": f["source_path"],
                "raw_md": f["raw_md"],
            }
            for f in facets
        ]
        contenu_fusionne = "\n\n".join(
            f"<!-- Niveau {f['level']} : {f['source_path']} -->\n{f['raw_md']}"
            for f in facets
        )
        return {
            "statut": "ok",
            "id": id,
            "type": merged["type"],
            "title": merged["title"],
            "date": merged["date"],
            "niveau_acces": pool.user_level,
            "niveaux_visibles": merged["niveaux_fusionnes"],
            "facettes": facettes,
            "contenu_fusionne": contenu_fusionne,
        }
