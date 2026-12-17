# PLAN — Company Brain for Asso

Plan d'implémentation modulaire, de la **V0** à la **V3**. Voir [README.md](./README.md) pour l'architecture complète.

> **Note sur le mode de développement** : Le code de `company-brain-for-asso` est développé à l'aide d'agents IA. Les jalons ci-dessous représentent des **incréments fonctionnels vérifiables** (réalisables en sessions courtes par agents IA) plutôt que des estimations de charge humaine en semaines. Les seuls délais incompressibles lors d'un déploiement réel sont organisationnels ou externes (ex. validation de gouvernance en AG, vérification Meta Business pour WhatsApp).

---

## Décisions d'architecture

| # | Décision |
| :---: | :--- |
| **D1** | Solution sur mesure open-source pour associations ; les outils généralistes type Notion sont écartés (contrôle fin des accès par facette et économie de tokens MCP). |
| **D2** | Mainteneur du socle : Aristide WAFO. Chaque instance déployée désigne un binôme d'exploitation. |
| **D3** | Cas d'usage 1 : gestion de projet. Cas d'usage 2 : tenir tout le monde informé au bon niveau (décisions, réunions, infos clés). |
| **D4** | Git (Markdown + YAML) comme source de vérité ; index SQLite dérivés, un par niveau. |
| **D5** | Séparation physique des 3 niveaux : 3 repos privés (`brain-n1`, `brain-n2`, `brain-n3`), 3 index SQLite (`n1.db`, `n2.db`, `n3.db`). |
| **D6** | Découpage des informations en faits à l'écriture ; niveau de chaque champ fixé par le schéma ; niveau 3 par défaut. |
| **D7** | Aucune écriture directe : toute modification passe par une PR validée par un humain. |
| **D8** | Données personnelles hors Git (base chiffrée séparée, effaçable sur demande). |
| **D9** | Tâches dans GitHub Projects ; le Brain les lit et les agrège par `projet/*`. |

---

## Questions ouvertes (socle & déploiement)

### Socle technique (`company-brain-for-asso`)
- [ ] `mcp-gateway` en **Go** ou en **Python (FastMCP)** ?
- [ ] Fournisseur d'embeddings pour la V2.
- [ ] Connexion niveau 1 : lien magique e-mail inclus nativement ou compte GitHub obligatoire au départ ?

### Par instance déployée (voir `deployments/`)
- [ ] Désignation du binôme de secours d'exploitation.
- [ ] Désignation des validateurs de PR par niveau (niveau 3 → bureau exécutif, niveau 2 → coordination des pôles, niveau 1 → pôle communication).
- [ ] Choix du nom de domaine (`brain.<domaine>`).

---

## V0 — Socle et gestion de projet (lecture seule)

**Objectif** : le bureau et les leaders suivent les projets et retrouvent une décision en moins d'une minute, avec garantie d'étanchéité entre niveaux.

### Modèles & Schémas
- [ ] Écrire les schémas JSON (`schemas/`) : `personne`, `organisation`, `evenement`, `projet`, `reunion`, `decision`, `contribution`, `note`, avec le niveau par défaut de chaque champ.
- [ ] Écrire les modèles (`templates/`) pour chaque type.
- [ ] Fournir un jeu de données de test multi-niveaux (fixtures `n1`, `n2`, `n3`) incluant un cas de test financier sensible (ex. contribution partenaire `3 000 €` en niveau 3 uniquement).

### Initialisation d'instance (déploiement asso)
- [ ] Script / guide de création des repos privés `brain-n1`, `brain-n2`, `brain-n3`.
- [ ] Configuration des équipes GitHub `niveau-1`, `niveau-2`, `niveau-3`.
- [ ] Intégration avec GitHub Projects pour rattacher les tâches aux `projet/*`.

### CI de validation (pour les repos de contenu)
- [ ] Workflow sur chaque PR : validation du YAML par les schémas, détection des liens cassés, contrôle de cohérence des niveaux (un lien ≥ niveau de ses extrémités).
- [ ] Détection basique de données personnelles (e-mails, téléphones) qui bloque la PR.
- [ ] Fermeture automatique des PR inactives depuis 7 jours.

### Indexer
- [ ] Construire `nX.db` : tables `entities`, `edges`, index `FTS5`.
- [ ] Déclenchement par webhook GitHub au merge, reconstruction complète du niveau concerné.
- [ ] Générer la ressource `INDEX` de chaque niveau.

### Gateway MCP (lecture seule)
- [ ] Authentification GitHub OAuth, niveau déduit des équipes, jetons de 1 h.
- [ ] Ouverture exclusive des index `≤` niveau de l'utilisateur.
- [ ] Outils `chercher`, `contexte` (fusion des facettes, paramètre `budget`), `chronologie`, `lire`.
- [ ] Exposition de la ressource `INDEX` par niveau.
- [ ] Journal d'audit des lectures.

