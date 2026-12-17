---
id: personne/prenom-nom
type: personne
niveau: 1
nom: "Prénom Nom"
role_public: "Rôle ou fonction publique au sein de l'association"
statut: "actif"
date: 2026-09-01
tags:
  - annuaire
  - membre
resume: "Membre de l'association ; rôle public et rattachement aux projets annoncés."
---

# Prénom Nom

## Parcours et rôle dans l'association

Décrire ici uniquement les informations publiques adaptées au niveau du dépôt (`niveau: 1` pour l'annuaire public, `niveau: 2` pour les responsabilités opérationnelles de pôle, `niveau: 3` pour les sujets exécutifs).

## Règles de rédaction

- **Aucune donnée personnelle dans Git** : pas d'adresse e-mail, pas de numéro de téléphone, pas d'IBAN (les coordonnées vivent dans la base chiffrée `contacts`).
- **Traçabilité (niveaux 2 et 3)** : tout fait opérationnel sur une personne doit renseigner `sources` (réunion ou décision) et `date`.
- **Champs de niveau 2** : `pole`, `sources`, `decisions`, `organisations`, `taches`.
- **Liens Markdown** : utiliser la syntaxe wikilink dans un bloc ou vers des fiches existantes du même niveau ou d'un niveau inférieur.
