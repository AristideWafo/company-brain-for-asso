# Changelog

Toutes les modifications notables de **Company Brain for Asso** sont documentées dans ce fichier.
Le format suit [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/) et le projet adhère à [Semantic Versioning](https://semver.org/lang/fr/).

## [Unreleased]

## [0.1.0] - 2026-12-17

### Added
- **Socle V0 complet** :
  - 8 schémas JSON (`schemas/`) avec métadonnées `x-default-level` par champ (niveau 3 par défaut) et 8 modèles Markdown (`templates/`).
  - Jeu de données multi-niveaux de référence (`testdata/n1`, `testdata/n2`, `testdata/n3`) incluant le cas test anti-fuite financier (`3 000 €` isolé en N3).
  - Validateur CLI (`brain-validate`) : validation JSON Schema du frontmatter YAML, détection de liens cassés, cohérence inter-niveaux des arêtes (`niveau >= max(extrémités)`), et blocage RGPD (e-mails, numéros de téléphone).
  - Indexeur SQLite (`brain-indexer`) : construction atomique de `n1.db`, `n2.db`, `n3.db` (`entities`, `edges`, `entities_fts` FTS5), génération de la ressource `INDEX` par niveau, synchronisation optionnelle GitHub Projects, et serveur webhook GitHub (`POST /webhook/github` signé HMAC-SHA256).
  - Serveur MCP lecture seule (`brain-gateway`) : support HTTP/SSE (`/mcp`, `/healthz`) et `stdio`, ouverture exclusive en lecture seule (`mode=ro`) des bases `nX.db` avec `X <= niveau`, outils `chercher`, `contexte` (fusion des facettes + budget de tokens), `chronologie`, `lire`, ressource `brain://index`, authentification GitHub OAuth (équipes `niveau-1/2/3`, TTL 1 h) + jetons statiques de test, et journal d'audit JSONL.
  - Suite automatisée de tests unitaires, d'intégration et de non-fuite entre niveaux.
  - Infrastructure & livraison : `Dockerfile` multi-stage non-root, `deploy/compose.yaml` (Caddy), `deploy/compose.traefik.yaml` (serveur mutualisé Traefik), playbooks Ansible, `docs/runbook.md`, et pipelines GitHub Actions (`ci.yml`, `validate-content.yml`, `release-and-deploy.yml`).
