# Changelog

Toutes les modifications notables de **Company Brain for Asso** sont documentées dans ce fichier.
Le format suit [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/) et le projet adhère à [Semantic Versioning](https://semver.org/lang/fr/).

## [Unreleased]

## [1.0.0] - 2026-12-22

### Added
- **V1 — Écriture contrôlée, Coffre-fort RGPD & Récapitulatif hebdomadaire** :
  - Coffre-fort `contacts` hors Git (`brain-contacts`) : chiffrement authentifié AES-256-GCM avec dérivation de clés HKDF-SHA256, index aveugles HMAC-SHA256 (recherche exacte par e-mail et téléphone WhatsApp E.164 sans stockage en clair), et effacement RGPD complet (`brain-contacts erase` : suppression des coordonnées, purge des jetons de lien magique, récépissé anonymisé SHA-256 et compactage `VACUUM` SQLite).
  - Authentification Niveau 1 par lien magique e-mail à usage unique pour les membres sans compte GitHub.
  - Outil MCP `proposer` (`proposer`) : workflow de proposition par branche + Pull Request dans le dépôt du niveau approprié (niveau 3 par défaut déterministe), avec backends `local_git` (staging Git local) et `github` (API REST GitHub), calcul des métriques de gouvernance des PR (délai médian de validation, taux de rejet), et notifications e-mail automatiques aux validateurs du niveau concerné.
  - Générateur et expéditeur de récapitulatif hebdomadaire isolé par niveau (`brain-digest`) : synthèse des décisions validées, comptes-rendus, avancement des projets et échéances envoyée par e-mail aux niveaux 2 et 3 avec garantie stricte de non-fuite inter-niveaux.
  - Bac à sable SMTP interne Mailpit (`mailpit`) dans Docker Compose (strictement isolé sur le réseau interne `brain_internal` et le port loopback `127.0.0.1`) ainsi que les modèles RGPD (`docs/rgpd/`).
- **V2 — Découpage assisté garde-fou & Recherche hybride sémantique** :
  - Découpage automatique de notes brutes en faits typés (`FactSplitter` dans `staging_ai`) combinant moteur déterministe par règles et LLM léger optionnel, sous garde-fou strict des schémas JSON (`x-default-level`, niveau 3 par défaut — le LLM ne choisit jamais le niveau d'habilitation).
  - Génération de résumés par facette strictement bornés au contenu de leur propre niveau et héritage automatique du niveau maximal `max(levels)` sur tout agrégat (total, moyenne, comptage).
  - Embeddings vectoriels isolés par base SQLite de niveau (`n1.db`, `n2.db`, `n3.db`) et recherche hybride plein texte FTS5 + similarité vectorielle fusionnée côté serveur par Reciprocal Rank Fusion (RRF).
- **V3 — Canal officiel Meta WhatsApp Cloud API & Coupe-circuit budgétaire** :
  - Connecteur officiel Meta WhatsApp Cloud API en messagerie privée 1-to-1 (`brain-whatsapp`) : vérification webhook + validation HMAC-SHA256, liaison sécurisée numéro E.164 ↔ identité `contacts` ↔ niveau d'accès, consultation (`chercher` / `contexte`) et proposition de notes (`proposer`), sans aucun bridge non officiel ni capture de groupes.
  - Filtre de périmètre strict limitant l'assistant aux connaissances et projets de l'association (conformité à la politique Meta sur les assistants IA).
  - Relances proactives ciblées sur les tâches via templates « utility » approuvés.
  - Registre comptable SQLite et coupe-circuit budgétaire mensuel automatique en euros (`WHATSAPP_MONTHLY_BUDGET_EUR`, `brain-whatsapp budget-status`).
  - Guide opérationnel de vérification Meta Business et numéro dédié (`docs/whatsapp-meta-verification.md`).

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
