#!/bin/bash
# Run every weekday at 7:15, with a 13:00 catch-up run, by launchd (com.fixb.icvt-holdings).
# 0) pull the raw files pushed by the cloud backup job (GCVU) and load them (sync)
# 1) ICVT: fill any missed days of the last 10; all funds: fetch today's holdings + regenerate
#    the reports (index.html = ICVT, gcvu.html = GCVU, compare.html = ICVT vs GCVU)
# 2) commit the raw CSVs to main
# 3) publish the reports to the gh-pages branch (single commit, overwritten each time)
set -u
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
cd "$(dirname "$0")"
echo "=== $(date '+%F %T')"
# raw files pushed by the cloud backup job (GCVU days this Mac missed), then into the databases
git pull -q --rebase --autostash origin main || echo "pull failed"
/usr/bin/python3 icvt.py sync
/usr/bin/python3 icvt.py backfill --days 10 | grep -v "skipped"
/usr/bin/python3 icvt.py daily || [ -f index.html ] || exit 1

git add raw icvt.py report_template.html compare_template.html run_daily.sh README.md .gitignore
git diff --cached --quiet || git commit -q -m "ICVT holdings $(date +%F)"
git push -q origin main || echo "push to main failed"

TMP=$(mktemp -d)
cp index.html gcvu.html compare.html "$TMP/" 2>/dev/null; [ -f "$TMP/index.html" ] && touch "$TMP/.nojekyll"
(
  cd "$TMP" && git init -q -b gh-pages && git add -A &&
  git -c user.name="$(git -C "$OLDPWD" config user.name)" -c user.email="$(git -C "$OLDPWD" config user.email)" \
      commit -q -m "Report $(date +%F)" &&
  git -c credential.helper= -c credential.helper='!/opt/homebrew/bin/gh auth git-credential' \
      push -q -f "$(git -C "$OLDPWD" remote get-url origin)" gh-pages
) || echo "gh-pages publish failed"
rm -rf "$TMP"
echo "OK"
