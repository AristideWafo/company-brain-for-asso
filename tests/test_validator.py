"""Comprehensive tests for schemas, templates, testdata fixtures, and validator CLI."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from schemas.db_contract import DEFAULT_FALLBACK_LEVEL, ENTITY_TYPES, FIELD_MIN_LEVELS
from schemas.loader import get_field_min_level, get_schema
from validator.cli import main as cli_main
from validator.parser import ParseError, parse_markdown_file, parse_markdown_text
from validator.rgpd import scan_document, scan_text
from validator.rules import validate_directories

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTDATA_DIR = REPO_ROOT / "testdata"
TEMPLATES_DIR = REPO_ROOT / "templates"


def _write_doc(path: Path, frontmatter_yaml: str, body: str = "Corps de test.\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter_yaml.strip()}\n---\n\n{body}", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Schemas & loader
# ---------------------------------------------------------------------------


def test_all_eight_schemas_valid_and_annotated() -> None:
    assert len(ENTITY_TYPES) == 8
    for entity_type in ENTITY_TYPES:
        schema = get_schema(entity_type)
        Draft202012Validator.check_schema(schema)
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert {"id", "type", "niveau", "resume"}.issubset(set(schema["required"]))
        assert schema["properties"]["type"]["const"] == entity_type
        assert schema["properties"]["niveau"]["enum"] == [1, 2, 3]
        assert schema["properties"]["id"]["pattern"] == f"^{entity_type}/[a-z0-9][a-z0-9-]*$"

        for prop_name, prop_schema in schema["properties"].items():
            assert "x-default-level" in prop_schema, (
                f"{entity_type}.{prop_name} missing x-default-level"
            )
            assert prop_name in FIELD_MIN_LEVELS, (
                f"{entity_type}.{prop_name} missing from FIELD_MIN_LEVELS"
            )
            assert prop_schema["x-default-level"] == FIELD_MIN_LEVELS[prop_name]
            assert get_field_min_level(entity_type, prop_name) == FIELD_MIN_LEVELS[prop_name]


def test_schema_loader_fallback_and_errors() -> None:
    assert get_field_min_level("evenement", "montant") == 3
    assert get_field_min_level("note", "unknown_custom_field") == DEFAULT_FALLBACK_LEVEL == 3
    assert get_field_min_level("projet", "date") == 1
    assert get_field_min_level("projet", "taches") == 2

    # Mutation of returned schema dict must not affect cached copy.
    schema = get_schema("note")
    schema["properties"]["resume"]["x-default-level"] = 99
    assert get_field_min_level("note", "resume") == 1

    with pytest.raises(ValueError):
        get_schema("inconnu")
    with pytest.raises(ValueError):
        get_field_min_level("inconnu", "date")


# ---------------------------------------------------------------------------
# Templates & multi-level testdata fixtures
# ---------------------------------------------------------------------------


def test_all_templates_parse_and_validate(tmp_path: Path) -> None:
    for entity_type in ENTITY_TYPES:
        template_path = TEMPLATES_DIR / f"{entity_type}.md"
        assert template_path.is_file(), f"Missing template {template_path}"
        doc = parse_markdown_file(template_path)
        assert doc.frontmatter["type"] == entity_type
        assert scan_document(doc) == []

        level = doc.frontmatter["niveau"]
        level_dir = tmp_path / f"t_{entity_type}"
        level_dir.mkdir()
        shutil.copy2(template_path, level_dir / template_path.name)
        report = validate_directories({level: level_dir})
        assert report.valid, f"Template {entity_type}.md failed validation: {report.issues}"


def test_testdata_passes_100_percent_via_cli(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = cli_main(
        [
            "--n1",
            str(TESTDATA_DIR / "n1"),
            "--n2",
            str(TESTDATA_DIR / "n2"),
            "--n3",
            str(TESTDATA_DIR / "n3"),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert exit_code == 0, f"Unexpected errors: {payload}"
    assert payload["valid"] is True
    assert payload["error_count"] == 0
    assert payload["checked_files"] == 19

    # Verify all 8 entity types are exercised across testdata.
    observed_types: set[str] = set()
    for level_name in ("n1", "n2", "n3"):
        for md_file in (TESTDATA_DIR / level_name).rglob("*.md"):
            doc = parse_markdown_file(md_file)
            observed_types.add(doc.frontmatter["type"])
    assert observed_types == set(ENTITY_TYPES)


def test_testdata_anti_leak_isolation_of_financial_contribution() -> None:
    # Sensitive financial contribution 3000 / 3 000 € must exist ONLY in N3, never in N1 or N2.
    for forbidden_level in ("n1", "n2"):
        for md_file in (TESTDATA_DIR / forbidden_level).rglob("*.md"):
            content = md_file.read_text(encoding="utf-8")
            assert "3000" not in content
            assert "3 000" not in content
            assert "contribution/acme-gala-2027" not in content

    contrib_path = TESTDATA_DIR / "n3" / "contributions" / "acme-gala-2027.md"
    assert contrib_path.is_file()
    contrib_doc = parse_markdown_file(contrib_path)
    assert contrib_doc.frontmatter["niveau"] == 3
    assert contrib_doc.frontmatter["montant"] == 3000
    assert contrib_doc.frontmatter["devise"] == "EUR"
    assert contrib_doc.frontmatter["date_versement"] == "2026-12-15"
    assert contrib_doc.frontmatter["organisation_contributrice"] == "organisation/acme-corp"
    assert "evenement/gala-annuel-2027" in contrib_doc.frontmatter["evenements"]
    assert "3 000 €" in contrib_doc.frontmatter["resume"]


# ---------------------------------------------------------------------------
# Parser tests
# ---------------------------------------------------------------------------


def test_parser_normalizes_dates_and_extracts_references() -> None:
    raw = """---
