"""Per-level deterministic & OpenAI-compatible vector embeddings and exact cosine search."""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import struct
import unicodedata
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

import httpx

_TOKEN_RE = re.compile(r"[a-z0-9]+")

_FRENCH_STOPWORDS: frozenset[str] = frozenset(
    {
        "de",
        "du",
        "des",
        "la",
        "le",
        "les",
        "un",
        "une",
        "et",
        "ou",
        "en",
        "au",
        "aux",
        "par",
        "pour",
        "sur",
        "sous",
        "dans",
        "avec",
        "sans",
        "chez",
        "vers",
        "est",
        "sont",
        "eta",
        "ete",
        "etre",
        "avoir",
        "ont",
        "qui",
        "que",
        "quoi",
        "dont",
        "ces",
        "cet",
        "cette",
        "son",
        "ses",
        "leur",
        "leurs",
        "nos",
        "vos",
        "mon",
        "ton",
        "pas",
        "plus",
        "non",
        "oui",
        "mais",
        "donc",
        "car",
        "tout",
        "tous",
        "toute",
        "toutes",
        "tres",
        "bien",
        "aussi",
        "comme",
        "entre",
        "depuis",
        "avant",
        "apres",
        "lors",
        "ainsi",
        "faire",
        "fait",
        "sera",
        "peut",
        "nous",
        "vous",
        "ils",
        "elles",
        "elle",
        "lui",
        "the",
        "and",
        "for",
    }
)


def pack_vector(vec: Sequence[float]) -> bytes:
    """Pack a non-empty float sequence into little-endian float32 bytes."""
    if not vec:
        raise ValueError("Cannot pack an empty vector.")
    return struct.pack(f"<{len(vec)}f", *(float(x) for x in vec))


def unpack_vector(blob: bytes) -> tuple[float, ...]:
    """Unpack little-endian float32 bytes into a tuple of floats."""
    if not blob or len(blob) % 4 != 0:
        raise ValueError(
            f"Invalid vector blob length {len(blob)}; expected a positive multiple of 4."
        )
    count = len(blob) // 4
    return struct.unpack(f"<{count}f", blob)


def l2_normalize(vec: Sequence[float]) -> list[float]:
    """Return an L2-normalized copy of `vec` (zero vector stays zero)."""
    floats = [float(x) for x in vec]
    if any(not math.isfinite(x) for x in floats):
        raise ValueError("Vector contains non-finite values.")
    norm_sq = sum(x * x for x in floats)
    if norm_sq == 0.0:
        return [0.0] * len(floats)
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return [x * inv_norm for x in floats]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    if len(a) != len(b):
        raise ValueError(f"Vector dimension mismatch: {len(a)} != {len(b)}.")
    if not a:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b, strict=True):
        fx = float(x)
        fy = float(y)
        dot += fx * fy
        norm_a += fx * fx
        norm_b += fy * fy
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    score = dot / math.sqrt(norm_a * norm_b)
    return max(-1.0, min(1.0, score))


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Protocol implemented by local and remote embedding providers."""

    @property
    def model_name(self) -> str: ...

    @property
    def dim(self) -> int: ...

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]: ...


def _fold_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.lower()


def _tokenize_french(text: str) -> list[str]:
    folded = _fold_text(text)
    tokens: list[str] = []
    for tok in _TOKEN_RE.findall(folded):
        if len(tok) <= 2 or tok in _FRENCH_STOPWORDS:
            continue
        tokens.append(tok)
    return tokens


def _hash_feature(feature: str, dim: int) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    raw = int.from_bytes(digest, "little")
    bucket = raw % dim
    sign = 1.0 if ((raw >> 32) & 1) == 0 else -1.0
    return bucket, sign


class LocalHashedNGramEmbeddingProvider:
    """Deterministic French-aware hashed stem & char n-gram embedding provider.

    Uses `hashlib.blake2b` signed feature hashing (deterministic across Python processes)
    so semantically related French morphological families (e.g. ``financement`` / ``financier``,
    ``partenaires`` / ``partenaire``) achieve strong cosine similarity offline without API keys.
    """

    def __init__(self, dim: int = 256) -> None:
        if isinstance(dim, bool) or dim <= 0:
            raise ValueError(f"Embedding dimension must be a positive integer, got {dim!r}.")
        self._dim = int(dim)
        self._model_name = f"local-hashed-ngram-v1-{self._dim}"

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dim(self) -> int:
        return self._dim

    def _accumulate(self, vec: list[float], feature: str, weight: float) -> None:
        bucket, sign = _hash_feature(feature, self._dim)
        vec[bucket] += sign * weight

    def _embed_one(self, text: str) -> list[float]:
        tokens = _tokenize_french(text)
        if not tokens:
            return [0.0] * self._dim

        vec = [0.0] * self._dim
        for tok in tokens:
            self._accumulate(vec, f"w:{tok}", 2.0)
            if len(tok) >= 5:
                self._accumulate(vec, f"p5:{tok[:5]}", 2.5)
            # Character 3-grams and 4-grams capture inflections and partial root matches.
            if len(tok) >= 3:
                for idx in range(len(tok) - 2):
                    self._accumulate(vec, f"g3:{tok[idx : idx + 3]}", 0.35)
            if len(tok) >= 4:
                for idx in range(len(tok) - 3):
                    self._accumulate(vec, f"g4:{tok[idx : idx + 4]}", 0.55)

        return l2_normalize(vec)

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed a sequence of texts into L2-normalized vectors of length `dim`."""
        return [self._embed_one(text) for text in texts]


