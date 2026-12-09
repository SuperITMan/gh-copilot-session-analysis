# Rapport d'usage GitHub Copilot

Skill Copilot (`copilot-session-report/`) qui mesure les sessions Copilot CLI et VS Code : temps humain actif, coût en AI credits, réalisations. Il produit une synthèse HTML mensuelle pour le top management. Répondre en français.

## Décisions validées par l'utilisateur
- But : justifier le budget Copilot. Périmètre : ses propres sessions uniquement.
- Le script Python calcule tous les chiffres ; Copilot ne rédige que les textes.
- Temps humain = intervalle entre la fin d'une réponse et le prompt suivant, plafonné à 10 min, plus les réponses aux demandes de l'agent. Pas de double comptage entre sessions parallèles. Temps de l'agent à part.
- Coût = AI credits seulement (1 crédit = 0,01 $). Coût inconnu : « non disponible », jamais 0.
- Preuves : commits, PR et statut déclaré (abouti, partiel, abandonné). Gain estimé = déclaration de l'utilisateur, présenté comme hypothèse.
- Contenu relu par Copilot : version filtrée (prompts, fichiers, commandes), secrets masqués, sans sorties d'outils.
- Poste de travail cible : Windows, Python 3.9+, aucune dépendance.

## État
- Calculs et rendu vérifiés sur des journaux simulés. JAMAIS testé sur de vrais journaux.
- Sources lues : `~/.copilot/session-state/*/events.jsonl` et `<VS Code User>/workspaceStorage/*/chatSessions/*.jsonl`. Formats internes, susceptibles de changer.
- VS Code et VS Code Insiders seulement : VSCodium n'est pas pris en charge.

## Prochaine étape
Lancer `list` sur de vrais journaux, relever les coûts « non disponible » et les sessions manquantes, adapter la lecture, puis comparer le total d'un mois au rapport d'usage GitHub. Les journaux contiennent des prompts de travail : inspecter les noms de champs, pas les contenus, et ne jamais les modifier.

## Commandes (`py` ou `python` sous Windows, `python3` sur Mac)
- Tests : `python3 tests/fabrique.py` puis `python3 tests/verifie.py`
- Sessions : `python3 copilot-session-report/scripts/copilot_report.py list --mois 2026-11`