id: reunion/2026-12-20-point
type: reunion
niveau: 2
date: 2026-12-20
participants:
  - personne/alex-martin
responsable: personne/camille-durand
resume: "Point d'étape."
---

Voir [[projet/ag-2027|AG 2027]] et [[evenement/gala-annuel-2027]].

```markdown
Ignorer [[personne/exemple-code-block]] dans un bloc de code.
```
"""
    doc = parse_markdown_text(raw)
    assert doc.frontmatter["date"] == "2026-12-20"
    assert isinstance(doc.frontmatter["date"], str)

    targets = {(ref.source_kind, ref.field, ref.target_id) for ref in doc.references}
    assert ("frontmatter", "participants", "personne/alex-martin") in targets
    assert ("frontmatter", "responsable", "personne/camille-durand") in targets
    assert ("wikilink", None, "projet/ag-2027") in targets
    assert ("wikilink", None, "evenement/gala-annuel-2027") in targets
    assert ("wikilink", None, "personne/exemple-code-block") not in targets


def test_parser_rejects_malformed_frontmatter() -> None:
    with pytest.raises(ParseError):
        parse_markdown_text("Sans frontmatter\n")
    with pytest.raises(ParseError):
        parse_markdown_text("---\nid: note/a\n")
    with pytest.raises(ParseError):
        parse_markdown_text("---\n- liste\n---\n")


# ---------------------------------------------------------------------------
# Rejection rule tests
# ---------------------------------------------------------------------------


def test_reject_resume_over_50_words(tmp_path: Path) -> None:
    n1 = tmp_path / "n1"
    fifty_words = " ".join(f"mot{i}" for i in range(50))
    _write_doc(
        n1 / "notes" / "ok.md",
        f"""
id: note/ok
type: note
niveau: 1
resume: "{fifty_words}"
""",
    )
    assert validate_directories({1: n1}).valid is True

    fifty_one_words = " ".join(f"mot{i}" for i in range(51))
    _write_doc(
        n1 / "notes" / "too-long.md",
        f"""
id: note/too-long
type: note
niveau: 1
resume: "{fifty_one_words}"
""",
    )
    report = validate_directories({1: n1})
    assert report.valid is False
    assert any(i.rule == "resume_length" and i.field == "resume" for i in report.issues)


def test_reject_montant_in_n1(tmp_path: Path) -> None:
    n1 = tmp_path / "n1"
    _write_doc(
        n1 / "evenements" / "gala.md",
        """
