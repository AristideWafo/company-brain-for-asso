# Notice d'information RGPD — Membres (Articles 13 et 14)

> **Modèle pour `company-brain-for-asso`** — À adapter et valider par le bureau de l'association avant ouverture aux membres. Les champs entre crochets `[À compléter …]` doivent être renseignés par chaque instance déployée.

- **Dernière mise à jour** : `[À compléter : AAAA-MM-JJ]`
- **Version** : `1.0`

---

## 1. Responsable du traitement

Le responsable du traitement est **le bureau de l'association** :

- **Association** : `[À compléter : Dénomination exacte — association loi 1901]`
- **Adresse postale** : `[À compléter : Adresse du siège social]`
- **Représentant légal** : `[À compléter : Présidente / Président]`
- **Contact RGPD & demandes de droits** : `[À compléter : rgpd@domaine-asso.org]`
- **Référent technique & binôme d'exploitation** : `[À compléter : Mainteneur principal + binôme de secours]`

---

## 2. Finalités et bases légales (Article 6 RGPD)

Les données traitées dans le cadre de **Company Brain for Asso** poursuivent quatre finalités strictement encadrées :

| Finalité | Description | Base légale |
| :--- | :--- | :--- |
| **Suivi de projets et mémoire associative** | Centraliser les projets, décisions, réunions et comptes-rendus validés par pull request dans la base de connaissances (niveaux 1, 2 et 3). | Intérêt légitime de l'association et exécution des statuts (Art. 6.1.b / 6.1.f) |
| **Contrôle d'accès et authentification** | Gérer les habilitations par cercle (`niveau-1` Membres, `niveau-2` Leaders, `niveau-3` Exécutif), permettre l'authentification par GitHub OAuth ou lien magique e-mail (niveau 1) et journaliser les accès. | Intérêt légitime de sécurité et confidentialité (Art. 6.1.f) |
| **Récapitulatif hebdomadaire filtré par niveau** | Envoyer par e-mail aux membres inscrits (`digest_opt_in`) un condensé des contenus validés correspondant strictement à leur niveau d'accès (désinscription possible à tout moment). | Consentement (Art. 6.1.a) ou intérêt légitime selon la gouvernance statutaire avec droit d'opposition |
| **Canal privé WhatsApp 1-to-1 (optionnel, V3)** | Permettre aux membres ayant explicitement consenti (`whatsapp_opt_in`) d'interroger la base ou de proposer une note en message privé WhatsApp officiel (API Meta Cloud), et recevoir des relances via modèles « utility ». **Aucune capture de messages de groupes n'est effectuée.** | Consentement explicite et révocable à tout moment (Art. 6.1.a) |

---

## 3. Catégories de données et séparation technique

Conformément au principe de **minimisation** et de **protection dès la conception** :

1. **Aucune coordonnée personnelle dans Git** : les dépôts privés `brain-n1`, `brain-n2` et `brain-n3` (ainsi que les index SQLite dérivés `n1.db`, `n2.db`, `n3.db`) contiennent uniquement des fiches Markdown structurées référencées par identifiant technique (`personne/<slug>`). Un contrôle automatique en CI bloque toute pull request contenant une adresse e-mail ou un numéro de téléphone.
2. **Coffre-fort chiffré séparé (`contacts.db`)** : les coordonnées personnelles sont stockées hors Git sur un volume dédié :
   - identifiant technique (`personne/<slug>`), niveau d'accès (`1`, `2` ou `3`), préférences (`digest_opt_in`, `whatsapp_opt_in`) ;
   - nom complet, adresse e-mail, numéro de téléphone WhatsApp au format E.164, date et source du consentement — **chiffrés en AES-256-GCM** avec une clé dérivée par **HKDF-SHA256** et liés cryptographiquement au `person_id` (AAD) ;
   - index aveugles **HMAC-SHA256** (`email_hmac`, `whatsapp_hmac`) permettant de retrouver un contact sans stocker d'e-mail ni de numéro en clair dans les colonnes indexées.
3. **Jetons de lien magique** : seul le condensat **SHA-256** d'un jeton aléatoire à usage unique (validité 15 min) est conservé temporairement dans `contacts.db`.
4. **Journaux d'audit et reçus d'effacement** :
   - journal d'audit des lectures MCP (`person_id`, entité consultée, niveau, horodatage — sans coordonnée personnelle) ;
   - journal `erasure_log` conservant uniquement une empreinte **SHA-256** du `person_id`, l'horodatage et un motif générique (ex. `rgpd_request`).

---

## 4. Usage de l'intelligence artificielle (LLM) et garanties

Lorsqu'un module d'aide au découpage de notes ou de recherche sémantique (V2) est activé :

