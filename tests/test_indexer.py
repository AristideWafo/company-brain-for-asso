"""Comprehensive tests for indexer.builder, indexer.github_projects, indexer.webhook, and indexer.cli."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from indexer.builder import (
    LevelMismatchError,
    flatten_frontmatter_text,
    parse_frontmatter,
    rebuild_all,
    rebuild_level,
)
from indexer.cli import main as cli_main
from indexer.github_projects import (
    GitHubProjectsConfig,
    TaskRecord,
    fetch_project_tasks,
    parse_project_item,
)
from indexer.webhook import MAX_WEBHOOK_BYTES, create_app


def _write_md(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.lstrip("\n"), encoding="utf-8")
    return path


def _sign_github_payload(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.fixture()
def multi_level_repos(tmp_path: Path) -> dict[int, Path]:
    """Self-contained multi-level Markdown repositories in tmp_path."""
    n1 = tmp_path / "brain-n1"
    n2 = tmp_path / "brain-n2"
    n3 = tmp_path / "brain-n3"

    # Ignored files in N1
    _write_md(n1 / "README.md", "# Brain N1\nDocumentation.\n")
    _write_md(n1 / ".hidden.md", "---\nid: note/hidden\ntype: note\nniveau: 1\n---\nSecret")
    _write_md(n1 / ".obsidian" / "info.md", "---\nid: note/obs\ntype: note\nniveau: 1\n---\nObs")

    # N1 entities
    _write_md(
        n1 / "evenements" / "plumes-dor-2027.md",
        """
---
id: evenement/plumes-dor-2027
type: evenement
niveau: 1
titre: Gala des Plumes d'Or 2027
date: 2027-05-20
lieu: Paris
partenaires:
  - organisation/finaxis
resume: Soirée annuelle des alumni avec le partenaire Finaxis.
---

Présentation publique avec [[personne/aaron-ghemning]] et [[organisation/finaxis|Finaxis]].
""",
    )
    _write_md(
        n1 / "organisations" / "finaxis.md",
        """
---
id: organisation/finaxis
type: organisation
niveau: 1
nom: Finaxis
categorie: sponsor
resume: Entreprise partenaire de l'association.
---

Partenaire officiel de l'édition 2027.
""",
    )
    _write_md(
        n1 / "personnes" / "aaron-ghemning.md",
        """
---
id: personne/aaron-ghemning
type: personne
niveau: 1
nom: Aaron Ghemning
role_public: Responsable partenariats
resume: Membre actif en charge des relations partenaires.
---
""",
    )
    _write_md(
        n1 / "projets" / "ag-2027.md",
        """
---
id: projet/ag-2027
type: projet
niveau: 1
titre: Assemblée Générale 2027
statut: actif
echeance: 2027-01-30
resume: Préparation de l'assemblée générale annuelle.
---
""",
    )
    _write_md(
        n1 / "projets" / "archive-2025.md",
        """
---
id: projet/archive-2025
type: projet
niveau: 1
titre: Projet Archivé 2025
statut: archive
resume: Ancien projet terminé.
---
""",
    )

    # N2 entities
    _write_md(
        n2 / "evenements" / "plumes-dor-2027.md",
        """
---
id: evenement/plumes-dor-2027
type: evenement
niveau: 2
titre: Plumes d'Or 2027 — Logistique
date: 2027-05-20
organisateurs:
  - personne/xaviera-fomo
logistique: Traiteur confirmé et sono réservée.
resume: Organisation opérationnelle et logistique du gala.
---

Coordination avec [[personne/xaviera-fomo]] et [[personne/xaviera-fomo]].

---

Section post-séparateur pour vérifier la découpe YAML.
""",
    )
    _write_md(
        n2 / "reunions" / "2026-12-10-logistique.md",
        """
---
id: reunion/2026-12-10-logistique
type: reunion
niveau: 2
date: 2026-12-10
participants:
  - personne/xaviera-fomo
projets:
  - projet/ag-2027
resume: Point hebdomadaire du pôle logistique.
---

Voir aussi [[evenement/plumes-dor-2027]].
""",
    )
    (n2 / "tasks.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "local-task-n2",
                    "projet_id": "projet/ag-2027",
                    "title": "Réserver la salle AG",
                    "status": "In Progress",
                    "assignee": "xaviera-fomo",
                    "due_date": "2027-01-10",
                    "niveau": 2,
                },
                {
                    "task_id": "local-task-n3-ignored-in-n2",
                    "projet_id": "projet/ag-2027",
                    "title": "Valider enveloppe budgétaire confidentielle",
                    "status": "Todo",
                    "niveau": 3,
                },
            ]
        ),
        encoding="utf-8",
    )

    # N3 entities (including sensitive financial contribution 3 000 €)
    _write_md(
        n3 / "evenements" / "plumes-dor-2027.md",
        """