id: evenement/gala
type: evenement
niveau: 1
montant: 3000
resume: "Gala annuel."
""",
    )
    report = validate_directories({1: n1})
    assert report.valid is False
    assert any(i.rule == "field_min_level" and i.field == "montant" for i in report.issues)


def test_reject_unknown_field_in_n2_allowed_in_n3(tmp_path: Path) -> None:
    n2 = tmp_path / "n2"
    n3 = tmp_path / "n3"
    _write_doc(
        n2 / "notes" / "leak-field.md",
        """
id: note/leak-field
type: note
niveau: 2
champ_inconnu_sensible: "secret"
resume: "Note avec champ inconnu en N2."
""",
    )
    report_n2 = validate_directories({2: n2})
    assert report_n2.valid is False
    assert any(
        i.rule == "field_min_level" and i.field == "champ_inconnu_sensible"
        for i in report_n2.issues
    )

    _write_doc(
        n3 / "notes" / "ok-custom.md",
        """
id: note/ok-custom
type: note
niveau: 3
champ_inconnu_sensible: "secret"
resume: "Note avec champ inconnu autorisé en N3."
""",
    )
    assert validate_directories({3: n3}).valid is True


def test_reject_broken_wikilink(tmp_path: Path) -> None:
    n1 = tmp_path / "n1"
    _write_doc(
        n1 / "notes" / "broken.md",
        """
id: note/broken
type: note
niveau: 1
resume: "Note avec lien cassé."
""",
        body="Voir [[personne/inconnue]] pour plus de détails.\n",
    )
    report = validate_directories({1: n1})
    assert report.valid is False
    assert any(
        i.rule == "broken_link" and "personne/inconnue" in i.message for i in report.issues
    )


def test_reject_n1_linking_to_n3_only_contribution(tmp_path: Path) -> None:
    n1 = tmp_path / "n1"
    n3 = tmp_path / "n3"

    _write_doc(
        n1 / "organisations" / "acme-corp.md",
        """
id: organisation/acme-corp
type: organisation
niveau: 1
nom: "Acme Corp"
resume: "Partenaire annoncé."
""",
    )
    _write_doc(
        n1 / "evenements" / "gala.md",
        """
id: evenement/gala
type: evenement
niveau: 1
titre: "Gala"
partenaires:
  - organisation/acme-corp
resume: "Gala annuel."
""",
        body="Financement détaillé dans [[contribution/acme-gala-2027]].\n",
    )
    _write_doc(
        n3 / "contributions" / "acme-gala-2027.md",
        """
id: contribution/acme-gala-2027
type: contribution
niveau: 3
organisation_contributrice: organisation/acme-corp
evenements:
  - evenement/gala
montant: 3000
devise: "EUR"
date_versement: "2026-12-15"
resume: "Contribution de 3 000 €."
""",
    )

    report = validate_directories({1: n1, 3: n3})
    assert report.valid is False
    assert any(
        i.rule == "level_leak" and "contribution/acme-gala-2027" in i.message
        for i in report.issues
    )


def test_reject_frontmatter_relation_leak_and_n1_to_n2_leak(tmp_path: Path) -> None:
    n1 = tmp_path / "n1"
    n2 = tmp_path / "n2"
    n3 = tmp_path / "n3"

    _write_doc(
        n1 / "evenements" / "gala.md",
        """
id: evenement/gala
type: evenement
niveau: 1
partenaires:
  - organisation/traiteur-n2
projets:
  - contribution/secret-n3
resume: "Événement N1 avec fuite relationnelle."
""",
    )
    _write_doc(
        n2 / "organisations" / "traiteur-n2.md",
        """
id: organisation/traiteur-n2
type: organisation
niveau: 2
nom: "Traiteur N2"
resume: "Prestataire uniquement en N2."
""",
    )
    _write_doc(
        n3 / "contributions" / "secret-n3.md",
        """
