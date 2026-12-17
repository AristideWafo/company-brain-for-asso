# Company Brain for Asso

Base de connaissances sécurisée et multi-niveaux conçue pour les associations (alumni, collectifs, réseaux étudiants ou professionnels). Chaque membre et ses agents IA (Claude, OpenCode, etc.) peuvent consulter et proposer des informations, selon leur niveau d'habilitation, via un point d'entrée unique : un **serveur MCP**.

- **Statut** : conception — voir [PLAN.md](./PLAN.md)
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
- **Un agrégat** (total, moyenne, comptage) prend le niveau de sa donnée la plus sensible.
- **Un lien** prend au minimum le niveau de ses deux extrémités.

---

## Architecture

```text
Claude / OpenCode / WhatsApp (V3)
               │
               │ OAuth (jeton 1 h, niveau = équipe GitHub)
               ▼
       ┌───────────────┐
       │  mcp-gateway  │  outils : contexte, chercher, chronologie, lire, proposer
       └───────┬───────┘
               │ ouvre uniquement les index ≤ niveau de l'utilisateur
       ┌───────┴───────┬───────────────┐
       ▼               ▼               ▼
     n1.db           n2.db           n3.db    ← SQLite (entités, liens, FTS5, vecteurs)
       ▲               ▲               ▲
       └─────── indexer (webhook GitHub, à chaque merge) ───────┐
                                                                │
    repo-n1         repo-n2         repo-n3   ← Markdown + YAML, PR validées
```

### Composants

| Composant | Rôle |
| :--- | :--- |
| `mcp-gateway` | Serveur MCP (Go ou FastMCP). Authentifie, détermine le niveau, interroge les index autorisés, fusionne les facettes, applique le budget de tokens, journalise les lectures. |
| `indexer` | Reconstruit l'index SQLite d'un niveau à chaque merge sur son repo. |
| `repo-n1/2/3` | Repos GitHub privés propres à chaque association déployée, un par niveau, contenant les fiches Markdown. |
| `contacts` | Petite base chiffrée hors Git pour les coordonnées personnelles, référencées par `id`. |
| `GitHub Projects` | Moteur de gestion des tâches ; l'indexeur rattache les tâches aux `projet/*`. |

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
| `chercher(requete, types?, depuis?)` | Des `id` + résumés d'une ligne (recherche hybride plein texte + vecteurs) |
| `chronologie(cible, depuis?)` | Décisions, réunions et jalons d'un projet ou d'une personne, dans l'ordre |
| `lire(id)` | Le document complet, en dernier recours |
| `proposer(type, contenu)` | Crée une branche + PR dans le staging du niveau approprié |

- **Ressources** : un `INDEX` par niveau (projets en cours, personnes clés, décisions récentes), stable et bien mis en cache.
- **Stratégie de lecture recommandée pour les agents** : `INDEX` → `chercher` → `contexte` → `lire` seulement si nécessaire.

---

## Flux d'écriture

```text
proposer() ──► branche + PR ──► CI : schéma YAML, liens cassés, détection de données perso
                                  │
                                  │ (V2) LLM léger : découpage en faits typés
                                  ▼
                         validation humaine (responsable du niveau)
                                  │
                                  ▼
                         merge ──► webhook ──► réindexation ──► notification
```

- Les validateurs sont les responsables de chaque niveau, pas le président seul.
- Une PR non traitée sous 7 jours est fermée automatiquement.

---

## Authentification et autorisations

- **GitHub OAuth** ; le niveau est déterminé par l'appartenance aux équipes GitHub `niveau-1`, `niveau-2`, `niveau-3`.
- **Jetons d'accès de 1 h**, niveau revérifié à chaque renouvellement : retirer quelqu'un d'une équipe révoque son accès au serveur et aux repos.
- **Niveau 1** : connexion par lien magique e-mail envisagée pour les membres sans compte GitHub.
- **Journal d'audit** de chaque lecture : utilisateur, entité, niveau, horodatage.

---

## Infrastructure

| Élément | Choix |
| :--- | :--- |
| Hébergement | Un VPS (ex. OVH, ~6–10 €/mois) |
| Durcissement | `vps-secure` (Ansible) |
| Provisionnement | Ansible |
| Orchestration | Docker Compose : `caddy`, `mcp-gateway`, `indexer` |
| TLS | Caddy (Let's Encrypt) |
| Stockage | Fichiers SQLite sur volume (un par niveau) + base `contacts` chiffrée |
| Embeddings | API externe (quelques centimes/mois) |
| Secrets | `sops` + `age` |
| Déploiement | GitHub Actions |
| Sauvegardes | Repos Git + miroir ; sauvegarde chiffrée de `contacts` ; index reconstructibles |
| Supervision | Healthcheck + alerte ; journal d'audit |

---

## Structure du dépôt

```text
.
├── README.md
├── PLAN.md
├── gateway/               # serveur MCP
├── indexer/               # construction des index SQLite
├── schemas/               # schémas JSON des types et niveaux de champs
├── templates/             # modèles : reunion, decision, evenement, personne…
├── deploy/
│   ├── ansible/           # provisionnement + durcissement
│   ├── compose.yaml
│   └── Caddyfile
├── deployments/           # configurations d'instances (notes *.local.md hors Git)
├── .github/workflows/     # CI (validation des fiches), CD (déploiement)
└── docs/
    ├── runbook.md         # redémarrer, révoquer un accès, restaurer
    └── adr/               # décisions d'architecture
```

Les contenus d'une association déployée vivent dans trois repos privés séparés : `brain-n1`, `brain-n2`, `brain-n3`.

---

## Démarrage (à compléter)

```bash
# 1. Secrets
sops -d deploy/secrets.enc.yaml > .env

# 2. Lancer en local
docker compose -f deploy/compose.yaml up -d

# 3. Reconstruire les index
docker compose exec indexer brain-indexer rebuild --all
```

Connexion d'un client MCP : `https://brain.<domaine>/mcp` (OAuth).

---

## RGPD

- Les coordonnées personnelles sont hors Git, chiffrées, effaçables sur demande.
- Information des membres sur le traitement et sur l'usage de LLM ; registre des traitements tenu par le bureau de l'association.
- Pas de capture de messages de groupes sans consentement des participants.

## Exploitation

- **Mainteneur** : Aristide WAFO.
- **Binôme de secours** : chaque association déployant la solution désigne un binôme (savoir redémarrer, révoquer un accès, restaurer une sauvegarde).
- Procédures dans `docs/runbook.md`.