---
id: evenement/plumes-dor-2027
type: evenement
niveau: 3
titre: Plumes d'Or 2027 — Budget exécutif
date: 2027-05-20
budget: 12000
arbitrage: Plafond validé par le bureau restreint.
resume: Pilotage budgétaire confidentiel du gala.
---
""",
    )
    _write_md(
        n3 / "contributions" / "finaxis-plumes-dor-2027.md",
        """
---
id: contribution/finaxis-plumes-dor-2027
type: contribution
niveau: 3
titre: Contribution Finaxis Plumes d'Or 2027
montant: 3000
devise: EUR
date_versement: 2026-12-15
organisation_contributrice: organisation/finaxis
evenements:
  - evenement/plumes-dor-2027
resume: Soutien financier de 3 000 € accordé par Finaxis.
---

Versement de **3 000 €** validé par contrat signé pour [[evenement/plumes-dor-2027]].
""",
    )
    _write_md(
        n3 / "decisions" / "2026-12-16-partenariats.md",
        """
---
id: decision/2026-12-16-partenariats
type: decision
niveau: 3
date: 2026-12-16
participants:
  - personne/aaron-ghemning
resume: Partenariats confiés à Aaron sans intérim avant l'AG.
---
""",
    )

    return {1: n1, 2: n2, 3: n3}


def test_parse_frontmatter_handles_dates_and_body_hr() -> None:
    raw = (
        "\ufeff---\n"
        "id: note/test\n"
        "type: note\n"
        "niveau: 1\n"
        "date: 2026-12-16\n"
        "nested:\n"
        "  jalon: 2027-01-30\n"
        "---\n\n"
        "Intro\n\n---\n\nSuite\n"
    )
    fm, body = parse_frontmatter(raw)
    assert fm["date"] == "2026-12-16"
    assert fm["nested"]["jalon"] == "2027-01-30"
    assert "---\n\nSuite" in body


def test_flatten_frontmatter_excludes_internal_keys() -> None:
    text = flatten_frontmatter_text(
        {
            "id": "contribution/acme",
            "type": "contribution",
            "niveau": 3,
            "montant": 3000,
            "tags": ["sponsor", "gala"],
            "confidentiel": True,
        }
    )
    assert "3000" in text
    assert "sponsor" in text
    assert "contribution/acme" not in text
    assert "contribution" not in text


def test_rebuild_all_creates_isolated_dbs_and_readonly_snapshots(
    multi_level_repos: dict[int, Path],
    tmp_path: Path,
) -> None:
    db_dir = tmp_path / "db"
    results = rebuild_all(multi_level_repos, db_dir)

    assert set(results.keys()) == {1, 2, 3}
    assert results[1].entity_count == 5
    assert results[2].entity_count == 2
    assert results[2].task_count == 1
    assert results[3].entity_count == 3

    # Verify atomic build left zero temp files or WAL/SHM sidecars.
    created_files = sorted(p.name for p in db_dir.iterdir())
    assert created_files == ["n1.db", "n2.db", "n3.db"]

    # Verify read-only immutable URI open and non-immutable mode=ro on chmod 0555 directory.
    os.chmod(db_dir, 0o555)
    try:
        conn_n1 = sqlite3.connect(
            f"file:{db_dir / 'n1.db'}?mode=ro&immutable=1",
            uri=True,
        )
        conn_n1_ro = sqlite3.connect(f"file:{db_dir / 'n1.db'}?mode=ro", uri=True)
        conn_n2 = sqlite3.connect(f"file:{db_dir / 'n2.db'}?mode=ro&immutable=1", uri=True)
        conn_n3 = sqlite3.connect(f"file:{db_dir / 'n3.db'}?mode=ro&immutable=1", uri=True)

        # Journal mode must be DELETE for read-only container safety.
        assert conn_n1_ro.execute("PRAGMA journal_mode;").fetchone() == ("delete",)

        # Verify N1 entities, title resolution (titre -> nom -> id), and date resolution.
        n1_entities = {
            row[0]: row
            for row in conn_n1.execute(
                "SELECT id, type, niveau, date, title, source_path, frontmatter_json FROM entities"
            ).fetchall()
        }
        assert "note/hidden" not in n1_entities
        assert "note/obs" not in n1_entities
        assert n1_entities["evenement/plumes-dor-2027"][3] == "2027-05-20"
        assert n1_entities["evenement/plumes-dor-2027"][4] == "Gala des Plumes d'Or 2027"
        assert n1_entities["organisation/finaxis"][4] == "Finaxis"
        assert n1_entities["projet/ag-2027"][3] == "2027-01-30"
        # JSON date serialization must have produced ISO string.
        assert json.loads(n1_entities["evenement/plumes-dor-2027"][6])["date"] == "2027-05-20"

        # Verify anti-leak: 3000 / 3 000 € MUST NOT exist anywhere in n1.db or n2.db!
        assert (
            conn_n1.execute(
                "SELECT id FROM entities_fts WHERE entities_fts MATCH ?",
                ("3000",),
            ).fetchall()
            == []
        )
        assert (
            conn_n2.execute(
                "SELECT id FROM entities_fts WHERE entities_fts MATCH ?",
                ("3000",),
            ).fetchall()
            == []
        )
        n3_hits = conn_n3.execute(
            "SELECT id FROM entities_fts WHERE entities_fts MATCH ?",
            ("3000",),
        ).fetchall()
        assert n3_hits == [("contribution/finaxis-plumes-dor-2027",)]

        # Verify FTS5 finds N1 documents across title, resume, body, and frontmatter_text.
        assert conn_n1.execute(
            "SELECT id FROM entities_fts WHERE entities_fts MATCH ?",
            ("Paris",),
        ).fetchall() == [("evenement/plumes-dor-2027",)]

        # Verify edges (frontmatter + deduplicated wikilinks).
        n1_edges = conn_n1.execute(
            "SELECT source_id, target_id, relation, niveau FROM edges ORDER BY target_id, relation"
        ).fetchall()
        assert (
            "evenement/plumes-dor-2027",
            "organisation/finaxis",
            "partenaires",
            1,
        ) in n1_edges
        assert (
            "evenement/plumes-dor-2027",
            "organisation/finaxis",
            "wikilink",
            1,
        ) in n1_edges
        assert (
            "evenement/plumes-dor-2027",
            "personne/aaron-ghemning",
            "wikilink",
            1,
        ) in n1_edges

        n2_wikilinks = conn_n2.execute(
            "SELECT source_id, target_id, relation FROM edges "
            "WHERE source_id = ? AND relation = 'wikilink'",
            ("evenement/plumes-dor-2027",),
        ).fetchall()
        assert n2_wikilinks == [("evenement/plumes-dor-2027", "personne/xaviera-fomo", "wikilink")]

        n3_edges = conn_n3.execute(
            "SELECT source_id, target_id, relation FROM edges WHERE source_id = ?",
            ("contribution/finaxis-plumes-dor-2027",),
        ).fetchall()
        assert (
            "contribution/finaxis-plumes-dor-2027",
            "organisation/finaxis",
            "organisation_contributrice",
        ) in n3_edges

        # Verify N2 tasks filtering (only level 2 task stored).
        n2_tasks = conn_n2.execute("SELECT task_id, niveau FROM tasks").fetchall()
        assert n2_tasks == [("local-task-n2", 2)]

        # Verify meta keys and strict level isolation in index_markdown.
        meta_n1 = dict(conn_n1.execute("SELECT key, value FROM meta").fetchall())
        assert meta_n1["level"] == "1"
        assert meta_n1["entity_count"] == "5"
        assert meta_n1["built_at"].endswith("Z")
        idx_md = meta_n1["index_markdown"]
        assert "projet/ag-2027" in idx_md
        assert "projet/archive-2025" not in idx_md
        assert "evenement/plumes-dor-2027" in idx_md
        assert "organisation/finaxis" in idx_md
        assert "3 000" not in idx_md
        assert "3000" not in idx_md

        conn_n1.close()
        conn_n1_ro.close()
        conn_n2.close()
        conn_n3.close()
    finally:
        os.chmod(db_dir, 0o755)


def test_strict_level_guard_rejects_higher_level_in_n1(
    multi_level_repos: dict[int, Path],
    tmp_path: Path,
) -> None:
    db_dir = tmp_path / "db"
    rebuild_level(1, multi_level_repos[1], db_dir)

    # Inject an N3 document into N1 directory.
    leaked_file = multi_level_repos[1] / "contributions" / "leak.md"
    _write_md(
        leaked_file,
        """
