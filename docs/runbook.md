# Runbook d'exploitation — Company Brain for Asso

Ce guide opérationnel est destiné au **mainteneur** ainsi qu'au **binôme de secours** désigné par chaque association déployant **Company Brain for Asso**. Toutes les commandes sont prêtes à être copiées-collées sur le VPS cible.

---

## 0. Repères d'architecture sur le VPS

Par défaut (rôle Ansible `brain_host`), l'instance est installée dans `/opt/company-brain-for-asso` :

| Élément | Chemin / Ressource | Rôle et isolation |
| :--- | :--- | :--- |
| Répertoire d'installation | `/opt/company-brain-for-asso` | Contient `compose.yaml`, `compose.traefik.yaml`, `Caddyfile` et `.env` (`chmod 600`) |
| Stack VPS autonome (Caddy) | `compose.yaml` | Démarre `caddy` (TLS Let's Encrypt 80/443), `mcp-gateway` (`:8000`), `indexer` (`:8001`), `whatsapp` (`:8002`) et `mailpit` (interne `:1025`) |
| Stack VPS mutualisé (Traefik) | `compose.traefik.yaml` | Branche `mcp-gateway`, `indexer` (`/webhook/github`) et `whatsapp` (`/webhook/whatsapp`) sur `${TRAEFIK_NETWORK:-proxy}` (`mailpit` reste 100 % interne) |
| Volume SQLite `brain_db` | `/data/db` (`n1.db`, `n2.db`, `n3.db`) | Monté en **lecture seule noyau (`:ro`)** dans `mcp-gateway` et `whatsapp`, et en écriture (`:rw`) uniquement dans `indexer` |
| Volume Git `brain_repos` | `/data/repos/brain-n1..3` | Clones locaux des 3 dépôts privés de contenu, monté uniquement dans `indexer` |
| Volume RGPD `brain_contacts` | `/data/contacts/contacts.db` | Coffre-fort chiffré AES-256-GCM + HKDF hors Git (`:rw` sur `mcp-gateway` pour consommation des liens magiques N1, `:ro` sur `whatsapp`) |
| Volume Staging `brain_staging` | `/data/staging` | Dépôts de staging Git locaux pour `proposer` (`PROPOSER_BACKEND=local_git`) |
| Volume WhatsApp `brain_whatsapp` | `/data/whatsapp/ledger.db` | Registre comptable SQLite et coupe-circuit budgétaire mensuel WhatsApp |
| Volume d'audit `brain_audit` | `/data/audit/audit.jsonl` | Journal JSONL append-only de toutes les lectures MCP (`user`, `level`, `action`, `target`, `timestamp`) |
| Sonde locale `/healthz` | `http://127.0.0.1:18000/healthz` | Port loopback local (`GATEWAY_BIND_PORT`) identique en mode Caddy et Traefik |
| Bac à sable SMTP `mailpit` | `http://127.0.0.1:18025` | Interface Web loopback locale (tunnel SSH uniquement, jamais exposée sur Internet ni Traefik) |

> **Convention dans les commandes ci-dessous** :
> Définissez la variable `COMPOSE_FILE` selon votre mode d'hébergement :
> ```bash
> cd /opt/company-brain-for-asso
> # VPS dédié avec Caddy :
> export COMPOSE_FILE=compose.yaml
> # OU VPS mutualisé avec Traefik :
> # export COMPOSE_FILE=compose.traefik.yaml
> ```

---

## 1. Vérifier l'état et redémarrer les services

### Vérifier la santé des conteneurs et des sondes HTTP

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml

# 1. État des conteneurs (doivent afficher "Up ... (healthy)")
docker compose --env-file .env -f "${COMPOSE_FILE}" ps

# 2. Sonde de santé locale du gateway MCP
curl -fsS http://127.0.0.1:${GATEWAY_BIND_PORT:-18000}/healthz && echo

# 3. Sonde de santé interne de l'indexeur webhook
docker compose --env-file .env -f "${COMPOSE_FILE}" exec indexer \
  python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8001/healthz').read().decode())"

# 4. Sonde de santé interne du connecteur WhatsApp Cloud API
docker compose --env-file .env -f "${COMPOSE_FILE}" exec whatsapp \
  python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8002/healthz').read().decode())"

# 5. Consulter les 100 dernières lignes de journaux
docker compose --env-file .env -f "${COMPOSE_FILE}" logs --tail=100 mcp-gateway indexer whatsapp
```

### Redémarrer proprement les services

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml

# Valider la configuration avant tout redémarrage
docker compose --env-file .env -f "${COMPOSE_FILE}" config -q

# Redémarrer le gateway MCP, l'indexeur et le connecteur WhatsApp
docker compose --env-file .env -f "${COMPOSE_FILE}" restart mcp-gateway indexer whatsapp

# Vérifier le retour au vert
curl -fsS http://127.0.0.1:${GATEWAY_BIND_PORT:-18000}/healthz && echo
```

---

## 2. Révoquer un accès en urgence (< 5 minutes)

L'architecture utilise des jetons JWT signés HMAC-SHA256 d'une durée de vie maximale de **1 heure (3600 s)**, liés à l'appartenance aux équipes GitHub `niveau-1`, `niveau-2`, `niveau-3` (ou à un lien magique Niveau 1 issu de `contacts.db`).

- **Cas standard (départ planifié)** : retirer le membre de l'équipe GitHub (et effacer son entrée `contacts` via `brain-contacts erase`, voir section 6) suffit — son accès expire automatiquement en moins d'1 h.
- **Cas d'urgence (< 5 min, compromission de poste ou départ sensible du bureau exécutif N3)** : suivez les 3 étapes ci-dessous pour couper **instantanément** tout jeton actif en cours de validité.

### Étape A — Retirer les droits dans l'organisation GitHub (1 min)

1. Ouvrez `https://github.com/orgs/<GITHUB_ORG>/teams`.
2. Retirez immédiatement l'utilisateur des équipes `niveau-3`, `niveau-2` et/ou `niveau-1` (ou retirez-le complètement de l'organisation GitHub s'il quitte l'association).
3. Vérifiez qu'aucun collaborateur direct hors équipe n'a accès aux dépôts privés `brain-n1`, `brain-n2`, `brain-n3`.

