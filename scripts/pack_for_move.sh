#!/bin/zsh
# Everything needed to move this project to another Mac / account, in one folder:
#   repo.bundle     the whole git history, every branch (git clone repo.bundle …)
#   output.tar.gz   output/ — every run, report, photo, the dashboard, queue.txt, account_pace.json
#   env.secret      a copy of .env (model address and API key). Never commit it, never paste it into a chat.
#   PROMPT.md       paste it into a Claude Code session on the new side: it restores everything from this folder
#   MANIFEST.txt    commit, date, sizes and checksums
# Usage:  zsh scripts/pack_for_move.sh [destination]      (default ~/Desktop/fb-brand-reviews-move)
# Run it again right before moving: it replaces the folder with the latest state.
cd "${0:A:h}/.." || exit 1
DEST="${1:-$HOME/Desktop/fb-brand-reviews-move}"

if [ -n "$(git status --porcelain)" ]; then
  echo "Има непубликувани промени в кода — първо commit (иначе няма да влязат в repo.bundle):"
  git status --short
  exit 1
fi

rm -rf "$DEST.tmp" && mkdir -p "$DEST.tmp" || exit 1
echo "1/4 git история → repo.bundle"
git bundle create "$DEST.tmp/repo.bundle" --all || exit 1
git bundle verify -q "$DEST.tmp/repo.bundle" || exit 1

echo "2/4 данни → output.tar.gz (няколко минути)"
if pgrep -f "scripts/queue.sh" >/dev/null; then
  echo "    внимание: опашката работи — архивът е моментна снимка; текущият бранд ще е недовършен"
fi
COPYFILE_DISABLE=1 tar -czf "$DEST.tmp/output.tar.gz" --exclude "output/runs/*.pid" --exclude "output/QUEUE_STOP" output || exit 1

echo "3/4 .env → env.secret"
[ -f .env ] && cp .env "$DEST.tmp/env.secret" && chmod 600 "$DEST.tmp/env.secret"

echo "4/4 PROMPT.md и MANIFEST.txt"
cp docs/MOVE_PROMPT.md "$DEST.tmp/PROMPT.md"
{
  echo "Пакетиран: $(date '+%Y-%m-%d %H:%M %Z')"
  echo "Commit:    $(git rev-parse HEAD)  $(git log -1 --format=%s)"
  echo "Клонове:   $(git for-each-ref --format='%(refname:short)' refs/heads | tr '\n' ' ')"
  echo "Брандове в отчетите: $(ls -d output/*/*_2*/ 2>/dev/null | wc -l | tr -d ' ') пускания"
  echo "Опашката работеше: $(pgrep -f scripts/queue.sh >/dev/null && echo да || echo не)"
  echo
  (cd "$DEST.tmp" && ls -lh repo.bundle output.tar.gz env.secret 2>/dev/null | awk '{print $5"\t"$9}')
  echo
  (cd "$DEST.tmp" && shasum -a 256 repo.bundle output.tar.gz)
} > "$DEST.tmp/MANIFEST.txt"

rm -rf "$DEST" && mv "$DEST.tmp" "$DEST"
echo "Готово: $DEST"
cat "$DEST/MANIFEST.txt"
