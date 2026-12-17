"""SQLite FTS5 per-level indexer and GitHub webhook service."""

from indexer.builder import (
    BuildResult,
    LevelMismatchError,
    ParsedDocument,
    extract_edges,
    flatten_frontmatter_text,
    generate_index_markdown,
    parse_frontmatter,
    parse_markdown_file,
    rebuild_all,
    rebuild_level,
)
from indexer.github_projects import (
    GitHubProjectsConfig,
    TaskRecord,
    fetch_project_tasks,
    parse_project_item,
)
from indexer.webhook import WebhookConfig, create_app, verify_github_signature

__all__ = [
    "BuildResult",
    "GitHubProjectsConfig",
    "LevelMismatchError",
    "ParsedDocument",
    "TaskRecord",
    "WebhookConfig",
    "create_app",
    "extract_edges",
    "fetch_project_tasks",
    "flatten_frontmatter_text",
    "generate_index_markdown",
    "parse_frontmatter",
    "parse_markdown_file",
    "parse_project_item",
    "rebuild_all",
    "rebuild_level",
    "verify_github_signature",
]