---
id: contribution/leak-secret
type: contribution
niveau: 3
montant: 9999
resume: Document N3 placé par erreur dans N1.
---

Montant secret 9 999 €.
""",
    )

    with pytest.raises(LevelMismatchError) as exc_info:
        rebuild_level(1, multi_level_repos[1], db_dir, strict=True)
    assert isinstance(exc_info.value, ValueError)

    # Original n1.db must remain clean and untouched.
    conn = sqlite3.connect(f"file:{db_dir / 'n1.db'}?mode=ro&immutable=1", uri=True)
    assert (
        conn.execute(
            "SELECT id FROM entities WHERE id = ?",
            ("contribution/leak-secret",),
        ).fetchall()
        == []
    )
    conn.close()

    # Non-strict mode skips the mismatched document cleanly without leaking it.
    res = rebuild_level(1, multi_level_repos[1], db_dir, strict=False)
    assert res.skipped_files == ("contributions/leak.md",)
    conn = sqlite3.connect(f"file:{db_dir / 'n1.db'}?mode=ro&immutable=1", uri=True)
    assert (
        conn.execute(
            "SELECT id FROM entities_fts WHERE entities_fts MATCH ?",
            ("9999",),
        ).fetchall()
        == []
    )
    conn.close()


def test_github_projects_unset_env_noops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ORG", raising=False)
    monkeypatch.delenv("GITHUB_PROJECT_NUMBER", raising=False)
    assert fetch_project_tasks() == []


def test_github_projects_graphql_parsing_and_pagination(tmp_path: Path) -> None:
    pages_called: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer ghp_test_token"
        body = json.loads(request.content.decode("utf-8"))
        cursor = body["variables"]["cursor"]
        pages_called.append(cursor)

        if cursor is None:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "organization": {
                            "projectV2": {
                                "items": {
                                    "pageInfo": {"hasNextPage": True, "endCursor": "CUR_2"},
                                    "nodes": [
                                        {
                                            "id": "PVTI_1",
                                            "fieldValues": {
                                                "nodes": [
                                                    {
                                                        "text": "projet/ag-2027",
                                                        "field": {"name": "Projet"},
                                                    },
                                                    {
                                                        "name": "In Progress",
                                                        "field": {"name": "Status"},
                                                    },
                                                    {
                                                        "date": "2027-01-15",
                                                        "field": {"name": "Due date"},
                                                    },
                                                ]
                                            },
                                            "content": {
                                                "title": "Préparer convocation AG",
                                                "body": "Envoyer ordre du jour.",
                                                "url": "https://github.com/asso/brain-n2/issues/10",
                                                "state": "OPEN",
                                                "assignees": {"nodes": [{"login": "xaviera"}]},
                                            },
                                        },
                                        {
                                            "id": "PVTI_unlinked",
                                            "fieldValues": {"nodes": []},
                                            "content": {
                                                "title": "Tâche orpheline sans projet",
                                                "body": "Pas de lien.",
                                            },
                                        },
                                    ],
                                }
                            }
                        }
                    }
                },
            )

        return httpx.Response(
            200,
            json={
                "data": {
                    "organization": {
                        "projectV2": {
                            "items": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    {
                                        "id": "PVTI_2",
                                        "fieldValues": {
                                            "nodes": [
                                                {
                                                    "number": 1,
                                                    "field": {"name": "Niveau"},
                                                },
                                                {
                                                    "name": "Todo",
                                                    "field": {"name": "Status"},
                                                },
                                            ]
                                        },
                                        "content": {
                                            "title": "Publier affiche [[projet/ag-2027]]",
                                            "body": "Visuel public pour les alumni.",
                                            "assignees": {"nodes": []},
                                        },
                                    }
                                ],
                            }
                        }
                    }
                }
            },
        )

    transport = httpx.MockTransport(handler)
    cfg = GitHubProjectsConfig(token="ghp_test_token", org="asso-demo", project_number=4)
    with httpx.Client(transport=transport) as client:
        tasks = fetch_project_tasks(cfg, client=client)

    assert pages_called == [None, "CUR_2"]
    assert tasks == [
        TaskRecord(
            task_id="PVTI_1",
            projet_id="projet/ag-2027",
            title="Préparer convocation AG",
            status="In Progress",
            assignee="xaviera",
            due_date="2027-01-15",
            url="https://github.com/asso/brain-n2/issues/10",
            niveau=3,
        ),
        TaskRecord(
            task_id="PVTI_2",
            projet_id="projet/ag-2027",
            title="Publier affiche [[projet/ag-2027]]",
            status="Todo",
            assignee=None,
            due_date=None,
            url=None,
            niveau=1,
        ),
    ]

    # Verify passed tasks filter strictly by niveau into n1.db vs n2.db.
    repo_n1 = tmp_path / "n1"
    repo_n1.mkdir()
    db_dir = tmp_path / "db"
    rebuild_level(1, repo_n1, db_dir, tasks=tasks)
    conn = sqlite3.connect(f"file:{db_dir / 'n1.db'}?mode=ro&immutable=1", uri=True)
    assert conn.execute("SELECT task_id, niveau FROM tasks").fetchall() == [("PVTI_2", 1)]
    conn.close()


def test_webhook_hmac_verification_and_rebuilds(
    multi_level_repos: dict[int, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_dir = tmp_path / "db"
    secret = "super-secret-webhook-key"

    monkeypatch.setenv("BRAIN_REPO_N1", str(multi_level_repos[1]))
    monkeypatch.setenv("BRAIN_REPO_N2", str(multi_level_repos[2]))
    monkeypatch.setenv("BRAIN_REPO_N3", str(multi_level_repos[3]))
    monkeypatch.setenv("BRAIN_DB_DIR", str(db_dir))
    monkeypatch.setenv("REPO_N1_NAME", "brain-n1")
    monkeypatch.setenv("REPO_N2_NAME", "brain-n2")
    monkeypatch.setenv("REPO_N3_NAME", "brain-n3")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ORG", raising=False)

    app = create_app()
    client = TestClient(app)

    # Healthcheck
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "brain-indexer"}

    push_payload = json.dumps(
        {
            "ref": "refs/heads/main",
            "repository": {"name": "brain-n1", "full_name": "asso/brain-n1", "default_branch": "main"},
        }
    ).encode("utf-8")

    # 1. Fail-closed when GITHUB_WEBHOOK_SECRET is empty / missing
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    resp_no_secret = client.post(
        "/webhook/github",
        content=push_payload,
        headers={
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": _sign_github_payload(secret, push_payload),
        },
    )
    assert resp_no_secret.status_code in (403, 503)

    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)

    # 2. Missing signature -> 401
    resp_missing_sig = client.post(
        "/webhook/github",
        content=push_payload,
        headers={"X-GitHub-Event": "push"},
    )
    assert resp_missing_sig.status_code in (401, 403)

    # 3. Bad signature -> 403
    resp_bad_sig = client.post(
        "/webhook/github",
        content=push_payload,
        headers={
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": "sha256=" + "0" * 64,
        },
    )
    assert resp_bad_sig.status_code == 403
    assert not (db_dir / "n1.db").exists()

    # 4. Ping event -> 200 pong
    ping_body = json.dumps({"zen": "Keep it logically awesome."}).encode("utf-8")
    resp_ping = client.post(
        "/webhook/github",
        content=ping_body,
        headers={
            "X-GitHub-Event": "ping",
            "X-Hub-Signature-256": _sign_github_payload(secret, ping_body),
        },
    )
    assert resp_ping.status_code == 200
    assert resp_ping.json() == {"status": "pong"}

    # 5. Valid push to main -> 200 rebuild n1.db
    resp_push = client.post(
        "/webhook/github",
        content=push_payload,
        headers={
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": _sign_github_payload(secret, push_payload),
        },
    )
    assert resp_push.status_code == 200
    data_push = resp_push.json()
    assert data_push["status"] == "rebuilt"
    assert data_push["level"] == 1
    assert data_push["entity_count"] == 5
    assert (db_dir / "n1.db").is_file()

    # 6. Push to feature branch -> ignored
    feat_payload = json.dumps(
        {
            "ref": "refs/heads/feature/draft",
            "repository": {"name": "brain-n1", "default_branch": "main"},
        }
    ).encode("utf-8")
    resp_feat = client.post(
        "/webhook/github",
        content=feat_payload,
        headers={
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": _sign_github_payload(secret, feat_payload),
        },
    )
    assert resp_feat.status_code == 200
    assert resp_feat.json()["status"] == "ignored"

    # 7. Merged pull_request -> 200 rebuild n3.db
    pr_payload = json.dumps(
        {
            "action": "closed",
            "pull_request": {"merged": True, "base": {"ref": "main"}},
            "repository": {"name": "brain-n3", "full_name": "asso/brain-n3", "default_branch": "main"},
        }
    ).encode("utf-8")
    resp_pr = client.post(
        "/webhook/github",
        content=pr_payload,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign_github_payload(secret, pr_payload),
        },
    )
    assert resp_pr.status_code == 200
    assert resp_pr.json()["status"] == "rebuilt"
    assert resp_pr.json()["level"] == 3
    assert (db_dir / "n3.db").is_file()


def test_webhook_git_pull_ff_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify webhook runs `git -C <repo_dir> pull --ff-only` and sanitizes 500 errors."""
    repo_n1 = tmp_path / "brain-n1"
    (repo_n1 / ".git").mkdir(parents=True)
    db_dir = tmp_path / "db"

    _write_md(
        repo_n1 / "notes" / "init.md",
        "---\nid: note/init\ntype: note\nniveau: 1\nresume: Initial note.\n---\nHello\n",
    )

    calls: list[list[str]] = []

    class _FakeProc:
        def __init__(self, returncode: int, stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = ""
            self.stderr = stderr

    def fake_run(cmd: list[str], **_kwargs: object) -> _FakeProc:
        calls.append(cmd)
        if len(calls) == 1:
            _write_md(
                repo_n1 / "notes" / "second.md",
                "---\nid: note/second\ntype: note\nniveau: 1\nresume: Pulled note.\n---\nWorld\n",
            )
            return _FakeProc(0)
        return _FakeProc(
            1,
            stderr="fatal: unable to access https://x-access-token:ghp_SECRET123@github.com/asso/brain-n1.git",
        )

    monkeypatch.setattr("indexer.webhook.subprocess.run", fake_run)

    secret = "git-pull-secret"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("BRAIN_REPO_N1", str(repo_n1))
    monkeypatch.setenv("BRAIN_DB_DIR", str(db_dir))
    monkeypatch.setenv("REPO_N1_NAME", "brain-n1")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ORG", raising=False)

    client = TestClient(create_app())
    body = json.dumps(
        {
            "ref": "refs/heads/main",
            "repository": {"name": "brain-n1", "default_branch": "main"},
        }
    ).encode("utf-8")
    headers = {
        "X-GitHub-Event": "push",
        "X-Hub-Signature-256": _sign_github_payload(secret, body),
    }

    resp_ok = client.post("/webhook/github", content=body, headers=headers)
    assert resp_ok.status_code == 200
    assert resp_ok.json()["entity_count"] == 2
    assert calls[0] == ["git", "-C", str(repo_n1), "pull", "--ff-only"]

    # When git pull fails, HTTP 500 returns a generic message and logs redact credentials.
    with caplog.at_level("ERROR", logger="indexer.webhook"):
        resp_fail = client.post("/webhook/github", content=body, headers=headers)
    assert resp_fail.status_code == 500
    assert resp_fail.json() == {"error": "Internal rebuild error"}
    assert "ghp_SECRET123" not in caplog.text
    assert "***@github.com" in caplog.text


def test_builder_edge_cases_and_validation(tmp_path: Path) -> None:
    """Verify validation errors, code-fence edge skipping, and unannotated task fallback."""
    with pytest.raises(ValueError, match="opening delimiter"):
        parse_frontmatter("no frontmatter here")

    with pytest.raises(ValueError, match="closing delimiter"):
        parse_frontmatter("---\nid: note/a\n")

    with pytest.raises(ValueError, match="Invalid YAML"):
        parse_frontmatter("---\nid: [unclosed\n---\n")

    repo = tmp_path / "n1"
    db_dir = tmp_path / "db"

    # Note with no titre/nom and no date -> title falls back to id, date is None.
    # Also verify fenced code blocks (``` and ~~~) do not produce phantom wikilink edges.
    _write_md(
        repo / "notes" / "bare.md",
        """---
id: note/bare
type: note
niveau: 1
---
Lien réel vers [[personne/real-user]].

```markdown
Exemple ignoré : [[personne/fake-backtick]]
```

~~~text
Autre exemple ignoré : [[organisation/fake-tilde]]
~~~

Lien réel après bloc : [[projet/real-project]].
""",
    )
    (repo / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": [
                    {
                        "task_id": "t-n1",
                        "projet_id": "projet/demo",
                        "title": "Explicit level 1 task",
                        "status": "Todo",
                        "niveau": 1,
                    },
                    {
                        "task_id": "t-unannotated",
                        "projet_id": "projet/demo",
                        "title": "Unannotated task defaults to level 3",
                        "status": "Todo",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    res = rebuild_level(1, repo, db_dir)
    assert res.entity_count == 1
    assert res.task_count == 1

    conn = sqlite3.connect(f"file:{db_dir / 'n1.db'}?mode=ro&immutable=1", uri=True)
    row = conn.execute("SELECT title, date, resume FROM entities WHERE id = 'note/bare'").fetchone()
    assert row == ("note/bare", None, "")
    assert conn.execute("SELECT task_id FROM tasks").fetchall() == [("t-n1",)]
    wikilink_targets = [
        r[0]
        for r in conn.execute(
            "SELECT target_id FROM edges WHERE source_id = 'note/bare' ORDER BY target_id"
        ).fetchall()
    ]
    assert wikilink_targets == ["personne/real-user", "projet/real-project"]
    conn.close()

    # Unannotated task from tasks.json defaults to level 3 (anti-leak default).
    repo_n3 = tmp_path / "n3"
    repo_n3.mkdir()
    (repo_n3 / "tasks.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "t-unannotated",
                    "projet_id": "projet/demo",
                    "title": "Unannotated task",
                    "status": "Todo",
                }
            ]
        ),
        encoding="utf-8",
    )
    res_n3 = rebuild_level(3, repo_n3, db_dir)
    assert res_n3.task_count == 1

    # Duplicate ID raises ValueError
    _write_md(
        repo / "notes" / "dup.md",
        "---\nid: note/bare\ntype: note\nniveau: 1\n---\nDuplicate\n",
    )
    with pytest.raises(ValueError, match="Duplicate entity id"):
        rebuild_level(1, repo, db_dir)

    # Invalid entity type raises ValueError
    bad_repo = tmp_path / "bad"
    _write_md(
        bad_repo / "notes" / "invalid.md",
        "---\nid: unknown/x\ntype: unknown_type\nniveau: 1\n---\nInvalid\n",
    )
    with pytest.raises(ValueError, match="Invalid frontmatter 'type'"):
        rebuild_level(1, bad_repo, db_dir)