### Étape B — Invalider immédiatement les jetons < 1 h actifs via rotation de `BRAIN_JWT_SECRET` (2 min)

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml

# 1. Générer un nouveau secret HMAC-SHA256 de 256 bits (64 caractères hex)
NEW_SECRET="$(openssl rand -hex 32)"

# 2. Si vous gérez vos secrets avec sops + age (recommandé) :
#    Mettez à jour BRAIN_JWT_SECRET dans secrets.enc.yaml puis re-déchiffrez :
#    sops set secrets.enc.yaml '["BRAIN_JWT_SECRET"]' "\"${NEW_SECRET}\""
#    sops -d secrets.enc.yaml > .env && chmod 600 .env
#
#    En urgence directe sur le fichier .env local (pensez à répercuter dans sops ensuite) :
sed -i.bak "s|^BRAIN_JWT_SECRET=.*|BRAIN_JWT_SECRET=${NEW_SECRET}|" .env
chmod 600 .env
rm -f .env.bak

# 3. Vérifier qu'aucun jeton statique de test n'est actif en production
grep -E '^BRAIN_STATIC_TOKENS_JSON=' .env

# 4. Recréer uniquement mcp-gateway pour charger le nouveau secret immédiatement
docker compose --env-file .env -f "${COMPOSE_FILE}" up -d --force-recreate mcp-gateway
curl -fsS http://127.0.0.1:${GATEWAY_BIND_PORT:-18000}/healthz && echo
```

> Tous les clients MCP connectés reçoivent immédiatement `HTTP 401 Invalid or expired credentials` : seuls les membres toujours autorisés peuvent ré-obtenir un jeton.

### Étape C — Vérifier le journal d'audit des lectures (1 min)

```bash
# Rechercher toutes les lectures effectuées par l'utilisateur révoqué
docker compose --env-file .env -f "${COMPOSE_FILE}" exec mcp-gateway \
  python -c "
