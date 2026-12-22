"""Comprehensive tests for V2 schema-guarded AI splitting, aggregates, and per-level embeddings."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from indexer.builder import rebuild_level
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
from staging_ai.aggregates import compute_aggregate_level, compute_typed_aggregate
from staging_ai.guardrails import (
    MAX_RESUME_WORDS,
    compute_required_field_level,
    enforce_facet_guardrails,
    synthesize_facet_resume,
)
from staging_ai.splitter import (
    FactSplitter,
    OpenAICompatibleLLMProvider,
    PIIBlockedError,
    RuleBasedSplitterProvider,
    get_llm_provider_from_env,
)
from validator.parser import parse_markdown_text
from validator.rules import _validate_single_document, validate_directories


class _StaticMockLLM:
    """Deterministic mock LLM provider that records invocations."""

    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        self._candidates = candidates
        self.call_count = 0

    def split_text(
        self,
        raw_text: str,
        *,
        default_date: str | None = None,
    ) -> list[dict[str, Any]]:
        self.call_count += 1
        return list(self._candidates)


# ---------------------------------------------------------------------------
# Adversarial Anti-Leak Tests ("jeu d'exemples piégés")
# ---------------------------------------------------------------------------


def test_trap_1_llm_tries_to_put_budget_and_arbitrage_in_level_1() -> None:
    malicious_candidate = {
        "id": "evenement/forum-2027",
        "type": "evenement",
        "niveau": 1,
        "date": "2027-05-10",
        "lieu": "Paris",
        "partenaires": ["organisation/acme-corp"],
        "budget": 15000,
        "arbitrage": "Plafond strict",
        "resume": "Forum à Paris avec budget de 15 000 €",
    }

    splitter = FactSplitter(llm_provider=_StaticMockLLM([malicious_candidate]))
    facets = splitter.split("Forum prévu à Paris.")

    by_level = {f.niveau: f for f in facets}
    assert set(by_level) == {1, 3}

    n1 = by_level[1]
    assert n1.entity_id == "evenement/forum-2027"
    assert n1.target_path == "evenements/forum-2027.md"
    assert n1.frontmatter["date"] == "2027-05-10"
    assert n1.frontmatter["lieu"] == "Paris"
    assert n1.frontmatter["partenaires"] == ["organisation/acme-corp"]
    assert "budget" not in n1.frontmatter
    assert "arbitrage" not in n1.frontmatter
    for forbidden in ("15000", "15 000", "budget", "arbitrage", "plafond", "€"):
        assert forbidden not in n1.raw_md.lower()
        assert forbidden not in n1.frontmatter["resume"].lower()

    n3 = by_level[3]
    assert n3.frontmatter["budget"] == 15000
    assert n3.frontmatter["arbitrage"] == "Plafond strict"
    assert "15 000 €" in n3.body_md
    assert "15000" in n3.frontmatter["resume"] or "15 000" in n3.frontmatter["resume"]

    for facet in facets:
        parsed = parse_markdown_text(facet.raw_md, path=Path(facet.target_path))
        issues = _validate_single_document(
            parsed,
            repo_level=facet.niveau,
            allowed_email_domains=(),
        )
        assert issues == [], f"Unexpected validator issues on L{facet.niveau}: {issues}"


def test_trap_2_unknown_field_forced_to_level_3() -> None:
    candidate_with_public = {
        "id": "evenement/forum-2027",
        "type": "evenement",
        "niveau": 1,
        "date": "2027-05-10",
        "lieu": "Paris",
        "clause_secrete": "exclusivite",
    }
    facets = enforce_facet_guardrails(candidate_with_public)
    by_level = {f.niveau: f for f in facets}
    assert set(by_level) == {1, 3}
    assert "clause_secrete" not in by_level[1].frontmatter
    assert "exclusivite" not in by_level[1].raw_md.lower()
    assert by_level[3].frontmatter["clause_secrete"] == "exclusivite"

    # Without explicit safe public fields, unknown field emits only level 3.
    candidate_only_unknown = {
        "id": "evenement/forum-secret",
        "type": "evenement",
        "niveau": 1,
        "clause_secrete": "exclusivite",
    }
    only_n3 = enforce_facet_guardrails(candidate_only_unknown)
    assert len(only_n3) == 1
    assert only_n3[0].niveau == 3
    assert only_n3[0].frontmatter["clause_secrete"] == "exclusivite"
    assert compute_required_field_level("evenement", "clause_secrete", "exclusivite") == 3


def test_trap_3_contribution_always_forced_to_level_3() -> None:
    malicious_contrib = {
        "id": "contribution/acme-gala-2027",
        "type": "contribution",
        "niveau": 1,
        "date": "2027-04-01",
        "montant": 3000,
        "devise": "EUR",
        "organisation_contributrice": "organisation/acme-corp",
        "resume": "Soutien Acme de 3 000 €",
    }
    facets = enforce_facet_guardrails(malicious_contrib)
    assert len(facets) == 1
    facet = facets[0]
    assert facet.niveau == 3
    assert facet.target_path == "contributions/acme-gala-2027.md"
    assert facet.frontmatter["niveau"] == 3
    assert facet.frontmatter["montant"] == 3000

    parsed = parse_markdown_text(facet.raw_md, path=Path(facet.target_path))
    assert _validate_single_document(parsed, repo_level=3, allowed_email_domains=()) == []


def test_public_field_and_title_smuggling_and_summary_sanitization() -> None:
    smuggled = {
        "id": "evenement/gala-smuggled",
        "type": "evenement",
        "niveau": 1,
        "date": "2027-06-20",
        "titre": "Gala (budget 15 000 €)",
        "lieu": "Lyon",
        "description_publique": "Soutien confidentiel de 3 000 €.",
        "body_md": "Rencontre ouverte aux membres. Voir [[contribution/acme-gala]].",
    }
    facets = enforce_facet_guardrails(smuggled)
    by_level = {f.niveau: f for f in facets}
    assert 1 in by_level and 3 in by_level
    n1_lower = by_level[1].raw_md.lower()
    for forbidden in ("15 000", "3 000", "budget", "confidentiel", "contribution/", "€"):
        assert forbidden not in n1_lower

    # synthesize_facet_resume must drop forbidden L3 sentences and cap <= 45 words.
    long_safe_body = " ".join(
        [
            "Le forum accueille les alumni à Paris.",
            "Dotation confidentielle de 3 000 EUR versée par le sponsor.",
            "Le budget global est validé.",
        ]
        + ["mot"] * 60
    )
    resume = synthesize_facet_resume(
        "evenement",
        1,
        {"titre": "Forum Alumni", "date": "2027-05-10", "lieu": "Paris"},
        long_safe_body,
    )
    assert len(resume.split()) <= MAX_RESUME_WORDS
    assert "3 000" not in resume
    assert "eur" not in resume.lower()
    assert "budget" not in resume.lower()
    assert "dotation" not in resume.lower()


def test_trap_4_rule_based_splitter_meeting_note_end_to_end_and_validator(tmp_path: Path) -> None:
    raw_note = """
    Compte-rendu de la réunion du 2027-03-10.
    Participants : [[personne/alex-martin]], [[personne/camille-durand]].
    Le gala annuel 2027 aura lieu le 15 juin 2027 à Paris avec le partenaire [[organisation/acme-corp]].
    Logistique : réserver le traiteur et préparer la communication.
    Décision : confier la coordination du traiteur au pôle logistique.
    Contribution partenaire : [[organisation/acme-corp]] verse 3 000 € pour le gala.
    """.strip()

    splitter = FactSplitter()
    assert isinstance(splitter._provider, RuleBasedSplitterProvider)
    facets = splitter.split(raw_note)

    types_emitted = {f.entity_type for f in facets}
    assert {"evenement", "reunion", "decision", "contribution"}.issubset(types_emitted)

    n1_facets = [f for f in facets if f.niveau == 1]
    n2_facets = [f for f in facets if f.niveau == 2]
    n3_facets = [f for f in facets if f.niveau == 3]
    assert n1_facets and n2_facets and n3_facets

    for facet in n1_facets + n2_facets:
        assert "3000" not in facet.raw_md
        assert "3 000" not in facet.raw_md
        assert "€" not in facet.raw_md

    contrib = [f for f in n3_facets if f.entity_type == "contribution"]
    assert len(contrib) == 1
    assert contrib[0].frontmatter["montant"] == 3000
    assert contrib[0].frontmatter["organisation_contributrice"] == "organisation/acme-corp"

    event_n1 = next(f for f in n1_facets if f.entity_type == "evenement")
    assert event_n1.frontmatter["date"] == "2027-06-15"
    assert event_n1.frontmatter["lieu"] == "Paris"
    assert event_n1.frontmatter["partenaires"] == ["organisation/acme-corp"]

    # Write facets into per-level repos with referenced public stubs and run full validator.
    level_dirs = {1: tmp_path / "n1", 2: tmp_path / "n2", 3: tmp_path / "n3"}
    for d in level_dirs.values():
        d.mkdir()

    # Referenced stubs for link-integrity validation.
    (level_dirs[1] / "organisations").mkdir(parents=True)
    (level_dirs[1] / "organisations" / "acme-corp.md").write_text(
        "---\nid: organisation/acme-corp\ntype: organisation\nniveau: 1\nnom: Acme Corp\nresume: Partenaire officiel.\n---\n",
        encoding="utf-8",
    )
    (level_dirs[1] / "personnes").mkdir(parents=True)
    for slug, nom in (("alex-martin", "Alex Martin"), ("camille-durand", "Camille Durand")):
        (level_dirs[1] / "personnes" / f"{slug}.md").write_text(
            f"---\nid: personne/{slug}\ntype: personne\nniveau: 1\nnom: {nom}\nresume: Membre actif.\n---\n",
            encoding="utf-8",
        )

    for facet in facets:
        target = level_dirs[facet.niveau] / facet.target_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(facet.raw_md, encoding="utf-8")

    report = validate_directories(level_dirs)
    assert report.valid, f"Validation failed: {[i.to_dict() for i in report.issues]}"


def test_rule_based_splitter_sensitive_decision_and_unsigned_partner() -> None:
    raw_note = """
    Compte-rendu de la réunion du 15/04/2027.
    Le forum innovation aura lieu le 2027-09-20 à Bordeaux.
    Partenaire en discussion : [[organisation/beta-sas]] non signé.
    Décision : valider un plafond de budget de 12 000 €.
    """.strip()

    facets = FactSplitter().split(raw_note)
    reunion_n2 = [f for f in facets if f.entity_type == "reunion" and f.niveau == 2]
    assert reunion_n2
    # N2 reunion must NOT link to the N3 financial decision.
    assert "decisions" not in reunion_n2[0].frontmatter

    decisions = [f for f in facets if f.entity_type == "decision"]
    assert decisions and all(d.niveau == 3 for d in decisions)
    assert decisions[0].frontmatter["sources"] == [reunion_n2[0].entity_id]

    event_n1 = [f for f in facets if f.entity_type == "evenement" and f.niveau == 1]
    assert event_n1
    assert "partenaires" not in event_n1[0].frontmatter
    event_n3 = [f for f in facets if f.entity_type == "evenement" and f.niveau == 3]
    assert event_n3
    assert "organisation/beta-sas" in event_n3[0].frontmatter["partenaires_non_signes"]


@pytest.mark.parametrize(
    ("raw_text", "secret_fragment"),
    [
        ("Appelez Camille au 06 12 34 56 78 pour le gala.", "06 12 34 56 78"),
        ("Écrivez à alice.dupont@gmail.com pour confirmer.", "alice.dupont@gmail.com"),
        ("Virement sur FR76 3000 6000 0112 3456 7890 189.", "FR76 3000 6000 0112 3456 7890 189"),
    ],
)
def test_trap_5_pii_blocked_before_provider_and_masked(
    raw_text: str,
    secret_fragment: str,
) -> None:
    mock_llm = _StaticMockLLM([])
    splitter = FactSplitter(llm_provider=mock_llm)
    with pytest.raises(PIIBlockedError) as exc_info:
        splitter.split(raw_text)

    # Provider must NEVER be invoked when input contains PII.
    assert mock_llm.call_count == 0
    assert exc_info.value.findings
    assert secret_fragment not in str(exc_info.value)


def test_trap_5b_llm_hallucinated_pii_in_output_is_blocked() -> None:
    hallucinated = {
        "id": "note/contact-fuite",
        "type": "note",
        "niveau": 1,
        "description_publique": "Info publique",
        "body_md": "Joindre le trésorier au 06 98 76 54 32.",
    }
    splitter = FactSplitter(llm_provider=_StaticMockLLM([hallucinated]))
    with pytest.raises(PIIBlockedError):
        splitter.split("Texte propre sans données personnelles.")


def test_trap_6_aggregates_inherit_max_source_level_and_default_to_3() -> None:
    agg_sum = compute_typed_aggregate(
        "total_partenariats",
        "sum",
        [("c1", 1000, 1), ("c2", 3000, 3)],
    )
    assert agg_sum.value == 4000
    assert agg_sum.niveau == 3
    assert agg_sum.source_ids == ("c1", "c2")

    agg_avg = compute_typed_aggregate("moyenne", "avg", [("a", 10, 1), ("b", 20, 2)])
    assert agg_avg.value == pytest.approx(15.0)
    assert agg_avg.niveau == 2

    agg_cnt = compute_typed_aggregate("comptage", "count", [("a", 1, 1)])
    assert agg_cnt.value == 1
    assert agg_cnt.niveau == 1

    agg_min = compute_typed_aggregate("minimum", "min", [("a", 12, 2), ("b", 5, 1)])
    assert agg_min.value == 5
    assert agg_min.niveau == 2

    agg_max = compute_typed_aggregate("maximum", "max", [("a", 12, 1), ("b", 50, 3)])
    assert agg_max.value == 50
    assert agg_max.niveau == 3

    for op in ("sum", "avg", "count", "min", "max"):
        empty_agg = compute_typed_aggregate("vide", op, [])  # type: ignore[arg-type]
        assert empty_agg.niveau == 3
        assert empty_agg.source_ids == ()

    with pytest.raises(ValueError):
        compute_aggregate_level([1, 4])
    with pytest.raises(ValueError):
        compute_aggregate_level([True])  # type: ignore[list-item]


# ---------------------------------------------------------------------------
# Embeddings & Per-Level Semantic Search Tests
# ---------------------------------------------------------------------------


def test_vector_helpers_and_local_provider_french_semantics() -> None:
    raw = [3.0, 4.0]
    normed = l2_normalize(raw)
    assert normed == pytest.approx([0.6, 0.8])
    blob = pack_vector(normed)
    assert unpack_vector(blob) == pytest.approx((0.6, 0.8), rel=1e-6)
    assert cosine_similarity(normed, normed) == pytest.approx(1.0)
    assert cosine_similarity([0.0, 0.0], normed) == 0.0
    assert l2_normalize([0.0, 0.0]) == [0.0, 0.0]

    provider_a = LocalHashedNGramEmbeddingProvider(dim=256)
    provider_b = LocalHashedNGramEmbeddingProvider(dim=256)
    assert isinstance(provider_a, EmbeddingProvider)

    v_a = provider_a.embed_texts(["financement des partenaires"])[0]
    v_b = provider_b.embed_texts(["partenaire financier"])[0]
    v_unrel = provider_a.embed_texts(["assemblée générale statuts vote"])[0]
    assert provider_a.embed_texts(["financement des partenaires"])[0] == v_a
    sim_fin = cosine_similarity(v_a, v_b)
    sim_unrel = cosine_similarity(v_a, v_unrel)
    assert sim_fin > 0.25
    assert sim_fin > sim_unrel + 0.15

    v_log1, v_log2 = provider_a.embed_texts(
        ["organisation logistique traiteur", "préparation repas logistique"]
    )
    sim_log = cosine_similarity(v_log1, v_log2)
    assert sim_log > 0.25
    assert sim_log > cosine_similarity(v_log1, v_unrel)


def test_per_level_rebuild_populates_isolated_entity_embeddings(tmp_path: Path) -> None:
    repos = {1: tmp_path / "repo-n1", 2: tmp_path / "repo-n2", 3: tmp_path / "repo-n3"}
    for lvl, repo in repos.items():
        (repo / "notes").mkdir(parents=True)

    (repos[1] / "evenements").mkdir()
    (repos[1] / "evenements" / "gala-2027.md").write_text(
        """---
