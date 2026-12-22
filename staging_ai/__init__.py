"""Schema-guarded AI fact splitter, per-facet summaries, and aggregate level guard."""

from staging_ai.aggregates import (
    AggregateOperation,
    AggregateResult,
    compute_aggregate_level,
    compute_typed_aggregate,
)
from staging_ai.guardrails import (
    ALWAYS_LEVEL_3_FIELDS,
    MAX_RESUME_WORDS,
    ProposedFacet,
    classify_text_level,
    compute_required_field_level,
    contains_level2_marker,
    contains_level3_marker,
    enforce_facet_guardrails,
    serialize_markdown,
    synthesize_facet_resume,
)
from staging_ai.splitter import (
    FactSplitter,
    LLMProvider,
    OpenAICompatibleLLMProvider,
    PIIBlockedError,
    RuleBasedSplitterProvider,
    get_llm_provider_from_env,
)

__all__ = [
    "ALWAYS_LEVEL_3_FIELDS",
    "MAX_RESUME_WORDS",
    "AggregateOperation",
    "AggregateResult",
    "FactSplitter",
    "LLMProvider",
    "OpenAICompatibleLLMProvider",
    "PIIBlockedError",
    "ProposedFacet",
    "RuleBasedSplitterProvider",
    "classify_text_level",
    "compute_aggregate_level",
    "compute_required_field_level",
    "compute_typed_aggregate",
    "contains_level2_marker",
    "contains_level3_marker",
    "enforce_facet_guardrails",
    "get_llm_provider_from_env",
    "serialize_markdown",
    "synthesize_facet_resume",
]