import json, pathlib
p = pathlib.Path('/data/audit/audit.jsonl')
if p.exists():
    for line in p.read_text(encoding='utf-8').splitlines():
        rec = json.loads(line)
        if rec.get('user') == 'LOGIN_GITHUB_A_VERIFIER':
            print(line)
"
```

---

## 3. Reconstruire les index SQLite (`n1.db`, `n2.db`, `n3.db`)

Les bases SQLite sont purement dérivées des dépôts Git `brain-n1`, `brain-n2`, `brain-n3`. L'indexeur construit chaque base (entités, graphe, index plein texte FTS5 et embeddings vectoriels du niveau) dans un fichier temporaire puis effectue un remplacement atomique (`os.replace`), **sans interrompre** les lectures en cours sur `mcp-gateway` ni `whatsapp`.

### Initialisation (premier déploiement) des clones Git dans le volume `brain_repos`

Si les dépôts `brain-n1`, `brain-n2`, `brain-n3` ne sont pas encore clonés dans `/data/repos`, utilisez une clé SSH de déploiement en lecture seule par dépôt (recommandé, aucun secret stocké dans `.git/config`) ou un en-tête HTTP éphémère sans enregistrer de jeton dans l'URL du remote :

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml

# Option A (recommandée) — Clés SSH de déploiement lecture seule montées dans ~/.ssh :
for lvl in 1 2 3; do
  docker compose --env-file .env -f "${COMPOSE_FILE}" exec indexer \
    git clone "git@github.com:${GITHUB_ORG}/brain-n${lvl}.git" "/data/repos/brain-n${lvl}"
done

# Option B — Clone HTTPS avec jeton transmis via en-tête HTTP éphémère (l'URL dans .git/config reste propre) :
for lvl in 1 2 3; do
  docker compose --env-file .env -f "${COMPOSE_FILE}" exec indexer \
    python -c "
import base64, os, subprocess, sys
lvl = sys.argv[1]
org = os.environ['GITHUB_ORG']
tok = os.environ['GITHUB_TOKEN']
basic = base64.b64encode(f'x-access-token:{tok}'.encode()).decode()
subprocess.run([
    'git', '-c', f'http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}',
    'clone', f'https://github.com/{org}/brain-n{lvl}.git', f'/data/repos/brain-n{lvl}',
], check=True)
" "${lvl}"
done
```

### Synchroniser Git et reconstruire tous les niveaux (`n1.db`, `n2.db`, `n3.db`)

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml

# 1. Mettre à jour chaque dépôt de contenu en fast-forward strict
for lvl in 1 2 3; do
  docker compose --env-file .env -f "${COMPOSE_FILE}" exec indexer \
    git -C "/data/repos/brain-n${lvl}" pull --ff-only
done

# 2. Reconstruire atomiquement les 3 index SQLite FTS5 + vecteurs (+ tâches GitHub Projects si configurées)
docker compose --env-file .env -f "${COMPOSE_FILE}" exec indexer \
  brain-indexer rebuild --all

# 3. Variante : reconstruire un seul niveau (ex. niveau 2 uniquement)
docker compose --env-file .env -f "${COMPOSE_FILE}" exec indexer \
  brain-indexer rebuild --level 2
```

---

## 4. Déployer une version ou effectuer un Rollback

Chaque release publie une image Docker immuable taguée SemVer : `ghcr.io/aristidewafo/company-brain-for-asso:<version>`. Ne déployez **jamais** le tag mutable `:latest` en production afin de garantir un retour arrière déterministe.

### Déployer une nouvelle version (ex. `1.0.0`)

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml
TARGET_VERSION="1.0.0"

cp -p .env .env.previous
sed -i.tmp "s|^BRAIN_IMAGE=.*|BRAIN_IMAGE=ghcr.io/aristidewafo/company-brain-for-asso:${TARGET_VERSION}|" .env && rm -f .env.tmp

docker compose --env-file .env -f "${COMPOSE_FILE}" config -q
docker compose --env-file .env -f "${COMPOSE_FILE}" pull
docker compose --env-file .env -f "${COMPOSE_FILE}" up -d --remove-orphans

curl -fsS http://127.0.0.1:${GATEWAY_BIND_PORT:-18000}/healthz && echo
```

