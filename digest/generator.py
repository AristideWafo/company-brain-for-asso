"""Strictly level-isolated weekly email digest built solely from merged SQLite snapshots."""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from digest.mailer import Mailer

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

_CLOSED_TASK_STATUSES: frozenset[str] = frozenset(
    {
        "done",
        "closed",
        "completed",
        "termine",
        "terminé",
        "cloture",
        "clôturé",
        "annule",
        "annulé",
        "cancelled",
        "canceled",
    }
)


def _validate_level(level: int) -> int:
    if isinstance(level, bool) or not isinstance(level, int) or level not in VALID_LEVELS:
        raise ValueError(f"Invalid digest level {level!r}; expected 1, 2, or 3.")
    return level


def _resolve_since_date(since_date: str | None) -> str:
    if since_date is None:
        return (dt.date.today() - dt.timedelta(days=7)).isoformat()
    cleaned = since_date.strip()
    try:
        dt.date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Invalid since_date {since_date!r}; expected YYYY-MM-DD."
        ) from exc
    return cleaned


def _readonly_sqlite_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _open_authorized_dbs(db_dir: Path, level: int) -> list[tuple[int, sqlite3.Connection]]:
    """Open ONLY `n1.db .. n{level}.db` read-only. Never opens or stats `n{>level}.db`."""
    connections: list[tuple[int, sqlite3.Connection]] = []
    try:
        for k in range(1, level + 1):
            db_path = db_dir / f"n{k}.db"
            if not os.path.lexists(db_path):
                if k == 1:
                    raise FileNotFoundError(f"Required level database not found: {db_path}")
                continue
            conn = sqlite3.connect(_readonly_sqlite_uri(db_path), uri=True)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            # Verify header readability immediately so corrupt/unreadable DBs fail closed.
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1;").fetchone()
            connections.append((k, conn))
    except Exception:
        for _, conn in connections:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        raise
    return connections


def _safe_json_loads(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str):
        return {}
    try:
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else {}
    except json.JSONDecodeError:
        return {}


def _format_entity_md(item: dict[str, Any]) -> str:
    meta_parts: list[str] = []
    if item.get("date"):
        meta_parts.append(str(item["date"]))
    if item.get("statut"):
        meta_parts.append(f"statut : {item['statut']}")
    meta_suffix = f" ({', '.join(meta_parts)})" if meta_parts else ""
    resume = str(item.get("resume") or "").strip()
    if resume:
        return f"- **{item['title']}** `{item['id']}`{meta_suffix} — {resume}"
    return f"- **{item['title']}** `{item['id']}`{meta_suffix}"


def _format_entity_html(item: dict[str, Any]) -> str:
    meta_parts: list[str] = []
    if item.get("date"):
        meta_parts.append(html.escape(str(item["date"])))
    if item.get("statut"):
        meta_parts.append(f"statut : {html.escape(str(item['statut']))}")
    meta_suffix = f" ({', '.join(meta_parts)})" if meta_parts else ""
    title = html.escape(str(item["title"]))
    entity_id = html.escape(str(item["id"]))
    resume = html.escape(str(item.get("resume") or "").strip())
    if resume:
        return f"<li><strong>{title}</strong> <code>{entity_id}</code>{meta_suffix} — {resume}</li>"
    return f"<li><strong>{title}</strong> <code>{entity_id}</code>{meta_suffix}</li>"


def _format_task_md(task: dict[str, Any]) -> str:
    details = [f"projet : `{task['projet_id']}`", f"statut : {task['status']}"]
    if task.get("due_date"):
        details.append(f"échéance : {task['due_date']}")
    if task.get("assignee"):
        details.append(f"responsable : {task['assignee']}")
    return f"- **{task['title']}** ({', '.join(details)})"


def _format_task_html(task: dict[str, Any]) -> str:
    details = [
        f"projet : <code>{html.escape(str(task['projet_id']))}</code>",
        f"statut : {html.escape(str(task['status']))}",
    ]
    if task.get("due_date"):
        details.append(f"échéance : {html.escape(str(task['due_date']))}")
    if task.get("assignee"):
        details.append(f"responsable : {html.escape(str(task['assignee']))}")
    title = html.escape(str(task["title"]))
    return f"<li><strong>{title}</strong> ({', '.join(details)})</li>"


