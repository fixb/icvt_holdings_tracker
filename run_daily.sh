#!/bin/bash
# Lancé chaque jour de semaine à 7h15 par launchd (com.fixb.icvt-holdings).
# 1) récupère les holdings du jour + régénère index.html
# 2) commit des CSV bruts sur main
# 3) publie index.html sur la branche gh-pages (un seul commit, écrasé à chaque fois)
set -u
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
cd "$(dirname "$0")"
echo "=== $(date '+%F %T')"
/usr/bin/python3 icvt.py daily || exit 1

git add raw icvt.py report_template.html run_daily.sh README.md .gitignore
git diff --cached --quiet || git commit -q -m "Holdings ICVT $(date +%F)"
git push -q origin main || echo "push main échoué"

TMP=$(mktemp -d)
cp index.html "$TMP/" && touch "$TMP/.nojekyll"
(
  cd "$TMP" && git init -q -b gh-pages && git add -A &&
  git -c user.name="$(git -C "$OLDPWD" config user.name)" -c user.email="$(git -C "$OLDPWD" config user.email)" \
      commit -q -m "Rapport $(date +%F)" &&
  git -c credential.helper= -c credential.helper='!/opt/homebrew/bin/gh auth git-credential' \
      push -q -f "$(git -C "$OLDPWD" remote get-url origin)" gh-pages
) || echo "publication gh-pages échouée"
rm -rf "$TMP"
echo "OK"