### Rollback immédiat vers une version antérieure connue (ex. `0.1.0`)

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml
ROLLBACK_VERSION="0.1.0"

sed -i.tmp "s|^BRAIN_IMAGE=.*|BRAIN_IMAGE=ghcr.io/aristidewafo/company-brain-for-asso:${ROLLBACK_VERSION}|" .env && rm -f .env.tmp

docker compose --env-file .env -f "${COMPOSE_FILE}" pull
docker compose --env-file .env -f "${COMPOSE_FILE}" up -d --remove-orphans

curl -fsS http://127.0.0.1:${GATEWAY_BIND_PORT:-18000}/healthz && echo
```

---

## 5. Sauvegarder & Restaurer (`sops + age`, Git, Audit & RGPD)

### Ce qu'il faut sauvegarder (et ce qui est reconstructible)

1. **Contenus `brain-n1`, `brain-n2`, `brain-n3`** : GitHub est l'hébergeur primaire ; conservez un miroir Git chiffré hebdomadaire (`git clone --mirror`).
2. **Secrets d'instance (`secrets.enc.yaml`)** : chiffrés avec **`sops` + `age`**. La clé privée `age` (`keys.txt`) doit être détenue dans le coffre de mots de passe partagé entre le mainteneur et le binôme de secours de l'association.
3. **Journal d'audit (`/data/audit/audit.jsonl`) et registre WhatsApp (`/data/whatsapp/ledger.db`)** : archivez-les périodiquement pour la traçabilité des accès et des coûts.
4. **Base `contacts` hors Git (`/data/contacts/contacts.db`)** : déjà chiffrée au repos (AES-256-GCM + HKDF via `BRAIN_CONTACTS_MASTER_KEY`), sauvegardée sous forme d'archive `age` à durée de rétention bornée (pensez à régénérer la sauvegarde après un effacement RGPD).
5. **Bases SQLite (`n1.db`, `n2.db`, `n3.db`)** : **éphémères / dérivées** — il est inutile de les sauvegarder, `brain-indexer rebuild --all` les régénère en quelques secondes.

### Chiffrer / Déchiffrer les secrets avec `sops + age`

```bash
# Générer une paire de clés age (une seule fois lors de l'initialisation de l'asso)
age-keygen -o ~/.config/sops/age/keys.txt
chmod 600 ~/.config/sops/age/keys.txt

# Chiffrer un fichier d'environnement avec la clé publique age1... du mainteneur ET celle du binôme
sops --encrypt --age age1mainteneur...,age1binome... .env > secrets.enc.yaml

# Déchiffrer vers /opt/company-brain-for-asso/.env sur le VPS
SOPS_AGE_KEY_FILE=/root/.config/sops/age/keys.txt \
  sops --decrypt --output-type dotenv secrets.enc.yaml > /opt/company-brain-for-asso/.env
