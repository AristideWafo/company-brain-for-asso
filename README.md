# Company Brain for Asso

Base de connaissances sécurisée et multi-niveaux conçue pour les associations (alumni, collectifs, réseaux étudiants ou professionnels). Chaque membre et ses agents IA (Claude, OpenCode, etc.) peuvent consulter et proposer des informations, selon leur niveau d'habilitation, via un point d'entrée unique : un **serveur MCP** (complété par un récapitulatif e-mail hebdomadaire et un canal privé **WhatsApp Cloud API**).

- **Statut** : `v1.0.0` (V0–V3 implémentés) — voir [PLAN.md](./PLAN.md) et [CHANGELOG.md](./CHANGELOG.md)
- **Développement** : piloté par agents IA (AI-assisted engineering)
- **Mainteneur** : Aristide WAFO

---

## Pourquoi

- **Gestion de projet** : suivre les projets et événements de l'association (tâches, responsables, échéances).
- **Information partagée** : tenir chacun informé des décisions, réunions et informations clés, au bon niveau.
- **Mémoire de l'asso** : ne plus perdre le contexte quand les membres du bureau changent.

## Principes

1. **Git est la source de vérité.** Toute information est un fichier Markdown versionné. Les index sont dérivés et reconstructibles.
2. **Séparer plutôt que filtrer.** Chaque niveau a son propre repo et son propre index. Un utilisateur n'ouvre jamais le stockage d'un niveau supérieur au sien.
3. **Découper à l'écriture, réassembler à la lecture.** Une information est décomposée en faits, chacun avec son niveau. Le serveur ne recolle que ce que l'utilisateur a le droit de voir.
4. **Aucune écriture directe.** Tout ajout passe par une pull request validée par un humain.
5. **Économie de tokens.** Le serveur fait le travail de recherche et renvoie des réponses compactes, dans un budget donné.
6. **Pas de données personnelles dans Git.** Les coordonnées vivent dans un stockage séparé et chiffré, effaçable à la demande (RGPD).

---

## Niveaux d'accès

Trois cercles imbriqués : chaque niveau hérite des niveaux inférieurs.

| Niveau | Public | Contenu type |
| :--- | :--- | :--- |
| **1 — Membres** | Tous les membres / alumni | Événements, partenaires annoncés, offres, annuaire public |
| **2 — Leaders** | Responsables de pôles | Organisation opérationnelle, logistique, com, comptes-rendus de pôles |
| **3 — Exécutif** | Bureau restreint | Décisions stratégiques, budgets, finances, montants des partenariats, sujets sensibles |

### Règles anti-fuite

- **Niveau par défaut d'un nouveau fait : 3.** Le déclassement est une décision explicite, tracée par PR.
- **Un résumé par facette** : le résumé de niveau 1 n'est jamais généré à partir de contenu de niveau 2 ou 3.
- **Un agrégat** (total, moyenne, comptage) prend le niveau de sa donnée la plus sensible (`max(levels)`).
- **Un lien** prend au minimum le niveau de ses deux extrémités.

---

## Architecture

```text
Claude / OpenCode / WhatsApp 1-to-1 (V3)
               │
               │ OAuth GitHub (jeton 1 h) / Lien magique N1 / Webhook Meta signé
               ▼
       ┌───────────────┐
       │  mcp-gateway  │  outils : contexte, chercher, chronologie, lire, proposer
       └───────┬───────┘
               │ ouvre uniquement les index ≤ niveau de l'utilisateur (:ro)
       ┌───────┴───────┬───────────────┐
       ▼               ▼               ▼
     n1.db           n2.db           n3.db    ← SQLite (entités, liens, FTS5, vecteurs)
       ▲               ▲               ▲
       └─────── indexer (webhook GitHub, à chaque merge) ───────┐
                                                                │
    repo-n1         repo-n2         repo-n3   ← Markdown + YAML, PR validées
```

### Composants & 6 outils CLI

| Composant / CLI | Rôle |
| :--- | :--- |
| `brain-validate` (`validator/`) | Validation JSON Schema des fiches YAML/Markdown, détection des liens cassés, cohérence inter-niveaux et blocage RGPD (e-mails / téléphones en clair). |
| `brain-indexer` (`indexer/`) | Construction atomique de `n1.db`, `n2.db`, `n3.db` (FTS5 + embeddings vectoriels par niveau), synchronisation GitHub Projects et serveur webhook `/webhook/github`. |
| `brain-gateway` (`gateway/`, `proposer/`, `staging_ai/`) | Serveur MCP FastMCP (HTTP/SSE & `stdio`). Authentifie (GitHub OAuth + lien magique N1), interroge les index autorisés en lecture seule (`:ro`), fusionne les facettes, propose des PR (`proposer` + `FactSplitter` V2) et journalise les accès. |
| `brain-contacts` (`contacts/`) | Coffre-fort RGPD hors Git chiffré AES-256-GCM + HKDF avec index aveugles HMAC-SHA256 et effacement certifié (`brain-contacts erase`). |
| `brain-digest` (`digest/`) | Prévisualisation et envoi SMTP du récapitulatif hebdomadaire strictement isolé par niveau (niveaux 2 et 3). |
| `brain-whatsapp` (`whatsapp/`) | Connecteur officiel Meta WhatsApp Cloud API 1-to-1 (`/webhook/whatsapp`), filtre de périmètre, relances tâches « utility » et coupe-circuit budgétaire mensuel en euros. |