def test_github_projects_errors_and_body_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_ORG", "org")
    monkeypatch.setenv("GITHUB_PROJECT_NUMBER", "not-an-int")
    with pytest.raises(ValueError, match="GITHUB_PROJECT_NUMBER"):
        GitHubProjectsConfig.from_env()

    def error_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errors": [{"message": "Bad credentials"}]})

    cfg = GitHubProjectsConfig(token="tok", org="org", project_number=1)
    with (
        httpx.Client(transport=httpx.MockTransport(error_handler)) as client,
        pytest.raises(RuntimeError, match="GraphQL errors"),
    ):
        fetch_project_tasks(cfg, client=client)

    def body_marker_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "organization": {
                        "projectV2": {
                            "items": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    {
                                        "id": "PVTI_BODY",
                                        "fieldValues": {"nodes": []},
                                        "content": {
                                            "title": "Action logistique",
                                            "body": "Rattaché à [[projet/gala-2027|Gala]]",
                                            "state": "OPEN",
                                        },
                                    },
                                    {
                                        "id": "PVTI_SLUG",
                                        "fieldValues": {
                                            "nodes": [
                                                {"text": "ag-2027", "field": {"name": "Projet"}},
                                            ]
                                        },
                                        "content": {"title": "Slug seul"},
                                    },
                                ],
                            }
                        }
                    }
                }
            },
        )

    with httpx.Client(transport=httpx.MockTransport(body_marker_handler)) as client:
        tasks = fetch_project_tasks(cfg, client=client)
    assert [t["projet_id"] for t in tasks] == ["projet/gala-2027", "projet/ag-2027"]
    # Missing niveau field fails closed to DEFAULT_FALLBACK_LEVEL (3)
    assert [t["niveau"] for t in tasks] == [3, 3]