def generate_weekly_digest(
    db_dir: Path | str,
    level: int,
    since_date: str | None = None,
) -> dict[str, Any]:
    """Generate a level-isolated weekly digest solely from merged `n1.db..n{level}.db` snapshots."""
    valid_level = _validate_level(level)
    effective_since = _resolve_since_date(since_date)
    db_root = Path(db_dir)
    generated_at = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    level_label = _LEVEL_LABELS[valid_level]

    merged_entities: dict[str, dict[str, Any]] = {}
    tasks_by_id: dict[str, dict[str, Any]] = {}
    levels_read: list[int] = []

    connections = _open_authorized_dbs(db_root, valid_level)
    try:
        for k, conn in connections:
            levels_read.append(k)
            rows = conn.execute(
                "SELECT id, type, niveau, date, title, resume, frontmatter_json FROM entities"
            ).fetchall()
            for row in rows:
                eid = str(row["id"])
                fm = _safe_json_loads(row["frontmatter_json"])
                statut = str(fm.get("statut")).strip() if fm.get("statut") is not None else ""
                date_val = str(row["date"]).strip() if row["date"] else None
                entry = merged_entities.get(eid)
                if entry is None:
                    merged_entities[eid] = {
                        "id": eid,
                        "type": str(row["type"]),
                        "level": int(row["niveau"]),
                        "date": date_val,
                        "title": str(row["title"]),
                        "resume": str(row["resume"]),
                        "statut": statut,
                    }
                else:
                    # Enrich using the highest authorized facet already opened (k <= valid_level).
                    entry["level"] = max(entry["level"], int(row["niveau"]))
                    if row["title"]:
                        entry["title"] = str(row["title"])
                    if row["resume"]:
                        entry["resume"] = str(row["resume"])
                    if date_val and not entry["date"]:
                        entry["date"] = date_val
                    if statut:
                        entry["statut"] = statut

            task_rows = conn.execute(
                """
                SELECT task_id, projet_id, title, status, assignee, due_date, url, niveau
                FROM tasks
                WHERE niveau <= ?
                """,
                (valid_level,),
            ).fetchall()
            for trow in task_rows:
                status_val = str(trow["status"] or "").strip()
                if status_val.lower() in _CLOSED_TASK_STATUSES:
                    continue
                tid = str(trow["task_id"])
                tasks_by_id[tid] = {
                    "task_id": tid,
                    "projet_id": str(trow["projet_id"]),
                    "title": str(trow["title"]),
                    "status": status_val,
                    "assignee": str(trow["assignee"]) if trow["assignee"] else None,
                    "due_date": str(trow["due_date"]) if trow["due_date"] else None,
                    "url": str(trow["url"]) if trow["url"] else None,
                    "niveau": int(trow["niveau"]),
                }
    finally:
        for _, conn in connections:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    decisions = sorted(
        (
            e
            for e in merged_entities.values()
            if e["type"] == "decision" and e["date"] and e["date"] >= effective_since
        ),
        key=lambda e: (e["date"] or "", e["id"]),
        reverse=True,
    )
    reunions = sorted(
        (
            e
            for e in merged_entities.values()
            if e["type"] == "reunion" and e["date"] and e["date"] >= effective_since
        ),
        key=lambda e: (e["date"] or "", e["id"]),
        reverse=True,
    )
    projets = sorted(
        (
            e
            for e in merged_entities.values()
            if e["type"] == "projet"
            and str(e.get("statut") or "").strip().lower() not in _INACTIVE_PROJECT_STATUSES
        ),
        key=lambda e: (e["date"] or "9999-99-99", e["id"]),
    )
    evenements = sorted(
        (
            e
            for e in merged_entities.values()
            if e["type"] == "evenement" and (not e["date"] or e["date"] >= effective_since)
        ),
        key=lambda e: (e["date"] or "9999-99-99", e["id"]),
    )
    contributions = (
        sorted(
            (
                e
                for e in merged_entities.values()
                if e["type"] == "contribution" and e["date"] and e["date"] >= effective_since
            ),
            key=lambda e: (e["date"] or "", e["id"]),
            reverse=True,
        )
        if valid_level == 3
        else []
    )
    tasks = sorted(
        tasks_by_id.values(),
        key=lambda t: (t["due_date"] or "9999-99-99", t["projet_id"], t["task_id"]),
    )

    subject = (
        f"[Company Brain][Niveau {valid_level} — {level_label}] "
        f"Récapitulatif hebdomadaire (depuis le {effective_since})"
    )

    md_lines: list[str] = [
        f"# Récapitulatif hebdomadaire — Niveau {valid_level} ({level_label})",
        "",
        f"_Contenu validé et mergé uniquement — période depuis le {effective_since}._",
        "",
        "## 1. Décisions validées",
    ]
    if decisions:
        md_lines.extend(_format_entity_md(item) for item in decisions)
    else:
        md_lines.append("_Aucune nouvelle décision validée sur la période._")

    md_lines.extend(["", "## 2. Comptes-rendus de réunions"])
    if reunions:
        md_lines.extend(_format_entity_md(item) for item in reunions)
    else:
        md_lines.append("_Aucun compte-rendu de réunion sur la période._")

    md_lines.extend(["", "## 3. Projets actifs et événements à venir"])
    if projets or evenements:
        md_lines.extend(_format_entity_md(item) for item in projets)
        md_lines.extend(_format_entity_md(item) for item in evenements)
    else:
        md_lines.append("_Aucun projet actif ou événement à venir._")

    md_lines.extend(["", "## 4. Tâches et échéances ouvertes"])
    if tasks:
        md_lines.extend(_format_task_md(task) for task in tasks)
    else:
        md_lines.append("_Aucune tâche ouverte._")

    if valid_level == 3:
        md_lines.extend(["", "## 5. Éléments financiers et contributions (Exécutif)"])
        if contributions:
            md_lines.extend(_format_entity_md(item) for item in contributions)
        else:
            md_lines.append("_Aucune contribution enregistrée sur la période._")

    markdown_body = "\n".join(md_lines) + "\n"
    text_body = markdown_body

    html_sections: list[str] = [
        "<html><body>",
        f"<h1>Récapitulatif hebdomadaire — Niveau {valid_level} ({html.escape(level_label)})</h1>",
        f"<p><em>Contenu validé et mergé uniquement — période depuis le {html.escape(effective_since)}.</em></p>",
        "<h2>1. Décisions validées</h2>",
    ]
    if decisions:
        html_sections.append("<ul>" + "".join(_format_entity_html(i) for i in decisions) + "</ul>")
    else:
        html_sections.append("<p><em>Aucune nouvelle décision validée sur la période.</em></p>")

    html_sections.append("<h2>2. Comptes-rendus de réunions</h2>")
    if reunions:
        html_sections.append("<ul>" + "".join(_format_entity_html(i) for i in reunions) + "</ul>")
    else:
        html_sections.append("<p><em>Aucun compte-rendu de réunion sur la période.</em></p>")

    html_sections.append("<h2>3. Projets actifs et événements à venir</h2>")
    if projets or evenements:
        items_html = "".join(_format_entity_html(i) for i in projets) + "".join(
            _format_entity_html(i) for i in evenements
        )
        html_sections.append(f"<ul>{items_html}</ul>")
    else:
        html_sections.append("<p><em>Aucun projet actif ou événement à venir.</em></p>")

    html_sections.append("<h2>4. Tâches et échéances ouvertes</h2>")
    if tasks:
        html_sections.append("<ul>" + "".join(_format_task_html(t) for t in tasks) + "</ul>")
    else:
        html_sections.append("<p><em>Aucune tâche ouverte.</em></p>")

    if valid_level == 3:
        html_sections.append("<h2>5. Éléments financiers et contributions (Exécutif)</h2>")
        if contributions:
            html_sections.append(
                "<ul>" + "".join(_format_entity_html(i) for i in contributions) + "</ul>"
            )
        else:
            html_sections.append("<p><em>Aucune contribution enregistrée sur la période.</em></p>")

    html_sections.append("</body></html>")
    html_body = "\n".join(html_sections)

    return {
        "level": valid_level,
        "level_label": level_label,
        "since_date": effective_since,
        "generated_at": generated_at,
        "subject": subject,
        "markdown_body": markdown_body,
        "text_body": text_body,
        "html_body": html_body,
        "stats": {
            "decisions": len(decisions),
            "reunions": len(reunions),
            "projets": len(projets),
            "evenements": len(evenements),
            "tasks": len(tasks),
            "contributions": len(contributions),
            "levels_read": levels_read,
        },
    }