---

## Modèle de données

Chaque information est un fichier Markdown typé avec un en-tête YAML.

**Types** : `personne`, `organisation` (prestataire, partenaire, sponsor), `evenement`, `projet`, `reunion`, `decision`, `contribution`, `note`.

```markdown
---
id: reunion/2026-12-16-bureau
type: reunion
niveau: 3
date: 2026-12-16
participants: [personne/alex-martin, personne/camille-durand]
decisions: [decision/2026-12-16-partenariats-pole]
projets: [projet/ag-2027]
resume: "Partenariats confiés au pôle dédié ; pas d'intérim avant l'AG."
---

Corps libre en Markdown, liens [[personne/alex-martin]] autorisés.
```

### Règles

- `id`, `type`, `niveau` et `resume` (≤ 50 mots) sont obligatoires.
- Les liens structurants sont dans l'en-tête, pour que le graphe se construise sans LLM.
- Chaque fait sur une personne renvoie à sa source (réunion, décision) et à sa date.

### Facettes : une entité, plusieurs niveaux

Une même entité peut exister dans plusieurs repos, avec le même `id`. Exemple pour un événement financé par un partenaire :

```text
repo-n1/evenements/gala-annuel-2027.md     → date, lieu, partenaires: [organisation/acme-corp]
repo-n2/evenements/gala-annuel-2027.md     → organisateurs, logistique, plan de com
repo-n3/evenements/gala-annuel-2027.md     → budget, arbitrages du bureau
repo-n3/contributions/acme-gala-2027.md    → organisation/acme-corp, 3 000 €, date de versement
```

Un membre (niveau 1) voit qu'`acme-corp` est partenaire ; un membre de l'exécutif (niveau 3) voit aussi le montant. Le texte `3 000 €` n'existe pas dans l'index de niveau 1.

### Niveau par défaut des champs

Le niveau est décidé par le schéma, pas par le LLM.

| Champs | Niveau par défaut |
| :--- | :---: |
| `date`, `lieu`, `partenaires` (annoncés), `description_publique` | **1** |
| `organisateurs`, `logistique`, `communication`, `taches` | **2** |
| `montant`, `budget`, `contrat`, `arbitrage`, `partenaires` (non signés) | **3** |

Les schémas JSON sont dans `schemas/`.

---

## Outils MCP

Des outils de haut niveau pour limiter les allers-retours et les tokens.

| Outil | Renvoie |
| :--- | :--- |
| `contexte(entite, profondeur=1, budget=1500)` | La fiche fusionnée + résumés des voisins, en un appel |
| `chercher(requete, types?, depuis?)` | Des `id` + résumés d'une ligne (recherche hybride plein texte FTS5 + vecteurs RRF) |
| `chronologie(cible, depuis?)` | Décisions, réunions et jalons d'un projet ou d'une personne, dans l'ordre |
| `lire(id)` | Le document complet, en dernier recours |
| `proposer(type, contenu)` | Découpe / valide sous garde-fou schéma et crée une branche + PR dans le niveau approprié |

- **Ressources** : un `INDEX` par niveau (projets en cours, personnes clés, décisions récentes), stable et bien mis en cache.
- **Stratégie de lecture recommandée pour les agents** : `INDEX` → `chercher` → `contexte` → `lire` seulement si nécessaire.

---

## Flux d'écriture

```text
proposer() ──► FactSplitter (garde-fou schéma) ──► branche + PR ──► CI : YAML, liens, RGPD
                                                                           │
                                                                           ▼
                                                        validation humaine + notif validateurs
                                                                           │
                                                                           ▼
                                                        merge ──► webhook ──► réindexation ──► digest
```

- Les validateurs sont les responsables de chaque niveau, pas le président seul.
- Une PR non traitée sous 7 jours est fermée automatiquement.

---

## Authentification et autorisations

- **GitHub OAuth** ; le niveau est déterminé par l'appartenance aux équipes GitHub `niveau-1`, `niveau-2`, `niveau-3`.
- **Jetons d'accès de 1 h**, niveau revérifié à chaque renouvellement : retirer quelqu'un d'une équipe révoque son accès au serveur et aux repos.
- **Niveau 1** : connexion native par lien magique e-mail à usage unique (`contacts` + `gateway`) pour les membres sans compte GitHub.
- **Journal d'audit** de chaque lecture : utilisateur, entité, niveau, horodatage.