@pytest.mark.parametrize(
    ("raw_niveau", "expected"),
    [
        ("N3", 3),
        ("n3", 3),
        ("Niveau 3", 3),
        ("level-3", 3),
        ("3", 3),
        ("N1", 1),
        ("level-2", 2),
        (None, 3),
        ("unparseable", 3),
        ("Niveau 4", 3),
        ("N14", 3),
        ("1 2", 3),
        ("N1 / N2", 3),
        (True, 3),
        (2.5, 3),
    ],
)
def test_github_projects_niveau_parsing_and_fail_closed_defaults(
    raw_niveau: object,
    expected: int,
) -> None:
    field_nodes: list[dict[str, object]] = [{"text": "projet/ag-2027", "field": {"name": "Projet"}}]
    if raw_niveau is not None:
        if isinstance(raw_niveau, (int, float)) and not isinstance(raw_niveau, bool):
            field_nodes.append({"number": raw_niveau, "field": {"name": "Niveau"}})
        else:
            field_nodes.append({"text": str(raw_niveau), "field": {"name": "Niveau"}})

    record = parse_project_item(
        {
            "id": "PVTI_TEST",
            "fieldValues": {"nodes": field_nodes},
            "content": {"title": "Test task"},
        }
    )
    assert record is not None
    assert record["niveau"] == expected