- **Pas d'entraînement sur vos coordonnées** : vos coordonnées personnelles (`email`, `whatsapp_phone`, `full_name`) ne sont **jamais** incluses dans les dépôts Git ni transmises aux modèles de langage ou d'embeddings. Les prompts envoyés au LLM portent uniquement sur des notes de travail de l'association et le fournisseur est utilisé sans réutilisation pour l'entraînement de modèles.
- **Découpage encadré et validation humaine** : le niveau de confidentialité de chaque champ est imposé de manière déterministe par les schémas JSON (niveau 3 par défaut). Aucune information n'est publiée automatiquement : toute écriture passe par une **pull request relue et validée par un humain** (aucune décision automatisée au sens de l'article 22 du RGPD).
- **Étanchéité par facette** : les résumés et embeddings d'un niveau donné ne sont jamais calculés à partir de données de niveau supérieur.

---

## 5. Destinataires et sous-traitants

L'accès aux données est strictement restreint :

- **Membres autorisés de l'association**, dans la limite exclusive de leur niveau d'habilitation (`N1` voit N1 ; `N2` voit N1–N2 ; `N3` voit N1–N3).
- **Bureau et validateurs désignés** (administration des accès et traitement des demandes RGPD).
- **Sous-traitants techniques** (à préciser selon le déploiement) :
  - hébergeur VPS : `[À compléter : ex. OVHcloud, datacenter UE]` ;
  - plateforme Git / OAuth / CI : GitHub Inc. (dépôts privés ; encadré par le Data Privacy Framework / clauses contractuelles types) ;
  - service d'envoi e-mail SMTP : `[À compléter : fournisseur SMTP]` ;
  - fournisseur LLM / embeddings (V2, optionnel) : `[À compléter : API ou exécution locale]` ;
  - Meta Platforms (WhatsApp Cloud API — V3, **uniquement** si `whatsapp_opt_in` est activé) : encadré par les conditions WhatsApp Business et les garanties de transfert applicables.

Aucune coordonnée n'est vendue, cédée ou partagée à des fins de prospection commerciale.

---

## 6. Durées de conservation

| Catégorie | Durée de conservation | Suite |
| :--- | :--- | :--- |
| **Coordonnées dans `contacts.db`** | Pendant toute la durée de l'adhésion ou du mandat, puis `[À compléter : ex. 12 mois]` après la fin d'adhésion. | Effacement définitif + `VACUUM` SQLite |
| **Jetons de lien magique** | 15 minutes de validité (usage unique). | Purge à l'effacement du compte ou maintenance périodique |
| **Journaux d'audit d'accès** | `[À compléter : ex. 12 mois glissants]`. | Suppression / rotation automatique |
| **Preuves d'effacement (`erasure_log`)** | `[À compléter : ex. 3 ans]` (strictement anonymisées : empreinte SHA-256 uniquement). | Suppression |
| **Fiches associatives dans Git** | Durée de vie de la mémoire associative (sans coordonnées personnelles). | Archivage ; pseudonymisation du slug `personne/<slug>` sur demande légitime |
| **Sauvegardes chiffrées de `contacts.db`** | `[À compléter : ex. 30 jours glissants]`. | Écrasement par rotation (réapplication des effacements en cas de restauration) |

---

## 7. Vos droits et effacement immédiat (Articles 15 à 22 RGPD)

Vous disposez à tout moment des droits suivants :

- **Droit d'accès** et de **rectification** de vos coordonnées ;
- **Droit à l'effacement immédiat** (« droit à l'oubli ») ;
- **Droit à la limitation** et **droit d'opposition** au traitement (notamment désinscription du récapitulatif hebdomadaire `digest_opt_in`) ;
- **Droit de retirer votre consentement** à tout moment pour le canal WhatsApp (`whatsapp_opt_in`) ;
- **Droit à la portabilité** des données fournies.

### Comment exercer vos droits ?

Écrivez au contact RGPD du bureau : **`[À compléter : rgpd@domaine-asso.org]`**.

Le bureau traite les demandes dans les meilleurs délais (et au maximum sous **1 mois** conformément à l'article 12.3 du RGPD). L'effacement technique de vos coordonnées est exécuté immédiatement par la commande :

```bash
brain-contacts erase --id personne/<votre-slug> --reason rgpd_request
```

Cette opération :
1. supprime définitivement votre fiche de la table `contacts` et tous vos jetons de la table `magic_links` ;
2. enregistre un récépissé anonymisé (`person_id_sha256`, horodatage, motif générique — sans aucune donnée personnelle en clair) ;
3. exécute immédiatement `VACUUM` sur la base SQLite pour purger les pages libres sur disque.

En cas de désaccord persistant, vous avez le droit d'introduire une réclamation auprès de l'autorité de contrôle compétente : **CNIL** (`https://www.cnil.fr`, 3 Place de Fontenoy, TSA 80715, 75334 Paris Cedex 07).
