"""GitHub Projects v2 GraphQL reader for Company Brain task aggregation."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, TypedDict

import httpx

from schemas.db_contract import DEFAULT_FALLBACK_LEVEL

logger = logging.getLogger(__name__)

GITHUB_GRAPHQL_URL = "https://api.github.com/graphql"

_PROJET_WIKILINK_RE = re.compile(r"\[\[(projet/[a-zA-Z0-9._-]+)(?:\|[^\]]*)?\]\]")
_NIVEAU_RE = re.compile(r"(?:^|[^0-9])([123])(?:[^0-9]|$)")
_DIGITS_RE = re.compile(r"[0-9]+")

PROJECTS_V2_QUERY = """
query($org: String!, $number: Int!, $cursor: String) {
  organization(login: $org) {
    projectV2(number: $number) {
      items(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          fieldValues(first: 20) {
            nodes {
              __typename
              ... on ProjectV2ItemFieldTextValue {
                text
                field {
                  ... on ProjectV2FieldCommon {
                    name
                  }
                }
              }
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field {
                  ... on ProjectV2FieldCommon {
                    name
                  }
                }
              }
              ... on ProjectV2ItemFieldDateValue {
                date
                field {
                  ... on ProjectV2FieldCommon {
                    name
                  }
                }
              }
              ... on ProjectV2ItemFieldNumberValue {
                number
                field {
                  ... on ProjectV2FieldCommon {
                    name
                  }
                }
              }
              ... on ProjectV2ItemFieldIterationValue {
                title
                startDate
                field {
                  ... on ProjectV2FieldCommon {
                    name
                  }
                }
              }
            }
          }
          content {
            __typename
            ... on DraftIssue {
              title
              body
              assignees(first: 5) {
                nodes {
                  login
                }
              }
            }
            ... on Issue {
              title
              body
              url
              state
              assignees(first: 5) {
                nodes {
                  login
                }
              }
            }
            ... on PullRequest {
              title
              body
              url
              state
              assignees(first: 5) {
                nodes {
                  login
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


class TaskRecord(TypedDict):
    """Normalized task record stored in the SQLite `tasks` table."""

    task_id: str
    projet_id: str
    title: str
    status: str
    assignee: str | None
    due_date: str | None
    url: str | None
    niveau: int


@dataclass(frozen=True, slots=True)
class GitHubProjectsConfig:
    """Configuration for querying GitHub Projects v2 via GraphQL."""

    token: str
    org: str
    project_number: int
    api_url: str = GITHUB_GRAPHQL_URL
    timeout_seconds: float = 15.0

    @classmethod
    def from_env(cls) -> GitHubProjectsConfig | None:
        """Load configuration from environment variables, or return None if unconfigured."""
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        org = os.environ.get("GITHUB_ORG", "").strip()
        project_num_raw = os.environ.get("GITHUB_PROJECT_NUMBER", "").strip()

        if not token or not org or not project_num_raw:
            return None

        try:
            project_number = int(project_num_raw)
        except ValueError as exc:
            raise ValueError(
                f"GITHUB_PROJECT_NUMBER must be an integer, got {project_num_raw!r}"
            ) from exc

        if project_number <= 0:
            raise ValueError(
                f"GITHUB_PROJECT_NUMBER must be positive, got {project_number}"
            )

        api_url = os.environ.get("GITHUB_GRAPHQL_URL", GITHUB_GRAPHQL_URL).strip()
        return cls(
            token=token,
            org=org,
            project_number=project_number,
            api_url=api_url or GITHUB_GRAPHQL_URL,
        )


def _extract_field_map(item: dict[str, Any]) -> dict[str, Any]:
    """Build a lowercase field-name -> value mapping from ProjectV2 fieldValues."""
    raw_fv = item.get("fieldValues")
    if isinstance(raw_fv, dict):
        nodes = raw_fv.get("nodes") or []
    elif isinstance(raw_fv, list):
        nodes = raw_fv
    else:
        nodes = []

    fields: dict[str, Any] = {}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        field_meta = node.get("field")
        field_name = ""
        if isinstance(field_meta, dict):
            field_name = str(field_meta.get("name") or "").strip().lower()
        if not field_name:
            continue

        # Extract value across GraphQL union variants.
        for attr in ("text", "name", "date", "number", "title"):
            val = node.get(attr)
            if val is not None and str(val).strip() != "":
                fields[field_name] = val
                break
    return fields


def _normalize_projet_id(raw_value: str) -> str | None:
    """Normalize a project custom field or marker string to `projet/<slug>`."""
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    match = _PROJET_WIKILINK_RE.search(cleaned)
    if match:
        return match.group(1)
    if cleaned.startswith("projet/"):
        return cleaned
    if "/" not in cleaned:
        return f"projet/{cleaned}"
    return None


def _resolve_projet_id(fields: dict[str, Any], title: str, body: str) -> str | None:
    """Resolve `projet_id` from custom fields first, then `[[projet/slug]]` in title/body."""
    for key in ("projet", "projet_id", "project"):
        val = fields.get(key)
        if val is not None:
            resolved = _normalize_projet_id(str(val))
            if resolved:
                return resolved

    for text in (title, body):
        if not text:
            continue
        match = _PROJET_WIKILINK_RE.search(text)
        if match:
            return match.group(1)

    return None


def _resolve_niveau(
    fields: dict[str, Any],
    default: int = DEFAULT_FALLBACK_LEVEL,
) -> int:
    """Resolve security level from optional `niveau` custom field, failing closed to `default` (3)."""
    raw = fields.get("niveau")
    if raw is None:
        return default
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw if raw in (1, 2, 3) else default
    if isinstance(raw, float):
        if raw.is_integer():
            lvl = int(raw)
            return lvl if lvl in (1, 2, 3) else default
        return default

    text = str(raw).strip()
    if not text:
        return default

    digit_tokens = _DIGITS_RE.findall(text)
    if len(digit_tokens) != 1:
        return default

    match = _NIVEAU_RE.search(text)
    if match:
        return int(match.group(1))
    return default


def _extract_assignee(content: dict[str, Any], fields: dict[str, Any]) -> str | None:
    """Extract assignee login(s) from content or custom field."""
    assignees_obj = content.get("assignees")
    nodes = (
        assignees_obj.get("nodes") or []
        if isinstance(assignees_obj, dict)
        else (assignees_obj if isinstance(assignees_obj, list) else [])
    )
    logins = [
        str(n["login"]).strip()
        for n in nodes
        if isinstance(n, dict) and n.get("login")
    ]
    if logins:
        return ", ".join(logins)

    for key in ("assignee", "responsable"):
        val = fields.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def parse_project_item(
    item: dict[str, Any],
    *,
    default_niveau: int = DEFAULT_FALLBACK_LEVEL,
) -> TaskRecord | None:
    """Convert a single GitHub ProjectV2Item GraphQL node into a `TaskRecord`.

    Returns None when the item lacks a task ID or cannot be associated with any `projet/*`.
    """
    task_id = str(item.get("id") or "").strip()
    if not task_id:
        return None

    content = item.get("content")
    if not isinstance(content, dict):
        content = {}

    fields = _extract_field_map(item)
    title = str(content.get("title") or fields.get("title") or "").strip()
    body = str(content.get("body") or "").strip()

    projet_id = _resolve_projet_id(fields, title, body)
    if not projet_id:
        logger.debug("Skipping GitHub Project item %s with no linked projet/*", task_id)
        return None

    if not title:
        title = task_id

    status_raw = (
        fields.get("status")
        or fields.get("statut")
        or fields.get("state")
        or content.get("state")
        or "Todo"
    )
    status = str(status_raw).strip() or "Todo"

    due_date_raw = None
    for key in ("due date", "due_date", "echeance", "échéance", "target date", "date"):
        if fields.get(key) is not None:
            due_date_raw = str(fields[key]).strip()
            break
    due_date = due_date_raw if due_date_raw else None

    url_raw = content.get("url")
    url = str(url_raw).strip() if url_raw else None

    assignee = _extract_assignee(content, fields)
    niveau = _resolve_niveau(fields, default=default_niveau)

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


def fetch_project_tasks(
    config: GitHubProjectsConfig | None = None,
    *,
    client: httpx.Client | None = None,
) -> list[TaskRecord]:
    """Fetch and normalize tasks from GitHub Projects v2 via GraphQL.

    Gracefully returns `[]` when required environment variables are unset.
    """
    resolved_config = config if config is not None else GitHubProjectsConfig.from_env()
    if resolved_config is None:
        logger.debug("GitHub Projects sync not configured; returning empty task list.")
        return []

    headers = {
        "Authorization": f"Bearer {resolved_config.token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }

    owns_client = client is None
    http_client = client or httpx.Client(timeout=resolved_config.timeout_seconds)

    tasks: list[TaskRecord] = []
    cursor: str | None = None

    try:
        while True:
            payload = {
                "query": PROJECTS_V2_QUERY,
                "variables": {
                    "org": resolved_config.org,
                    "number": resolved_config.project_number,
                    "cursor": cursor,
                },
            }
            response = http_client.post(
                resolved_config.api_url,
                headers=headers,
                json=payload,
            )
            response.raise_for_status()
            body = response.json()

            if body.get("errors"):
                raise RuntimeError(f"GitHub GraphQL errors: {body['errors']}")

            data = body.get("data") or {}
            org_data = data.get("organization")
            if org_data is None or not isinstance(org_data, dict):
                raise RuntimeError(
                    f"GitHub organization {resolved_config.org!r} not found or inaccessible"
                )

            project = org_data.get("projectV2")
            if project is None or not isinstance(project, dict):
                raise RuntimeError(
                    f"GitHub Project #{resolved_config.project_number} not found in "
                    f"organization {resolved_config.org!r}"
                )

            items_conn = project.get("items") or {}
            nodes = items_conn.get("nodes") or []
            for item in nodes:
                if isinstance(item, dict):
                    record = parse_project_item(item)
                    if record is not None:
                        tasks.append(record)

            page_info = items_conn.get("pageInfo") or {}
            if page_info.get("hasNextPage") and page_info.get("endCursor"):
                cursor = str(page_info["endCursor"])
            else:
                break
    finally:
        if owns_client:
            http_client.close()

    return tasks