def test_webhook_edge_cases_pr_ignored_unknown_repo_and_level_mismatch(
    multi_level_repos: dict[int, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_dir = tmp_path / "db"
    secret = "edge-secret"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("BRAIN_REPO_N1", str(multi_level_repos[1]))
    monkeypatch.setenv("BRAIN_DB_DIR", str(db_dir))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ORG", raising=False)

    client = TestClient(create_app())

    def post(event: str, payload: dict[str, object]) -> httpx.Response:
        body = json.dumps(payload).encode("utf-8")
        return client.post(
            "/webhook/github",
            content=body,
            headers={
                "X-GitHub-Event": event,
                "X-Hub-Signature-256": _sign_github_payload(secret, body),
            },
        )

    # Unmerged PR -> ignored
    assert post(
        "pull_request",
        {
            "action": "closed",
            "pull_request": {"merged": False, "base": {"ref": "main"}},
            "repository": {"name": "brain-n1", "default_branch": "main"},
        },
    ).json()["status"] == "ignored"

    # Unknown repository -> ignored
    assert post(
        "push",
        {
            "ref": "refs/heads/main",
            "repository": {"name": "unrelated-repo", "default_branch": "main"},
        },
    ).json()["status"] == "ignored"

    # Valid build first
    assert post(
        "push",
        {
            "ref": "refs/heads/main",
            "repository": {"name": "brain-n1", "default_branch": "main"},
        },
    ).status_code == 200

    # Inject N3 doc into N1 -> webhook returns 422 without corrupting existing n1.db
    _write_md(
        multi_level_repos[1] / "leak.md",
        "---\nid: note/leak\ntype: note\nniveau: 3\n---\nLeak\n",
    )
    resp_mismatch = post(
        "push",
        {
            "ref": "refs/heads/main",
            "repository": {"name": "brain-n1", "default_branch": "main"},
        },
    )
    assert resp_mismatch.status_code == 422
    conn = sqlite3.connect(f"file:{db_dir / 'n1.db'}?mode=ro&immutable=1", uri=True)
    assert conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == 5
    conn.close()


def test_webhook_hardening_payload_limit_org_check_and_task_preservation(
    multi_level_repos: dict[int, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_dir = tmp_path / "db"
    secret = "hardening-secret"

    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("BRAIN_REPO_N2", str(multi_level_repos[2]))
    monkeypatch.setenv("BRAIN_DB_DIR", str(db_dir))
    monkeypatch.setenv("REPO_N2_NAME", "brain-n2")
    monkeypatch.setenv("GITHUB_ORG", "Asso-SJIM")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_dummy")
    monkeypatch.setenv("GITHUB_PROJECT_NUMBER", "7")

    client = TestClient(create_app())

    def signed_post(payload_bytes: bytes, event: str = "push") -> httpx.Response:
        return client.post(
            "/webhook/github",
            content=payload_bytes,
            headers={
                "X-GitHub-Event": event,
                "X-Hub-Signature-256": _sign_github_payload(secret, payload_bytes),
            },
        )

    # 1. Payload exceeding MAX_WEBHOOK_BYTES returns 413
    oversized = b"x" * (MAX_WEBHOOK_BYTES + 1)
    assert signed_post(oversized).status_code == 413

    # 2. Repository outside configured GITHUB_ORG is ignored
    wrong_org_body = json.dumps(
        {
            "ref": "refs/heads/main",
            "repository": {
                "name": "brain-n2",
                "full_name": "other-org/brain-n2",
                "default_branch": "main",
            },
        }
    ).encode("utf-8")
    resp_wrong_org = signed_post(wrong_org_body)
    assert resp_wrong_org.status_code == 200
    assert resp_wrong_org.json()["status"] == "ignored"
    assert not (db_dir / "n2.db").exists()

    # 3. Matching org (case-insensitive) rebuilds and stores GitHub Projects task
    synced_tasks = [
        TaskRecord(
            task_id="PVTI_REMOTE_N2",
            projet_id="projet/ag-2027",
            title="Tâche GitHub Projects N2",
            status="In Progress",
            assignee="xaviera",
            due_date="2027-01-20",
            url="https://github.com/asso-sjim/brain-n2/issues/1",
            niveau=2,
        )
    ]
    monkeypatch.setattr("indexer.webhook.fetch_project_tasks", lambda: synced_tasks)

    valid_org_body = json.dumps(
        {
            "ref": "refs/heads/main",
            "repository": {
                "name": "brain-n2",
                "full_name": "asso-sjim/brain-n2",
                "default_branch": "main",
            },
        }
    ).encode("utf-8")
    resp_ok = signed_post(valid_org_body)
    assert resp_ok.status_code == 200
    assert resp_ok.json()["task_count"] == 2  # 1 from tasks.json + 1 from GitHub Projects

    # 4. Transient GitHub Projects error preserves existing remote tasks in n2.db
    def failing_sync() -> list[TaskRecord]:
        raise httpx.ConnectError("GitHub API timeout")

    monkeypatch.setattr("indexer.webhook.fetch_project_tasks", failing_sync)
    resp_fallback = signed_post(valid_org_body)
    assert resp_fallback.status_code == 200
    assert resp_fallback.json()["task_count"] == 2

    conn = sqlite3.connect(f"file:{db_dir / 'n2.db'}?mode=ro&immutable=1", uri=True)
    task_ids = [r[0] for r in conn.execute("SELECT task_id FROM tasks ORDER BY task_id").fetchall()]
    assert task_ids == ["PVTI_REMOTE_N2", "local-task-n2"]
    conn.close()


def test_cli_rebuild_all_and_single_level(
    multi_level_repos: dict[int, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_dir = tmp_path / "cli-db"

    rc_all = cli_main(
        [
            "rebuild",
            "--all",
            "--n1",
            str(multi_level_repos[1]),
            "--n2",
            str(multi_level_repos[2]),
            "--n3",
            str(multi_level_repos[3]),
            "--db-dir",
            str(db_dir),
            "--skip-github-projects",
        ]
    )
    assert rc_all == 0
    out_all = json.loads(capsys.readouterr().out)
    assert [r["level"] for r in out_all["results"]] == [1, 2, 3]
    assert (db_dir / "n1.db").is_file()
    assert (db_dir / "n2.db").is_file()
    assert (db_dir / "n3.db").is_file()

    rc_one = cli_main(
        [
            "rebuild",
            "--level",
            "2",
            "--repo-dir",
            str(multi_level_repos[2]),
            "--db-dir",
            str(db_dir),
            "--skip-github-projects",
        ]
    )
    assert rc_one == 0
    out_one = json.loads(capsys.readouterr().out)
    assert len(out_one["results"]) == 1
    assert out_one["results"][0]["level"] == 2

    rc_bad = cli_main(
        [
            "rebuild",
            "--level",
            "1",
            "--repo-dir",
            str(tmp_path / "does-not-exist"),
            "--db-dir",
            str(db_dir),
        ]
    )
    assert rc_bad == 1
