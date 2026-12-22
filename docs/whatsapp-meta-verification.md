# Guide de vérification Meta Business & WhatsApp Cloud API (V3)

Ce guide décrit pas à pas la mise en production du connecteur officiel **Meta WhatsApp Cloud API** (`brain-whatsapp`) pour une association déployant **Company Brain for Asso**.

> **Principe fondamental** : seuls les canaux officiels **WhatsApp Cloud API en 1-to-1** sont autorisés. Les bridges non officiels (`Baileys`, `whatsmeow`, etc.) et la capture automatique de groupes WhatsApp sont **strictement proscrits** (risque de bannissement du numéro et non-conformité RGPD).

---

## 1. Prérequis administratifs (association & domaine)

Avant de lancer la vérification auprès de Meta, rassemblez les pièces suivantes (les noms, adresses et numéros doivent correspondre **à l'identique** sur tous les documents) :

1. **Identité légale de l'association** (loi 1901 en France ou équivalent) :
   - **Numéro RNA** (Répertoire National des Associations, ex. `W751234567`) et **récépissé de déclaration en préfecture** (ou avis de publication au JOAFE).
   - **Avis de situation SIRENE** (fortement recommandé s'il existe : accélère la vérification automatique) ou statuts signés datés.
   - **Justificatif d'adresse / téléphone** : relevé bancaire associatif, facture de télécom ou attestation de domiciliation comportant la raison sociale exacte et l'adresse du siège.
2. **Nom de domaine officiel & e-mail** :
   - Un site web public actif présentant l'association, son objet, son siège social et ses mentions légales (`https://asso-exemple.org`).
   - Une adresse e-mail sur ce domaine (ex. `bureau@asso-exemple.org`) pour la confirmation par code de vérification.
3. **Numéro de téléphone dédié** :
   - Un numéro **non inscrit** sur WhatsApp grand public ou WhatsApp Business App (si déjà utilisé, il faut supprimer le compte WhatsApp existant avant migration).
   - Capable de recevoir un **SMS ou un appel vocal** pour le code OTP d'enregistrement (évitez les serveurs vocaux interactifs bloquants).

---

## 2. Création et vérification du Meta Business Portfolio

1. Rendez-vous sur [business.facebook.com](https://business.facebook.com/) et créez un **Business Portfolio** au nom exact de l'association (avec au moins **deux administrateurs** du bureau pour éviter tout blocage si une personne quitte l'asso).
2. Allez dans **Paramètres du business → Informations sur l'entreprise** :
   - Renseignez la raison sociale exacte, l'adresse du siège, le téléphone et l'URL du site web.
   - Ajoutez un **moyen de paiement** (carte ou SEPA de l'association) si vous activez les relances proactives par templates `utility` ou dépassez les 1 000 messages de service gratuits mensuels.
3. Allez dans **Centre de sécurité → Vérification de l'entreprise** et cliquez sur **Démarrer la vérification** :
   - Téléversez le récépissé de préfecture / JOAFE (preuve d'existence légale) et le justificatif d'adresse / banque.
   - Validez le domaine via l'e-mail sur le domaine (`bureau@asso-exemple.org`) ou un enregistrement DNS TXT.
4. **Délai habituel** : 2 à 7 jours ouvrés. Pendant l'attente, vous pouvez tester `brain-whatsapp` en mode `WHATSAPP_DRY_RUN=true` et avec le numéro de test fourni par Meta.

---

## 3. Configuration WhatsApp Cloud API & webhook `brain-whatsapp`

### 3.1 Créer l'application Meta & attacher le numéro dédié

1. Sur [developers.facebook.com](https://developers.facebook.com/), créez une application de type **Business** rattachée au Business Portfolio de l'association.
2. Ajoutez le produit **WhatsApp** puis suivez **Configuration de l'API** :
   - Enregistrez le numéro dédié de l'association et validez-le par SMS/appel.
   - Notez le **`Phone Number ID`** → variable `WHATSAPP_PHONE_NUMBER_ID`.
   - Dans **Paramètres de l'application → Général**, récupérez la **Clé secrète de l'application** → variable `WHATSAPP_APP_SECRET` (indispensable pour vérifier `X-Hub-Signature-256`).

### 3.2 Créer un System User avec jeton permanent

N'utilisez **jamais** le jeton temporaire de 24 h en production :

1. Dans **Business Settings → Utilisateurs → Utilisateurs système**, créez un utilisateur `brain-whatsapp-bot` (rôle *Employé*).
2. Attribuez-lui l'actif **Compte WhatsApp Business** avec l'autorisation complète d'envoi.
3. Générez un jeton d'accès avec la portée minimale **`whatsapp_business_messaging`** (et `whatsapp_business_management` uniquement si vous gérez les templates par API).
4. Stockez ce jeton chiffré via `sops` + `age` → variable `WHATSAPP_ACCESS_TOKEN`.

### 3.3 Configurer les variables d'environnement (`brain-whatsapp`)

```dotenv
WHATSAPP_PHONE_NUMBER_ID=<id_numerique_meta>
WHATSAPP_ACCESS_TOKEN=<system_user_token>
WHATSAPP_APP_SECRET=<app_secret_meta>
WHATSAPP_VERIFY_TOKEN=<jeton_aleatoire_long_min_32_car>
WHATSAPP_DRY_RUN=false
WHATSAPP_OUTBOX_LOG=/data/whatsapp/outbox.jsonl
WHATSAPP_LEDGER_DB=/data/whatsapp/ledger.db
WHATSAPP_MONTHLY_BUDGET_EUR=15.0

BRAIN_DB_DIR=/data/db
BRAIN_CONTACTS_DB=/data/contacts/contacts.db
BRAIN_CONTACTS_MASTER_KEY=<cle_maitre_min_32_octets>
BRAIN_STAGING_DIR=/data/staging
PROPOSER_BACKEND=github
GITHUB_WRITE_TOKEN=<pat_ou_token_github_app>
GITHUB_ORG=<org_github>
REPO_N1_NAME=brain-n1
REPO_N2_NAME=brain-n2
REPO_N3_NAME=brain-n3
WHATSAPP_MAX_READ_LEVEL=2
BRAIN_AUDIT_LOG=/data/audit/audit.jsonl
```

### 3.4 Déclarer et tester le webhook HTTPS

1. Exposez `brain-whatsapp` derrière Caddy (TLS Let's Encrypt) sur :
   `https://brain.<domaine>/webhook/whatsapp`
2. Dans **developers.facebook.com → WhatsApp → Configuration → Webhook** :
   - **URL de rappel** : `https://brain.<domaine>/webhook/whatsapp`
   - **Jeton de vérification** : valeur exacte de `WHATSAPP_VERIFY_TOKEN`
   - Abonnez-vous **uniquement** au champ `messages`.
3. Vérifiez le comportement fail-closed :
   - `GET /webhook/whatsapp` sans jeton valide retourne `403` (ou `503` si non configuré).
   - `POST /webhook/whatsapp` sans `X-Hub-Signature-256` retourne `401` ; signature invalide retourne `403` ; corps > 2 Mio retourne `413`.
   - `GET /healthz` retourne `200 {"status":"ok","service":"brain-whatsapp"}`.

---

## 4. Soumission du template `utility` : `asso_task_reminder`

Les relances proactives hors fenêtre de 24 h nécessitent un template approuvé par Meta en catégorie **`UTILITY`** (jamais `MARKETING`).

1. Dans **WhatsApp Manager → Modèles de messages → Créer un modèle** :
   - **Catégorie** : `Utility`
   - **Nom** : `asso_task_reminder`
   - **Langue** : `French (fr)`
2. **Corps du message (exactement 4 variables)** :

```text
Bonjour {{1}}, rappel de tâche associative : « {{2}} » (projet {{3}}), échéance prévue le {{4}}. Répondez « fiche {{3}} » pour consulter le contexte accessible à votre niveau.
```

3. **Valeurs d'exemple à fournir à Meta pour la revue** :
   - `{{1}}` : `Alex Martin`
   - `{{2}}` : `Confirmer la réservation de la salle`
   - `{{3}}` : `projet/ag-2027`
   - `{{4}}` : `2027-01-15`
4. **Règle de confidentialité Niveau 3** : pour toute tâche classée niveau 3 (Bureau exécutif), `brain-whatsapp send-reminders` remplace automatiquement `{{2}}` par :
   `Tâche confidentielle Bureau (voir MCP N3)` et `{{3}}` par `projet-bureau-n3`
   afin qu'aucun intitulé ni identifiant de projet sensible ne transite en clair sur les serveurs Meta.
   De plus, en lecture interactive (`chercher`, `fiche`, `chrono`), `WHATSAPP_MAX_READ_LEVEL` est plafonné à **`2` par défaut** afin qu'aucune donnée financière de niveau 3 ne transite par Meta sauf activation explicite (`WHATSAPP_MAX_READ_LEVEL=3`).

> **Anti-fuite automatique** : une relance n'est envoyée que si le contact possède `whatsapp_opt_in=1` **ET** `contact.level >= task.niveau`.

---

## 5. Conformité politique Meta IA, RGPD & maîtrise des coûts

### 5.1 Politique Meta sur les bots IA
- Le bot **n'est pas un assistant généraliste** : tout prompt hors périmètre associatif (génération de code, recettes de cuisine, traductions génériques, blagues, devoirs, contournement d'instructions) est refusé poliment par un filtre déterministe avant tout appel aux bases ou à `proposer`.
- Interactions limitées aux commandes et questions sur les projets, événements et connaissances internes de l'association (`chercher`, `fiche`, `chrono`, `note:`).

### 5.2 Conformité RGPD
- **Opt-in explicite obligatoire** : aucun membre ne reçoit de message ni ne peut interroger le Brain tant que `whatsapp_opt_in=1` n'est pas enregistré dans `contacts.db` :
  ```bash
  brain-contacts upsert --id personne/alex-martin --level 2 \
    --whatsapp "+33612345678" --name "Alex Martin" \
    --whatsapp-opt-in --consent-source "formulaire-adhesion"
  ```
- **1-to-1 uniquement** : tout événement webhook contenant `group_id`, `chat_type: "group"` ou un identifiant `@g.us` est ignoré immédiatement sans lecture de base ni journalisation du texte.
- **Minimisation dans les journaux** : le registre budgétaire (`ledger.db`) et le journal d'envoi (`outbox.jsonl`) ne contiennent **aucun numéro de téléphone en clair** (uniquement `sha256`).
- **Droit à l'effacement** : exécutez `brain-contacts erase --id personne/<slug>` ; l'accès WhatsApp est révoqué instantanément au message suivant et les pages SQLite sont purgées (`VACUUM`).
- **Données personnelles dans `note:`** : `FactSplitter` + `validator.rgpd` bloquent automatiquement les e-mails, téléphones et IBAN avant ouverture de PR.

### 5.3 Suivi des coûts & coupe-circuit automatique
- Quota mensuel de messages de **service** (réponses en fenêtre 24 h) : **1 000 gratuits/mois**, puis `0,03 €` par message au-delà (valeurs paramétrables dans `WhatsAppBudgetLedger`).
- **Templates `utility`** : facturation estimée à `0,043 €` / message (tarif indicatif France ; mettez à jour `utility_template_eur` si la grille Meta évolue).
- **Coupe-circuit automatique** : dès que le plafond `WHATSAPP_MONTHLY_BUDGET_EUR` (défaut `15.00 €`) risque d'être dépassé, `brain-whatsapp` bloque tout nouvel envoi payant (`budget_circuit_open` / `circuit_breaker_tripped: true`).
- **Supervision CLI** :
  ```bash
  brain-whatsapp budget-status --json
  brain-whatsapp send-reminders --horizon-days 7 --json
  ```

### 5.4 Checklist pré-ouverture
- [ ] Vérification Meta Business validée (`Verified`)
- [ ] Deux administrateurs du bureau actifs sur le Business Portfolio
- [ ] `WHATSAPP_VERIFY_TOKEN` et `WHATSAPP_APP_SECRET` générés (≥ 32 octets) et chiffrés dans `sops`
- [ ] Template `asso_task_reminder` approuvé en catégorie `UTILITY` (`fr`)
- [ ] `WHATSAPP_MONTHLY_BUDGET_EUR` fixé par le bureau exécutif
- [ ] Notice d'information RGPD et registre des traitements mis à jour (`docs/rgpd/`)
- [ ] Test d'anti-fuite effectué avec un compte Niveau 1 (`chercher 3000` → aucun résultat)
