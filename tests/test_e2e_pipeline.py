"""End-to-end integration and anti-leak verification across testdata -> validator -> indexer -> gateway."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gateway.facets import chercher, chronologie, contexte, get_index, lire
from indexer.cli import main as indexer_main
from validator.cli import main as validate_main

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTDATA_DIR = REPO_ROOT / "testdata"


@pytest.fixture()
def built_db_dir(tmp_path: Path) -> Path:
    """Validate real testdata/n1..n3 and build real SQLite databases n1.db, n2.db, n3.db."""
    rc = validate_main(
        [
            "--n1",
            str(TESTDATA_DIR / "n1"),
            "--n2",
            str(TESTDATA_DIR / "n2"),
            "--n3",
            str(TESTDATA_DIR / "n3"),
        ]
    )
    assert rc == 0, "Real testdata/n1..n3 must pass brain-validate with 0 errors"

    db_dir = tmp_path / "db"
    idx_rc = indexer_main(
        [
            "rebuild",
            "--all",
            "--n1",
            str(TESTDATA_DIR / "n1"),
            "--n2",
            str(TESTDATA_DIR / "n2"),
            "--n3",
            str(TESTDATA_DIR / "n3"),
            "--db-dir",
            str(db_dir),
        ]
    )
    assert idx_rc == 0
    assert (db_dir / "n1.db").is_file()
    assert (db_dir / "n2.db").is_file()
    assert (db_dir / "n3.db").is_file()
    return db_dir


def test_e2e_finaxis_3000_anti_leak_criterion(built_db_dir: Path) -> None:
    """V0 success criterion: Level 1 & Level 2 NEVER find '3000' or '3 000', Level 3 does."""
    # Even if n3.db is unreadable at OS level, Level 1 and Level 2 queries succeed cleanly
    n3_path = built_db_dir / "n3.db"
    n3_path.chmod(0o000)
    try:
        for lvl in (1, 2):
            for needle in ("3000", "3 000", "versement", "arbitrage"):
                res = chercher(built_db_dir, lvl, needle)
                assert res["total"] == 0
                assert res["resultats"] == []

            # Level 1/2 reading N3-only contribution gets uniform not_found
            missing = lire(built_db_dir, lvl, "contribution/does-not-exist")
            hidden = lire(built_db_dir, lvl, "contribution/acme-gala-2027")
            assert hidden.get("statut") == "not_found"
            assert set(hidden.keys()) == set(missing.keys())

            # Level 1 INDEX contains zero mention of 3000 or N3 decisions
            idx_md = get_index(built_db_dir, lvl)
            assert "3000" not in idx_md
            assert "3 000" not in idx_md
            assert "acme-gala-2027" not in idx_md
    finally:
        n3_path.chmod(0o644)

    # Level 1 sees Acme Corp as announced partner on gala-annuel-2027, without budget!
    ctx_n1 = contexte(built_db_dir, 1, "evenement/gala-annuel-2027")
    ctx_n1_str = json.dumps(ctx_n1, ensure_ascii=False)
    assert "organisation/acme-corp" in ctx_n1_str
    assert "3000" not in ctx_n1_str
    assert "3 000" not in ctx_n1_str
    assert "12000" not in ctx_n1_str
    assert "budget" not in ctx_n1.get("frontmatter", ctx_n1)

    # Level 3 sees full merged facets + 3 000 € contribution neighbor + search hit on "3000"
    hit_n3 = chercher(built_db_dir, 3, "3 000")
    hit_n3_str = json.dumps(hit_n3, ensure_ascii=False)
    assert "contribution/acme-gala-2027" in hit_n3_str

    ctx_n3 = contexte(built_db_dir, 3, "evenement/gala-annuel-2027")
    ctx_n3_str = json.dumps(ctx_n3, ensure_ascii=False)
    assert "contribution/acme-gala-2027" in ctx_n3_str
    assert "12000" in ctx_n3_str or "3 000" in ctx_n3_str


def test_e2e_project_chronology_across_levels(built_db_dir: Path) -> None:
    """Chronology for projet/ag-2027 exposes only authorized milestones at each level."""
    chrono_n1 = chronologie(built_db_dir, 1, "projet/ag-2027")
    chrono_n1_str = json.dumps(chrono_n1, ensure_ascii=False)
    assert "decision/2026-12-10-date-ag" in chrono_n1_str
    assert "reunion/2026-12-16-bureau" not in chrono_n1_str

    chrono_n3 = chronologie(built_db_dir, 3, "projet/ag-2027")
    chrono_n3_str = json.dumps(chrono_n3, ensure_ascii=False)
    assert "decision/2026-12-10-date-ag" in chrono_n3_str
    assert "reunion/2026-12-16-bureau" in chrono_n3_str