id: contribution/secret-n3
type: contribution
niveau: 3
montant: 500
devise: "EUR"
resume: "Contribution N3."
""",
    )

    report = validate_directories({1: n1, 2: n2, 3: n3})
    assert report.valid is False
    leaks = [i for i in report.issues if i.rule == "level_leak"]
    assert any("organisation/traiteur-n2" in i.message for i in leaks)
    assert any("contribution/secret-n3" in i.message for i in leaks)


def test_reject_mismatched_id_prefix_and_frontmatter_phone(tmp_path: Path) -> None:
    n1 = tmp_path / "n1"
    _write_doc(
        n1 / "notes" / "bad-id.md",
        """
id: projet/wrong-prefix
type: note
niveau: 1
description_publique: "+33612345678"
resume: "Mauvais préfixe d'ID et téléphone dans frontmatter."
""",
    )
    report = validate_directories({1: n1})
    assert report.valid is False
    assert any(i.rule == "schema" and i.field == "id" for i in report.issues)
    assert any(i.rule == "rgpd" for i in report.issues)


@pytest.mark.parametrize(
    ("raw_scalar", "expected_prefix"),
    [
        ("0612345678", "061"),
        ("0612345670", "061"),
        ("0033612345678", "003"),
        ("+33612345678", "+33"),
    ],
)
def test_reject_unquoted_frontmatter_phone_scalars_without_duplicates(
    tmp_path: Path, raw_scalar: str, expected_prefix: str
) -> None:
    n3 = tmp_path / "n3"
    _write_doc(
        n3 / "notes" / "unquoted-tel.md",
        f"""
id: note/unquoted-tel
type: note
niveau: 3
date: 2026-12-16
contact: {raw_scalar}
resume: "Contribution de 3 000 € sans fuite."
""",
    )
    report = validate_directories({3: n3})
    assert report.valid is False
    rgpd_issues = [i for i in report.issues if i.rule == "rgpd"]
    assert len(rgpd_issues) == 1
    assert expected_prefix in rgpd_issues[0].message


def test_raw_frontmatter_phone_scan_avoids_false_positives_on_testdata() -> None:
    doc = parse_markdown_file(TESTDATA_DIR / "n3" / "contributions" / "acme-gala-2027.md")
    assert scan_document(doc) == []


def test_reject_email_and_phone_and_iban_with_allowlist_support(tmp_path: Path) -> None:
    n1 = tmp_path / "n1"
    _write_doc(
        n1 / "notes" / "pii.md",
        """
id: note/pii
type: note
niveau: 1
resume: "Fiche avec données personnelles interdites."
""",
        body=(
            "Contact: jean.dupont@gmail.com\n"
            "Bureau: contact@asso-exemple.org\n"
            "Mobile 1: 06 12 34 56 78\n"
            "Mobile 2: +33 6 12 34 56 78\n"
            "IBAN: FR76 3000 6000 0112 3456 7890 189\n"
        ),
    )

    report = validate_directories({1: n1})
    assert report.valid is False
    rgpd_issues = [i for i in report.issues if i.rule == "rgpd"]
    # 2 emails + 2 phones + 1 IBAN = 5 findings
    assert len(rgpd_issues) == 5

    # Allowlisting asso-exemple.org removes only that email finding, still blocking gmail/phones/IBAN.
    report_allow = validate_directories({1: n1}, allowed_email_domains=["asso-exemple.org"])
    assert report_allow.valid is False
    rgpd_allow_issues = [i for i in report_allow.issues if i.rule == "rgpd"]
    assert len(rgpd_allow_issues) == 4
    assert all("asso-exemple.org" not in i.message for i in rgpd_allow_issues)


def test_rgpd_no_false_positives_on_dates_ids_and_amounts() -> None:
    clean_text = (
        "Réunion reunion/2026-12-16-bureau le 2026-12-16 (ou 16/12/2026). "
        "Contribution de 3 000 € et budget global de 12 000 EUR (12000). "
        "Référence AG2027 et ISO27001."
    )
    assert scan_text(clean_text) == []


def test_reject_wrong_niveau_inside_n1_directory(tmp_path: Path) -> None:
    n1 = tmp_path / "n1"
    _write_doc(
        n1 / "notes" / "wrong-level.md",
        """