---

## Infrastructure

| Élément | Choix |
| :--- | :--- |
| Hébergement | Un VPS dédié (Caddy) ou mutualisé (Traefik), ~6–10 €/mois |
| Durcissement & Provisionnement | Ansible (`deploy/ansible/`) + conteneurs non-root `read_only: true`, `cap_drop: [ALL]` |
| Orchestration | Docker Compose : `caddy` (ou Traefik externe), `mcp-gateway`, `indexer`, `whatsapp`, `mailpit` (bac à sable SMTP interne) |
| Stockage | Volumes SQLite par niveau (`brain_db` monté `:ro` sur `mcp-gateway` et `whatsapp`) + coffre `brain_contacts` chiffré AES-256-GCM |
| Embeddings | Fournisseur `local` hors-ligne par défaut ou API externe compatible OpenAI |
| Secrets | `sops` + `age` |
| Déploiement | GitHub Actions (`ci.yml`, `validate-content.yml`, `release-and-deploy.yml`) |
| Sauvegardes | Repos Git + miroir ; sauvegarde chiffrée de `contacts` et `audit` ; index SQLite reconstructibles |
| Supervision | Healthchecks `/healthz`, journal d'audit JSONL, coupe-circuit budgétaire WhatsApp |

---

## Structure du dépôt

```text
.
├── README.md
├── PLAN.md
├── CHANGELOG.md
├── VERSION
├── schemas/               # schémas JSON des types et niveaux de champs (x-default-level)
├── templates/             # modèles Markdown : reunion, decision, evenement, personne…
├── validator/             # CLI brain-validate (YAML, liens, cohérence niveaux, RGPD)
├── indexer/               # CLI brain-indexer (SQLite FTS5 + vecteurs + webhook GitHub)
├── gateway/               # CLI brain-gateway (serveur MCP, OAuth GitHub & lien magique N1)
├── contacts/              # CLI brain-contacts (coffre RGPD AES-256-GCM + HKDF + HMAC)
├── proposer/              # création de branches/PR (local_git & GitHub REST) + métriques PR
├── digest/                # CLI brain-digest (récapitulatif e-mail hebdomadaire par niveau)
├── staging_ai/            # FactSplitter V2 sous garde-fou déterministe des schémas JSON
├── whatsapp/              # CLI brain-whatsapp (Meta WhatsApp Cloud API 1-to-1 + budget EUR)
├── deploy/
│   ├── ansible/           # provisionnement + durcissement VPS
│   ├── compose.yaml       # stack autonome avec Caddy TLS + Mailpit interne
│   ├── compose.traefik.yaml
│   ├── Caddyfile
│   └── .env.example
├── deployments/           # configurations d'instances (notes *.local.md hors Git)
├── .github/workflows/     # CI, validation des contenus, release GHCR & déploiement SSH
└── docs/
    ├── runbook.md         # procédures d'exploitation, révocation, RGPD, digest, WhatsApp
    ├── whatsapp-meta-verification.md
    ├── rgpd/              # notice d'information aux membres & registre des traitements
    └── adr/               # décisions d'architecture
```

Les contenus d'une association déployée vivent dans trois repos privés séparés : `brain-n1`, `brain-n2`, `brain-n3`.

---

## Démarrage rapide

```bash
# 1. Déchiffrer les secrets d'instance
sops -d deploy/secrets.enc.yaml > deploy/.env && chmod 600 deploy/.env

# 2. Démarrer la stack (ou compose.traefik.yaml sur VPS mutualisé)
docker compose --env-file deploy/.env -f deploy/compose.yaml up -d

# 3. Reconstruire les index SQLite
docker compose exec indexer brain-indexer rebuild --all
```

Connexion d'un client MCP : `https://brain.<domaine>/mcp` (OAuth GitHub ou lien magique N1).

---

## RGPD & Conformité WhatsApp

- Les coordonnées personnelles sont hors Git (`contacts.db` chiffré AES-256-GCM), effaçables sur demande via `brain-contacts erase`.
- Modèles prêts à l'emploi pour l'association dans [`docs/rgpd/`](./docs/rgpd/) (`notice-information-membres.md`, `registre-traitements.md`).
- Pas de capture de messages de groupes ni de bridges non officiels ; guide complet de vérification Meta Business et numéro dédié dans [`docs/whatsapp-meta-verification.md`](./docs/whatsapp-meta-verification.md).

## Exploitation

- **Mainteneur** : Aristide WAFO.
- **Binôme de secours** : chaque association déployant la solution désigne un binôme (savoir redémarrer, révoquer un accès, restaurer une sauvegarde, traiter une demande RGPD).
- Procédures détaillées dans [`docs/runbook.md`](./docs/runbook.md).
