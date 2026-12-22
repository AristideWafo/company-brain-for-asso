# ADR 0002 — Architecture V1 (Écriture, Contacts RGPD, Récap), V2 (Découpage IA & Recherche Hybride) et V3 (WhatsApp Cloud API)

- **Statut** : Accepté
- **Date** : 2026-12-22
- **Décideurs** : Aristide WAFO, Agents d'architecture

## Contexte

Après la mise en production du socle **V0 (`v0.1.0`)**, le plan prévoit trois incréments majeurs :
- **V1** : proposition d'informations par PR (`proposer`), base `contacts` chiffrée hors Git avec effacement RGPD, connexion Niveau 1 par lien magique e-mail, notifications aux validateurs et récapitulatif hebdomadaire isolé par niveau.
- **V2** : découpage automatique de notes brutes en faits typés sous garde-fou déterministe des schémas JSON, résumés générés par facette sans fuite inter-niveaux, règle d'agrégation (`niveau = max(sources)`), et recherche hybride `FTS5 + vecteurs` par niveau.
- **V3** : connecteur officiel Meta **WhatsApp Cloud API** en 1-to-1 uniquement, liaison numéro ↔ `contacts` ↔ niveau, périmètre strictement limité à l'association, relances proactives via templates `utility` et coupe-circuit budgétaire mensuel.

## Décisions

### 1. Coffre-fort `contacts` chiffré hors Git & Lien Magique Niveau 1 (`contacts/`)
- Stockage dans une base SQLite dédiée hors Git (`/data/contacts/contacts.db`) sur volume séparé `brain_contacts`.
- Dérivation de sous-clés cryptographiques par **HKDF-SHA256** à partir de `BRAIN_CONTACTS_MASTER_KEY` (≥ 32 octets) :
  - Sous-clé `enc` : chiffrement authentifié **AES-256-GCM** (nonce aléatoire 96 bits + AAD = `person_id`) des coordonnées (`email`, `whatsapp_phone`, `full_name`, métadonnées de consentement).
  - Sous-clé `idx` : index aveugles **HMAC-SHA256** (`email_hmac`, `whatsapp_hmac`) permettant une résolution `O(1)` par e-mail ou numéro E.164 sans jamais stocker de coordonnées en clair dans les colonnes indexées.
- Effacement RGPD (`brain-contacts erase --id personne/<slug>`) : suppression de la ligne, inscription d'une trace d'effacement anonymisée (`person_id_sha256` + horodatage, zéro donnée personnelle) et exécution immédiate de `VACUUM` pour purger les pages libres SQLite.
- Connexion Niveau 1 sans compte GitHub : flux `/oauth/magic-link/request` + `/oauth/magic-link/verify` (jeton à usage unique de 15 min envoyé par SMTP aux membres présents dans `contacts.db`, échangé contre un JWT d'1 h plafonné au **niveau 1**).

### 2. Flux d'écriture `proposer()` & Récapitulatif hebdomadaire (`proposer/`, `digest/`)
- Aucune écriture directe dans `n1.db`/`n2.db`/`n3.db` : `proposer()` valide systématiquement le contenu via `validator` (schéma JSON, `resume <= 50` mots, bloqueur RGPD PII, niveau imposé par `max(get_field_min_level(...))`) puis ouvre une branche et une PR via un backend injectable :
  - `GitHubPRBackend` (API REST GitHub sur `brain-n1`, `brain-n2`, `brain-n3`).
  - `LocalGitPRBackend` (dépôts Git locaux `/data/staging/brain-n1..3` + registre JSONL des PR pour tests autonomes de bout en bout et suivi des KPI : délai médian de validation et alerte si taux de rejet proche de 0 %).
- Notifications e-mail aux validateurs du niveau ciblé et récapitulatif hebdomadaire (`brain-digest`) envoyés via SMTP (testable en autonomie via un conteneur **Mailpit** interne, sans exposition publique).
- Étanchéité du récapitulatif : le récapitulatif de niveau `L` ouvre exclusivement `n1.db..n{L}.db` en `mode=ro` (uniquement du contenu déjà validé et mergé) et n'est adressé qu'aux contacts ayant `level >= L` et `digest_opt_in = 1`.

### 3. Découpage IA sous garde-fou déterministe & Recherche Hybride RRF (`staging_ai/`, `indexer/embeddings.py`)
- `FactSplitter` accepte un fournisseur LLM compatible OpenAI/Gemini/Mistral (`httpx`) ainsi qu'un extracteur déterministe local (`RuleBasedSplitterProvider`) permettant l'exécution hors-ligne et en CI.
- **Garde-fou déterministe (`staging_ai/guardrails.py`)** : le niveau proposé par un LLM n'est **jamais** accepté s'il est inférieur au minimum requis par `schemas/loader.py` (`DEFAULT_FALLBACK_LEVEL = 3` pour tout champ inconnu ou fait ambigu). Lorsqu'une note contient des faits de niveaux distincts, elle est scindée en facettes distinctes dont chaque `resume` est synthétisé uniquement à partir des champs de son propre niveau. Tout agrégat (`total`, `moyenne`, `comptage`) hérite de `max(niveaux_sources)`.
- **Embeddings isolés par niveau** : table `entity_embeddings(id, model, dim, vector_blob)` dans chaque `n{L}.db` (`float32` L2-normalisés, compatibles avec `sqlite-vec` si présent et recherche cosinus exacte intégrée en Python standard `< 2 ms`), avec fournisseur API externe ou fournisseur local déterministe par n-grammes (`LocalHashedNGramEmbeddingProvider`).
- **Fusion hybride côté serveur** : `chercher()` combine le rang plein texte `FTS5` et le rang cosinus vectoriel par **Reciprocal Rank Fusion (RRF)** exclusivement sur les bases `1..user_level`.

### 4. Canal WhatsApp Cloud API (`whatsapp/`)
- Service ASGI dédié (`brain-whatsapp`, routé sur `/webhook/whatsapp`) vérifiant le challenge Meta (`GET`) et la signature `X-Hub-Signature-256` (`POST`, fail-closed).
- Rejet immédiat de tout message de groupe ; résolution `whatsapp_hmac` → `contacts.db` (`whatsapp_opt_in = 1`) → `(person_id, level)` ; filtre strict de périmètre associatif (politique Meta IA) ; routage vers `chercher`/`contexte` (lecture `<= level`) ou `FactSplitter` + `proposer()` (écriture par PR).
- Relances proactives sur tâches uniquement via templates Meta `utility` approuvés, avec vérification `contact.level >= task.niveau`.
- Compteur mensuel SQLite des conversations de service (quota gratuit 1 000/mois) et templates facturés avec **coupe-circuit automatique** dès atteinte de `WHATSAPP_MONTHLY_BUDGET_EUR`.
