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
from indexer.embeddings import (
    EmbeddingProvider,
    LocalHashedNGramEmbeddingProvider,
    OpenAICompatibleEmbeddingProvider,
    cosine_similarity,
    get_embedding_provider_from_env,
    l2_normalize,
    pack_vector,
    search_vectors_in_conn,
    unpack_vector,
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
    "EmbeddingProvider",
    "GitHubProjectsConfig",
    "LevelMismatchError",
    "LocalHashedNGramEmbeddingProvider",
    "OpenAICompatibleEmbeddingProvider",
    "ParsedDocument",
    "TaskRecord",
    "WebhookConfig",
    "cosine_similarity",
    "create_app",
    "extract_edges",
    "fetch_project_tasks",
    "flatten_frontmatter_text",
    "generate_index_markdown",
    "get_embedding_provider_from_env",
    "l2_normalize",
    "pack_vector",
    "parse_frontmatter",
    "parse_markdown_file",
    "parse_project_item",
    "rebuild_all",
    "rebuild_level",
    "search_vectors_in_conn",
    "unpack_vector",
    "verify_github_signature",
]