id: note/wrong-level
type: note
niveau: 2
resume: "Document N2 placé par erreur dans N1."
""",
    )
    report = validate_directories({1: n1})
    assert report.valid is False
    assert any(i.rule == "level_mismatch" and i.field == "niveau" for i in report.issues)


def test_decision_requires_date_and_personne_n2_requires_sources(tmp_path: Path) -> None:
    n1 = tmp_path / "n1"
    _write_doc(
        n1 / "decisions" / "sans-date.md",
        """
id: decision/sans-date
type: decision
niveau: 1
resume: "Décision sans date."
""",
    )
    report_dec = validate_directories({1: n1})
    assert report_dec.valid is False
    assert any(i.field == "date" for i in report_dec.issues)

    n2 = tmp_path / "n2"
    _write_doc(
        n2 / "personnes" / "alex.md",
        """
id: personne/alex
type: personne
niveau: 2
nom: "Alex"
pole: "Partenariats"
resume: "Responsable sans source ni date."
""",
    )
    report_pers = validate_directories({2: n2})
    assert report_pers.valid is False
    assert any(i.rule == "person_sourcing" and i.field == "sources" for i in report_pers.issues)
    assert any(i.rule == "person_sourcing" and i.field == "date" for i in report_pers.issues)


def test_cli_single_dir_and_error_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Single dir --dir + --level on testdata/n1 passes independently.
    assert cli_main(["--dir", str(TESTDATA_DIR / "n1"), "--level", "1"]) == 0
    out = capsys.readouterr().out
    assert "OK:" in out

    # Invalid flag combinations exit 1.
    assert cli_main(["--dir", str(TESTDATA_DIR / "n1")]) == 1
    assert cli_main(["--level", "1"]) == 1
    assert cli_main([]) == 1
    assert cli_main(["--n1", str(tmp_path / "missing")]) == 1
    _ = capsys.readouterr()

    # Rejection via CLI returns exit 1 and JSON error structure.
    bad_n1 = tmp_path / "bad_n1"
    _write_doc(
        bad_n1 / "notes" / "bad.md",
        """
id: note/bad
type: note
niveau: 1
resume: "Contient un téléphone 06 12 34 56 78."
""",
    )
    rc = cli_main(["--dir", str(bad_n1), "--level", "1", "--json"])
    assert rc == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["valid"] is False
    assert err_payload["error_count"] >= 1


@pytest.mark.parametrize(
    "pii_text",
    [
        "Tel NBSP: 06\u00a012\u00a034\u00a056\u00a078",
        "Tel narrow NBSP: 06\u202f12\u202f34\u202f56\u202f78",
        "Tel intl NBSP: +33\u00a06\u202f12\u00a034\u00a056\u00a078",
        "Tel 4-3-3: 0612 345 678",
        "Tel 2-3-3-2: 06 123 456 78",
        "IBAN minuscule: fr76 3000 6000 0112 3456 7890 189",
    ],
)
def test_rgpd_detects_unicode_spaces_3digit_phones_and_lowercase_iban(pii_text: str) -> None:
    findings = scan_text(pii_text)
    assert len(findings) == 1


def test_rgpd_detects_pii_in_frontmatter_dict_keys_without_echoing_raw_key(tmp_path: Path) -> None:
    n1 = tmp_path / "n1"
    _write_doc(
        n1 / "notes" / "key-pii.md",
        """
id: note/key-pii
type: note
niveau: 1
meta:
  "alice.secret@gmail.com": "contact"
resume: "Note propre."
""",
    )
    report = validate_directories({1: n1})
    assert report.valid is False
    rgpd_issues = [i for i in report.issues if i.rule == "rgpd"]
    assert len(rgpd_issues) == 1
    assert "alice.secret@gmail.com" not in rgpd_issues[0].message
    assert "alice.secret@gmail.com" not in (rgpd_issues[0].field or "")