class OpenAICompatibleEmbeddingProvider:
    """Embedding provider calling an OpenAI-compatible `POST {base_url}/embeddings` endpoint."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        model: str = "text-embedding-3-small",
        dim: int | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise ValueError("OpenAICompatibleEmbeddingProvider requires a non-empty api_key.")
        if dim is not None and (isinstance(dim, bool) or dim <= 0):
            raise ValueError(f"Embedding dimension must be a positive integer, got {dim!r}.")

        self._api_key = cleaned_key
        self._base_url = base_url.rstrip("/")
        self._model_name = model.strip() or "text-embedding-3-small"
        self._requested_dim = int(dim) if dim is not None else None
        self._dim = self._requested_dim if self._requested_dim is not None else 0
        self._transport = transport
        self._timeout = timeout

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dim(self) -> int:
        return self._dim

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """Request embeddings from the remote API and return L2-normalized vectors."""
        if not texts:
            return []

        payload: dict[str, Any] = {
            "model": self._model_name,
            "input": list(texts),
        }
        if self._requested_dim is not None:
            payload["dimensions"] = self._requested_dim

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            response = client.post(
                f"{self._base_url}/embeddings",
                json=payload,
                headers=headers,
            )
            response.raise_for_status()
            body = response.json()

        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or len(data) != len(texts):
            raise ValueError("Embedding API returned an unexpected 'data' payload.")

        indexed_items = sorted(
            enumerate(data),
            key=lambda pair: pair[1].get("index", pair[0]) if isinstance(pair[1], dict) else pair[0],
        )

        vectors: list[list[float]] = []
        expected_dim = self._requested_dim
        for _, item in indexed_items:
            if not isinstance(item, dict) or not isinstance(item.get("embedding"), list):
                raise TypeError("Embedding API item missing numeric 'embedding' list.")
            vec = l2_normalize(item["embedding"])
            if not vec:
                raise ValueError("Embedding API returned an empty vector.")
            if expected_dim is None:
                expected_dim = len(vec)
            elif len(vec) != expected_dim:
                raise ValueError(
                    f"Embedding API returned inconsistent vector dimensions: "
                    f"{len(vec)} != {expected_dim}."
                )
            vectors.append(vec)

        if expected_dim is not None:
            self._dim = expected_dim
        return vectors


def get_embedding_provider_from_env() -> EmbeddingProvider:
    """Instantiate the configured embedding provider from environment variables.

    Variables:
    - ``BRAIN_EMBEDDING_PROVIDER``: ``"local"`` (default), ``"openai"``, or ``"compatible"``.
    - ``BRAIN_EMBEDDING_DIM``: optional positive integer vector dimension.
    - ``BRAIN_EMBEDDING_API_KEY``: required for ``"openai"`` / ``"compatible"``.
    - ``BRAIN_EMBEDDING_BASE_URL``: defaults to ``"https://api.openai.com/v1"``.
    - ``BRAIN_EMBEDDING_MODEL``: defaults to ``"text-embedding-3-small"``.
    """
    provider_name = os.getenv("BRAIN_EMBEDDING_PROVIDER", "local").strip().lower() or "local"
    raw_dim = os.getenv("BRAIN_EMBEDDING_DIM", "").strip()
    parsed_dim: int | None = None
    if raw_dim:
        try:
            parsed_dim = int(raw_dim)
        except ValueError as exc:
            raise ValueError(
                f"Invalid BRAIN_EMBEDDING_DIM {raw_dim!r}; expected a positive integer."
            ) from exc

    if provider_name == "local":
        return LocalHashedNGramEmbeddingProvider(dim=parsed_dim if parsed_dim is not None else 256)

    if provider_name in ("openai", "compatible", "openai_compatible"):
        api_key = os.getenv("BRAIN_EMBEDDING_API_KEY", "").strip()
        if not api_key:
            raise ValueError(
                f"BRAIN_EMBEDDING_API_KEY is required when BRAIN_EMBEDDING_PROVIDER={provider_name!r}."
            )
        base_url = (
            os.getenv("BRAIN_EMBEDDING_BASE_URL", "https://api.openai.com/v1").strip()
            or "https://api.openai.com/v1"
        )
        model = (
            os.getenv("BRAIN_EMBEDDING_MODEL", "text-embedding-3-small").strip()
            or "text-embedding-3-small"
        )
        return OpenAICompatibleEmbeddingProvider(
            api_key=api_key,
            base_url=base_url,
            model=model,
            dim=parsed_dim,
        )

    raise ValueError(
        f"Unsupported BRAIN_EMBEDDING_PROVIDER {provider_name!r}; "
        "expected 'local', 'openai', 'compatible', or 'openai_compatible'."
    )


def search_vectors_in_conn(
    conn: sqlite3.Connection,
    query_vec: Sequence[float],
    model_name: str | None = None,
    types: Sequence[str] | None = None,
    depuis: str | None = None,
    min_score: float = 0.10,
    limit: int = 30,
) -> list[tuple[str, float]]:
    """Search `entity_embeddings` in a single level's SQLite connection via exact cosine dot product."""
    if not query_vec or limit <= 0:
        return []
    if types is not None and len(types) == 0:
        return []

    norm_query = l2_normalize(query_vec)
    if all(x == 0.0 for x in norm_query):
        return []
    dim = len(norm_query)

    clauses = ["ee.dim = ?"]
    params: list[Any] = [dim]

    if model_name is not None:
        clauses.append("ee.model = ?")
        params.append(model_name)

    if types:
        placeholders = ", ".join("?" for _ in types)
        clauses.append(f"e.type IN ({placeholders})")
        params.extend(types)

    if depuis:
        clauses.append("e.date IS NOT NULL AND e.date >= ?")
        params.append(depuis)

    sql = (
        "SELECT ee.id, ee.vector_blob "
        "FROM entity_embeddings AS ee "
        "INNER JOIN entities AS e ON e.id = ee.id "
        f"WHERE {' AND '.join(clauses)}"
    )

    scored: list[tuple[str, float]] = []
    for entity_id, blob in conn.execute(sql, params):
        vec = unpack_vector(blob)
        if len(vec) != dim:
            continue
        score = sum(q * v for q, v in zip(norm_query, vec, strict=True))
        if score >= min_score:
            scored.append((str(entity_id), float(score)))

    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored[:limit]
