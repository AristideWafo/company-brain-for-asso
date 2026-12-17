# Déploiements d'instances (`deployments/`)

`company-brain-for-asso` est le socle logiciel générique et open-source. Chaque association qui déploie sa propre instance maintient :

1. **Trois dépôts GitHub privés dédiés aux contenus** : `brain-n1`, `brain-n2`, `brain-n3`.
2. **Trois équipes GitHub** dans son organisation : `niveau-1`, `niveau-2`, `niveau-3`.
3. **Sa fiche de déploiement locale** (non versionnée dans ce dépôt public) : `deployments/<nom-asso>.local.md` (ignorée par `.gitignore` afin de ne jamais exposer de noms de membres, partenaires ou décisions internes sur un dépôt public).

## Créer une fiche d'instance locale

Créez un fichier `deployments/mon-asso.local.md` contenant :
- Organisation GitHub cible et URLs des repos `brain-n1/2/3`
- Domaine (`https://brain.<domaine>/mcp`)
- Mainteneur, binôme de secours et validateurs par niveau
- Projets initiaux et jalons associatifs (ex. Assemblée Générale, lancement pilote)
