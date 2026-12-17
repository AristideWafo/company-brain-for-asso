# ADR 0001 — Choix de la stack Python (uv + MCP SDK + SQLite FTS5) et contrats V0

- **Statut** : Accepté
- **Date** : 2026-12-17
- **Décideurs** : Aristide WAFO, Agents d'architecture

## Contexte

Le socle **Company Brain for Asso** exige :
1. Une étanchéité physique entre 3 niveaux d'habilitation (`n1.db`, `n2.db`, `n3.db` construits depuis 3 dépôts Git séparés).
2. Une validation déterministe par schémas JSON (où le schéma, et jamais un LLM, fixe le niveau par défaut des champs, avec repli sur le niveau `3`).
3. Un serveur MCP exposant 4 outils de lecture (`chercher`, `contexte`, `chronologie`, `lire`) et une ressource `INDEX`, accessible via HTTPS (Streamable HTTP / SSE) avec jetons d'1 h liés aux équipes GitHub `niveau-1`, `niveau-2`, `niveau-3`, ainsi qu'en `stdio` local pour les tests développeurs.
4. Une évolution fluide en V2 vers les embeddings (`sqlite-vec`) et le découpage assisté par LLM.

## Décision

1. **Langage et outillage** : **Python 3.12+** géré avec **`uv`**, structuré en un package unique versionné (`src/company_brain/` + fichier racine `VERSION`) exposant trois exécutables CLI :
   - `brain-validate` (`validator/`)
   - `brain-indexer` (`indexer/`)
   - `brain-gateway` (`gateway/`)
2. **Protocole MCP & HTTP** : SDK officiel Python `mcp` (`FastMCP` / `Server` bas niveau avec transport Streamable HTTP monté sous `/mcp` via Starlette/Uvicorn + endpoint `/healthz` + endpoints OAuth `/oauth/*`, et mode `--transport stdio` pour le test local direct dans Claude Desktop / Claude Code / OpenCode).
3. **Isolation SQLite stricte** :
   - L'indexeur écrit dans un fichier temporaire `nX.db.tmp` puis effectue un `os.replace()` atomique vers `nX.db` afin de ne jamais bloquer ni corrompre les lectures concurrentes.
   - Le `mcp-gateway` ouvre **exclusivement** les fichiers `file:{db_dir}/n{k}.db?mode=ro` pour `k in 1..user_level`. Pour un utilisateur de niveau 1, les descripteurs de fichiers `n2.db` et `n3.db` ne sont **jamais ouverts** dans la requête.
4. **Authentification à double mode sécurisé** :
   - **Mode Production (`AUTH_MODE=github` par défaut)** : flux OAuth GitHub / vérification d'appartenance aux équipes `niveau-1`, `niveau-2`, `niveau-3` de l'organisation cible (`GITHUB_ORG`), émettant des jetons signés HMAC-SHA256 d'une durée maximale de **3600 s (1 h)**. À l'expiration, l'appartenance aux équipes GitHub est revérifiée.
   - **Mode Test / Dev contrôlé (`BRAIN_STATIC_TOKENS_JSON`)** : dictionnaire explicite de jetons pré-partagés à haute entropie associés à un identifiant d'utilisateur et un niveau (`1`, `2`, `3`), désactivé par défaut si non configuré. Permet de tester l'étanchéité N1/N2/N3 de bout en bout (en local ou sur serveur de staging) avant même la création de l'organisation GitHub finale de l'association.
5. **Déploiement dual (Caddy autonome ou Traefik mutualisé)** :
   - `deploy/compose.yaml` embarque `caddy`, `mcp-gateway` et `indexer` pour un VPS dédié vierge.
   - `deploy/compose.traefik.yaml` permet de brancher `mcp-gateway` et `indexer` sur un VPS mutualisé disposant déjà d'un reverse-proxy Traefik sur le réseau externe `proxy`.

## Conséquences

- Une seule image Docker immuable (`ghcr.io/aristidewafo/company-brain-for-asso:<version>`), légère (`python:3.12-slim`, utilisateur non-root `brain`), exécute aussi bien `brain-gateway`, `brain-indexer` que `brain-validate`.
- Tous les contrats inter-modules (format SQLite, schémas JSON, audit log) sont testés dans une même suite `pytest` rapide (< 3 s).