### Infra & Exploitation
- [ ] Playbooks Ansible + `vps-secure` pour provisionnement et durcissement VPS.
- [ ] Docker Compose : `caddy`, `mcp-gateway`, `indexer`.
- [ ] Secrets `sops` + `age` ; pipeline CD GitHub Actions.
- [ ] Healthcheck et alerte.
- [ ] `docs/runbook.md` : redémarrer, révoquer un accès, reconstruire les index, restaurer.

### Critères de réussite V0
- Suivi complet des projets opérationnel via MCP + GitHub Projects.
- Un utilisateur de niveau 1 ne trouve **aucune** donnée de niveau 2 ou 3 (suite de tests automatisés, dont la recherche du montant `3000` sur la fixture partenaire).
- Retirer un membre d'une équipe GitHub coupe son accès en moins d'une heure.

---

## V1 — Écriture et information partagée

**Objectif** : les membres proposent des informations via MCP, et chacun reçoit un récapitulatif hebdomadaire correspondant à son niveau.

- [ ] Outil `proposer(type, contenu)` : création d'une branche et d'une PR dans le bon repo de niveau.
- [ ] Notification des validateurs (e-mail) à l'ouverture d'une PR.
- [ ] Base `contacts` chiffrée hors Git, référencée par `id`, avec commande/procédure d'effacement RGPD.
- [ ] Générateur de récap hebdomadaire par niveau (décisions validées, comptes-rendus, avancement des projets, échéances), envoyé par e-mail aux niveaux 2 et 3.
- [ ] Garantie stricte : le récap n'utilise que du contenu mergé/validé et de son propre niveau.
- [ ] Modèle de notice d'information RGPD et registre des traitements pour l'association.

### Critères de réussite V1
- Au moins 70 % des responsables de pôles ouvrent le récap lors du déploiement pilote.
- Délai médian de validation d'une PR inférieur à 3 jours.
- Taux de rejet suivi (s'il est proche de 0 %, revoir le processus de validation).

---

## V2 — Découpage automatique et recherche sémantique

**Objectif** : un message brut (compte-rendu, note libre) est transformé automatiquement en faits typés et correctement classés par niveau.

- [ ] LLM léger en entrée du staging : découpage d'un texte brut en faits typés, liens proposés, champs pré-remplis.
- [ ] Garde-fou déterministe : le niveau reste fixé par le schéma JSON ; le LLM ne décide jamais du niveau.
- [ ] Résumés générés par facette, uniquement à partir du contenu de leur niveau.
- [ ] Embeddings par niveau (`sqlite-vec`) et recherche hybride (plein texte FTS5 + vecteurs, fusion côté serveur).
- [ ] Suite de tests de non-fuite sur les résumés et les agrégats.

### Critères de réussite V2
- Plus de 80 % des découpages proposés acceptés sans modification majeure.
- Aucune fuite détectée par la suite de tests automatisés sur un jeu d'exemples piégés.

---

## V3 — Canal WhatsApp

**Objectif** : les membres interagissent avec le Brain en message privé WhatsApp et reçoivent des relances ciblées.

- [ ] Guide de vérification de l'association auprès de Meta Business + numéro dédié.
- [ ] Connecteur API WhatsApp Cloud en direct : envoi de notes (`→ proposer`) et questions (`→ chercher` / `contexte`) en 1-to-1.
- [ ] Périmètre strict : bot limité aux connaissances et projets de l'association (pas d'assistant généraliste), conformément à la politique Meta sur l'IA.
- [ ] Liaison sécurisée numéro WhatsApp ↔ identité (`contacts`) ↔ niveau.
- [ ] Relances proactives sur les tâches via templates « utility » approuvés.
- [ ] Suivi et coupe-circuit des coûts : messages de service au-delà du quota gratuit mensuel et templates facturés.
- [ ] Pas de capture dans les groupes : les bridges non officiels (`Baileys`, `whatsmeow`) sont écartés (risque de bannissement + consentement RGPD).

### Critères de réussite V3
- Coût mensuel WhatsApp maintenu sous le plafond fixé par le bureau.
- Adoption active par les membres sur le canal privé.

---

## Risques et parades

| Risque | Impact | Parade |
| :--- | :--- | :--- |
| **Mainteneur unique indisponible** | Service à l'arrêt, accès non révoqués | Binôme de secours désigné par l'asso, `runbook.md`, exploitation automatisée |
| **Fuite d'une donnée de niveau 3** | Confiance perdue, partenaires exposés | Séparation physique (3 repos / 3 DB), niveau 3 par défaut, résumés par facette, tests de non-fuite en CI, audit |
| **Validation humaine engorgée** | Staging abandonné ou validations sans lecture | Validateurs répartis par niveau, fermeture auto à 7 jours, suivi du taux de rejet |
| **Faible adoption** | Outil non utilisé au quotidien | Récap poussé par e-mail, responsable produit identifié dans l'asso, WhatsApp en V3 |
| **Non-conformité RGPD** | Sanction, plainte d'un membre | Contacts chiffrés hors Git, notice d'information aux membres, registre des traitements |
| **Changement des règles ou tarifs Meta** | Surcoût, blocage du canal | WhatsApp découplé en V3, plafond de coût automatique, canal e-mail + MCP en socle |