chmod 600 /opt/company-brain-for-asso/.env
```

### Créer une archive de sauvegarde chiffrée (journaux d'audit, contacts + miroirs Git)

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="/opt/company-brain-for-asso/backups/${STAMP}"
install -d -m 0700 "${BACKUP_DIR}"

# 1. Copier le journal d'audit JSONL et le coffre chiffré contacts.db
docker compose --env-file .env -f "${COMPOSE_FILE}" cp \
  mcp-gateway:/data/audit/audit.jsonl "${BACKUP_DIR}/audit.jsonl" || true
docker compose --env-file .env -f "${COMPOSE_FILE}" cp \
  mcp-gateway:/data/contacts/contacts.db "${BACKUP_DIR}/contacts.db" || true

# 2. Sauvegarder les bundles Git complets des 3 niveaux depuis brain_repos
for lvl in 1 2 3; do
  docker compose --env-file .env -f "${COMPOSE_FILE}" exec indexer \
    git -C "/data/repos/brain-n${lvl}" bundle create "/tmp/brain-n${lvl}.bundle" --all
  docker compose --env-file .env -f "${COMPOSE_FILE}" cp \
    "indexer:/tmp/brain-n${lvl}.bundle" "${BACKUP_DIR}/brain-n${lvl}.bundle"
done

# 3. Chiffrer l'archive complète avec age avant transfert hors-site
tar -C "/opt/company-brain-for-asso/backups" -czf - "${STAMP}" \
  | age -r "age1REMPLACER_PAR_CLE_PUBLIQUE_ASSO" \
  > "/opt/company-brain-for-asso/backups/brain-backup-${STAMP}.tar.gz.age"
rm -rf "${BACKUP_DIR}"
```

### Restaurer sur un VPS vierge de remplacement

1. **Préparer l'inventaire et provisionner le VPS** depuis votre poste d'administration avec Ansible :
   ```bash
   cp deploy/ansible/inventory/hosts.ini.example deploy/ansible/inventory/hosts.ini
   # Éditez deploy/ansible/inventory/hosts.ini avec l'IP du nouveau VPS, puis lancez :
   ansible-playbook -i deploy/ansible/inventory/hosts.ini deploy/ansible/playbooks/site.yml \
     -e brain_start_services=false
   ```
2. **Déchiffrer `.env`** sur le nouveau VPS :
   ```bash
   SOPS_AGE_KEY_FILE=/root/.config/sops/age/keys.txt \
     sops --decrypt --output-type dotenv secrets.enc.yaml > /opt/company-brain-for-asso/.env
   chmod 600 /opt/company-brain-for-asso/.env
   ```
3. **Démarrer les conteneurs, cloner `brain-n1..3` (sans jeton en clair dans `.git/config`) et reconstruire les index** :
   ```bash
   ansible-playbook -i deploy/ansible/inventory/hosts.ini deploy/ansible/playbooks/site.yml
   # Puis sur le VPS (avec clés SSH de déploiement configurées, ou Option B de la section 3) :
   cd /opt/company-brain-for-asso
   for lvl in 1 2 3; do
     docker compose --env-file .env -f compose.yaml exec indexer \
       git clone "git@github.com:${GITHUB_ORG}/brain-n${lvl}.git" \
       "/data/repos/brain-n${lvl}"
   done
   docker compose --env-file .env -f compose.yaml exec indexer brain-indexer rebuild --all
   curl -fsS http://127.0.0.1:18000/healthz && echo
   ```
