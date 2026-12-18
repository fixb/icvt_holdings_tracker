# Suivi des holdings ICVT (iShares Convertible Bond ETF)

Rapport en ligne : https://fixb.github.io/icvt_holdings_tracker/

- `icvt.py` : télécharge le fichier de holdings iShares, l'ajoute à une base SQLite (`icvt.db`, non versionnée) et génère `index.html`.
- `raw/` : les CSV bruts quotidiens (la base peut être reconstruite à partir d'eux).
- `run_daily.sh` : lancé chaque jour de semaine à 7h15 par launchd ; commit des CSV et publication du rapport sur la branche `gh-pages`.

Prix = valeur de marché / nominal × 100 (prix implicite, % du pair).

Données : © BlackRock / iShares.