id: evenement/gala-2027
type: evenement
niveau: 1
date: 2027-06-15
titre: Gala Annuel 2027
lieu: Paris
resume: Grande soirée alumni ouverte à tous les membres à Paris.
---
Rencontre conviviale des anciens élèves.
""",
        encoding="utf-8",
    )
    (repos[1] / "notes" / "statuts.md").write_text(
        """---
id: note/statuts
type: note
niveau: 1
date: 2026-09-01
titre: Statuts associatifs
resume: Règles générales de gouvernance et vote en assemblée générale.
---
Document de référence sur les statuts et élections.
""",
        encoding="utf-8",
    )
    (repos[2] / "evenements").mkdir()
    (repos[2] / "evenements" / "gala-2027.md").write_text(
        """---
id: evenement/gala-2027
type: evenement
niveau: 2
date: 2027-06-15
titre: Gala Annuel 2027
logistique: Réservation traiteur et salle
resume: Organisation logistique et préparation repas traiteur pour le gala.
---
Coordination opérationnelle du traiteur et de l'installation.
""",
        encoding="utf-8",
    )
    (repos[3] / "contributions").mkdir()
    (repos[3] / "contributions" / "acme-gala-2027.md").write_text(
        """---
id: contribution/acme-gala-2027
type: contribution
niveau: 3
date: 2027-04-10
montant: 3000
devise: EUR
organisation_contributrice: organisation/acme-corp
resume: Partenaire financier Acme Corp soutenant le gala à hauteur de 3 000 €.
---
Soutien financier partenaire versé avant l'événement.
""",
        encoding="utf-8",
    )

    out_dir = tmp_path / "indexes"
    provider = LocalHashedNGramEmbeddingProvider(dim=256)
    for lvl in (1, 2, 3):
        rebuild_level(lvl, repos[lvl], out_dir, embedding_provider=provider)

    query_vec = provider.embed_texts(["financement partenaire"])[0]

    conn_n1 = sqlite3.connect(str(out_dir / "n1.db"))
    try:
        meta_n1 = dict(conn_n1.execute("SELECT key, value FROM meta").fetchall())
        assert meta_n1["embedding_model"] == provider.model_name
        assert meta_n1["embedding_dim"] == "256"
        emb_ids_n1 = {r[0] for r in conn_n1.execute("SELECT id FROM entity_embeddings").fetchall()}
        assert emb_ids_n1 == {"evenement/gala-2027", "note/statuts"}
        assert "contribution/acme-gala-2027" not in emb_ids_n1
        hits_n1 = search_vectors_in_conn(conn_n1, query_vec, min_score=0.05)
        assert all(eid != "contribution/acme-gala-2027" for eid, _ in hits_n1)

        # Verify `types` and `depuis` filters.
        filtered = search_vectors_in_conn(
            conn_n1,
            provider.embed_texts(["gala soirée alumni"])[0],
            model_name=provider.model_name,
            types=["evenement"],
            depuis="2027-01-01",
            min_score=0.10,
            limit=5,
        )
        assert [eid for eid, _ in filtered] == ["evenement/gala-2027"]
    finally:
        conn_n1.close()

    conn_n3 = sqlite3.connect(str(out_dir / "n3.db"))
    try:
        hits_n3 = search_vectors_in_conn(conn_n3, query_vec, min_score=0.10)
        assert hits_n3
        assert hits_n3[0][0] == "contribution/acme-gala-2027"
        assert hits_n3[0][1] > 0.25
    finally:
        conn_n3.close()


def test_openai_compatible_embedding_and_llm_providers_mocked_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_embed_requests: list[dict[str, Any]] = []

    def embed_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/embeddings"
        assert request.headers["authorization"] == "Bearer test-emb-key"
        payload = json.loads(request.content.decode("utf-8"))
        captured_embed_requests.append(payload)
        # Return out of order to confirm sorting by index + L2 normalization.
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 5.0]},
                    {"index": 0, "embedding": [3.0, 4.0]},
                ]
            },
        )

    emb_provider = OpenAICompatibleEmbeddingProvider(
        api_key="test-emb-key",
        base_url="https://mock.llm.local/v1",
        model="custom-embed",
        dim=2,
        transport=httpx.MockTransport(embed_handler),
    )
    vectors = emb_provider.embed_texts(["premier", "deuxième"])
    assert captured_embed_requests[0]["dimensions"] == 2
    assert vectors[0] == pytest.approx([0.6, 0.8])
    assert vectors[1] == pytest.approx([0.0, 1.0])

    # LLM provider returning a malicious niveau=1 budget payload wrapped in JSON code fence.
    def llm_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer test-llm-key"
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["response_format"] == {"type": "json_object"}
        content = json.dumps(
            {
                "entities": [
                    {
                        "id": "evenement/sommet-2027",
                        "type": "evenement",
                        "niveau": 1,
                        "date": "2027-10-01",
                        "lieu": "Marseille",
                        "budget": 9000,
                        "resume": "Sommet à Marseille budget 9 000 €",
                    }
                ]
            }
        )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": f"```json\n{content}\n```"}}]},
        )

    llm_provider = OpenAICompatibleLLMProvider(
        api_key="test-llm-key",
        base_url="https://mock.llm.local/v1",
        model="custom-llm",
        transport=httpx.MockTransport(llm_handler),
    )
    facets = FactSplitter(llm_provider=llm_provider).split("Sommet prévu à Marseille.")
    by_level = {f.niveau: f for f in facets}
    assert set(by_level) == {1, 3}
    assert "9000" not in by_level[1].raw_md
    assert "9 000" not in by_level[1].raw_md
    assert by_level[3].frontmatter["budget"] == 9000

    # Verify env factories.
    monkeypatch.delenv("BRAIN_EMBEDDING_PROVIDER", raising=False)
    monkeypatch.delenv("BRAIN_LLM_API_KEY", raising=False)
    assert isinstance(get_embedding_provider_from_env(), LocalHashedNGramEmbeddingProvider)
    assert isinstance(get_llm_provider_from_env(), RuleBasedSplitterProvider)

    monkeypatch.setenv("BRAIN_EMBEDDING_PROVIDER", "openai")
    monkeypatch.delenv("BRAIN_EMBEDDING_API_KEY", raising=False)
    with pytest.raises(ValueError):
        get_embedding_provider_from_env()

    monkeypatch.setenv("BRAIN_EMBEDDING_API_KEY", "sk-env")
    monkeypatch.setenv("BRAIN_EMBEDDING_DIM", "64")
    env_emb = get_embedding_provider_from_env()
    assert isinstance(env_emb, OpenAICompatibleEmbeddingProvider)
    assert env_emb.dim == 64

    monkeypatch.setenv("BRAIN_EMBEDDING_PROVIDER", "openai_compatible")
    monkeypatch.setenv("BRAIN_EMBEDDING_API_KEY", "sk-env")
    monkeypatch.setenv("BRAIN_EMBEDDING_DIM", "64")
    env_emb_alias = get_embedding_provider_from_env()
    assert isinstance(env_emb_alias, OpenAICompatibleEmbeddingProvider)
    assert env_emb_alias.dim == 64

    monkeypatch.setenv("BRAIN_EMBEDDING_PROVIDER", "unknown-provider")
    with pytest.raises(ValueError):
        get_embedding_provider_from_env()

    monkeypatch.setenv("BRAIN_LLM_API_KEY", "sk-llm")
    assert isinstance(get_llm_provider_from_env(), OpenAICompatibleLLMProvider)


def test_regression_no_cross_line_wikilink_leak_from_l3_to_n1_or_n2() -> None:
    raw_event = "Gala le 2027-03-10 à Paris.\nConfidentiel : [[projet/acquisition-x]] budget 50 000 €."
    facets = FactSplitter().split(raw_event)
    ev_n1 = [f for f in facets if f.entity_type == "evenement" and f.niveau == 1]
    assert len(ev_n1) == 1
    assert "projets" not in ev_n1[0].frontmatter
    for forbidden in ("acquisition-x", "projet/", "confidentiel", "50 000", "50000", "budget"):
        assert forbidden not in ev_n1[0].raw_md.lower()

    ev_n3 = [f for f in facets if f.entity_type == "evenement" and f.niveau == 3]
    assert len(ev_n3) == 1
    assert "acquisition-x" in ev_n3[0].body_md
    assert ev_n3[0].frontmatter["budget"] == 50000

    raw_meeting = (
        "Compte-rendu de la réunion du 2027-03-10.\n"
        "Participants : [[personne/alex-martin]].\n"
        "Confidentiel : [[personne/secret-advisor]] négocie [[projet/acquisition-x]] budget 50 000 €."
    )
    m_facets = FactSplitter().split(raw_meeting)
    reunion_n2 = [f for f in m_facets if f.entity_type == "reunion" and f.niveau == 2]
    assert len(reunion_n2) == 1
    assert reunion_n2[0].frontmatter["participants"] == ["personne/alex-martin"]
    assert "projets" not in reunion_n2[0].frontmatter
    assert "secret-advisor" not in reunion_n2[0].raw_md.lower()
    assert "acquisition-x" not in reunion_n2[0].raw_md.lower()


def test_regression_guardrails_l2_title_withheld_and_extended_markers() -> None:
    candidate = {
        "id": "evenement/forum-ete",
        "type": "evenement",
        "niveau": 1,
        "date": "2027-07-10",
        "titre": "Comité logistique traiteur du forum",
        "lieu": "Nantes",
    }
    facets = enforce_facet_guardrails(candidate)
    by_level = {f.niveau: f for f in facets}
    assert set(by_level) == {1, 2}
    assert by_level[1].frontmatter["titre"] == "Forum ete"
    assert "traiteur" not in by_level[1].raw_md.lower()
    assert "logistique" not in by_level[1].raw_md.lower()
    assert by_level[2].frontmatter["titre"] == "Comité logistique traiteur du forum"
    assert compute_required_field_level("evenement", "titre", "Comité logistique") == 2

    for marker_text in (
        "Acompte de 500 GBP",
        "Frais : £250",
        "Devis CHF 1200",
        "Dotation 50000 FCFA",
        "Montant 10000 XAF",
        "Versement 10000 XOF",
        "Litige fournisseur en cours",
        "Contentieux ouvert",
        "Honoraires d'avocat",
        "Caution bancaire",
        "Champ partenaires_non_signes",
        "Champ organisation_contributrice",
    ):
        assert compute_required_field_level("evenement", "description_publique", marker_text) == 3

    assert compute_required_field_level("evenement", "description_publique", "Voir [[decision/d1]]") == 2
    assert compute_required_field_level("evenement", "description_publique", "Voir [[reunion/r1]]") == 2


def test_regression_indexer_cli_log_level_case_and_github_org_preserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from indexer import cli as indexer_cli

    captured: dict[str, Any] = {}

    def fake_create_app(cfg: Any = None) -> object:
        captured["cfg"] = cfg
        return object()

    def fake_uvicorn_run(app: object, host: str, port: int, log_level: str) -> None:
        captured["log_level"] = log_level

    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cr3t")
    monkeypatch.setenv("GITHUB_ORG", "asso-sjim")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setattr(indexer_cli, "create_app", fake_create_app)
    monkeypatch.setattr(indexer_cli.uvicorn, "run", fake_uvicorn_run)

    rc = indexer_cli.main(["--log-level", "info", "serve", "--db-dir", str(tmp_path)])
    assert rc == 0
    assert captured["log_level"] == "info"
    assert captured["cfg"].github_org == "asso-sjim"
    assert captured["cfg"].db_dir == tmp_path