4. **Basculer l'enregistrement DNS** `A` / `AAAA` de `BRAIN_HOSTNAME` vers l'IP du nouveau VPS (Caddy ou Traefik émet automatiquement le certificat TLS Let's Encrypt).

---

## 6. Opérations RGPD (`brain-contacts`), Récapitulatif hebdomadaire (`brain-digest`) & Budget WhatsApp (`brain-whatsapp`)

### 6.1 Gérer les contacts chiffrés et exécuter un droit à l'effacement RGPD (`brain-contacts erase`)

Aucune coordonnée personnelle (e-mail, téléphone WhatsApp) ne figure dans Git : tout est chiffré dans `/data/contacts/contacts.db` (AES-256-GCM + HKDF-SHA256 + index aveugles HMAC-SHA256). Les modèles réglementaires de l'association sont disponibles dans `docs/rgpd/notice-information-membres.md` et `docs/rgpd/registre-traitements.md`.

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml

# 1. Enregistrer ou mettre à jour un membre (avec consentements explicites digest / WhatsApp)
docker compose --env-file .env -f "${COMPOSE_FILE}" exec mcp-gateway \
  brain-contacts upsert \
    --id personne/camille-durand \
    --level 2 \
    --name "Camille Durand" \
    --email "camille.durand@example.org" \
    --whatsapp "+33612345678" \
    --digest-opt-in \
    --whatsapp-opt-in \
    --consent-source "adhesion-2026"

# 2. Consulter une fiche ou lister le coffre
docker compose --env-file .env -f "${COMPOSE_FILE}" exec mcp-gateway \
  brain-contacts get --id personne/camille-durand
docker compose --env-file .env -f "${COMPOSE_FILE}" exec mcp-gateway \
  brain-contacts list

# 3. Exécuter une demande d'effacement RGPD (supprime les coordonnées, révoque les liens magiques,
#    journalise uniquement un récépissé anonymisé SHA-256 sans PII, et compacte la base par VACUUM)
docker compose --env-file .env -f "${COMPOSE_FILE}" exec mcp-gateway \
  brain-contacts erase --id personne/camille-durand --reason rgpd_request --json
```

> Après un effacement RGPD, créez une nouvelle sauvegarde chiffrée (section 5) et purgez les archives `contacts.db` antérieures arrivées à échéance conformément au délai annoncé dans `docs/rgpd/registre-traitements.md`.

### 6.2 Prévisualiser et envoyer le récapitulatif hebdomadaire isolé par niveau (`brain-digest`)

Le générateur `brain-digest` n'ouvre **jamais** une base supérieure au niveau demandé (`n2.db` uniquement pour le récap niveau 2, `n3.db` pour le récap niveau 3) et n'exploite que du contenu validé et mergé.

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml

# 1. Prévisualiser en Markdown (sans envoi SMTP) le récapitulatif Niveau 2 des 7 derniers jours
docker compose --env-file .env -f "${COMPOSE_FILE}" exec mcp-gateway \
  brain-digest preview --level 2 --db-dir /data/db

# 2. Envoyer les récapitulatifs hebdomadaires Niveau 2 et Niveau 3 aux membres ayant opt-in
docker compose --env-file .env -f "${COMPOSE_FILE}" exec mcp-gateway \
  brain-digest send --level 2 --db-dir /data/db --contacts-db /data/contacts/contacts.db
docker compose --env-file .env -f "${COMPOSE_FILE}" exec mcp-gateway \
  brain-digest send --level 3 --db-dir /data/db --contacts-db /data/contacts/contacts.db
```

> **Vérification locale via le bac à sable Mailpit** : tant que `SMTP_HOST=mailpit` est actif, aucun e-mail ne sort sur Internet. Ouvrez un tunnel SSH depuis votre poste (`ssh -L 18025:127.0.0.1:18025 user@vps`) puis consultez `http://127.0.0.1:18025` pour inspecter les notifications PR, liens magiques et récapitulatifs.

### 6.3 Superviser le budget WhatsApp V3 et les relances (`brain-whatsapp budget-status`)

Le service `whatsapp` (voir `docs/whatsapp-meta-verification.md` pour la vérification Meta Business) applique un coupe-circuit automatique dès que la dépense mensuelle atteint `WHATSAPP_MONTHLY_BUDGET_EUR` (par défaut `15.0` €).

```bash
cd /opt/company-brain-for-asso
export COMPOSE_FILE=compose.yaml  # ou compose.traefik.yaml

# 1. Consulter la consommation mensuelle et l'état du coupe-circuit budgétaire
docker compose --env-file .env -f "${COMPOSE_FILE}" exec whatsapp \
  brain-whatsapp budget-status

# 2. Sortie JSON structurée pour supervision / alerte cron
docker compose --env-file .env -f "${COMPOSE_FILE}" exec whatsapp \
  brain-whatsapp budget-status --json

# 3. Déclencher les relances proactives sur les tâches arrivant à échéance sous 7 jours
#    (templates Meta "utility" approuvés, filtrés strictement selon le niveau du responsable)
docker compose --env-file .env -f "${COMPOSE_FILE}" exec whatsapp \
  brain-whatsapp send-reminders --horizon-days 7
```