def _dedupe_recipients(recipients: Sequence[str]) -> list[str]:
    if isinstance(recipients, str):
        raise TypeError("recipients must be a sequence of email strings, not a bare str.")
    seen: set[str] = set()
    cleaned_list: list[str] = []
    for raw in recipients:
        addr = raw.strip()
        if not addr:
            continue
        key = addr.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned_list.append(addr)
    return cleaned_list


def send_weekly_digest(
    db_dir: Path | str,
    level: int,
    recipients: Sequence[str],
    mailer: Mailer,
    since_date: str | None = None,
) -> dict[str, Any]:
    """Generate the level-isolated weekly digest and email each recipient individually (RGPD)."""
    clean_recipients = _dedupe_recipients(recipients)
    digest = generate_weekly_digest(db_dir, level, since_date=since_date)
    if not clean_recipients:
        delivery = mailer.send_email(
            [],
            digest["subject"],
            digest["text_body"],
            html_body=digest["html_body"],
        )
        return {
            "digest": digest,
            "delivery": delivery,
        }

    per_recipient: list[dict[str, Any]] = []
    statuses: set[str] = set()
    for recipient in clean_recipients:
        res = mailer.send_email(
            [recipient],
            digest["subject"],
            digest["text_body"],
            html_body=digest["html_body"],
        )
        statuses.add(str(res.get("status") or ""))
        per_recipient.append(res)

    if len(statuses) == 1:
        overall_status = next(iter(statuses))
    else:
        overall_status = "partial"

    delivery = {
        "status": overall_status,
        "recipient_count": len(clean_recipients),
        "sent_count": sum(1 for r in per_recipient if r.get("status") == "sent"),
        "subject": digest["subject"],
        "host": mailer.config.host.strip() if mailer.config.enabled else "",
        "port": mailer.config.port,
    }
    return {
        "digest": digest,
        "delivery": delivery,
    }
