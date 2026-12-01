#!/bin/zsh
# Start a scrape in the background and return at once (for OpenWork's agent, whose commands have a time limit).
#   scripts/run_bg.sh "Zara" [max_locations=0] [max_reviews=0] [auto|lite-hidden] [country|all] [noposts|all] ["hint"]
#   (0 = all; "hint" = the user's own extra instructions, e.g. "official Page: facebook.com/x; only mall stores")
#   The mode is automatic: logged in to Facebook in OpenWork -> full mode; logged out -> lite. Country default: the whole world.
#   lite        = only public Page data (% recommend, number of reviews, address, phone), in OpenWork's visible browser
#   lite-hidden = the same in a hidden fresh browser with no Facebook account (OpenWork not needed)
#   scripts/run_bg.sh --resume            # continue the latest run
# Progress: scripts/status.sh   Stop: scripts/stop.sh
cd "$(dirname "$0")/.." || exit 1
mkdir -p output/runs
if [ -f output/runs/current.pid ] && kill -0 "$(cat output/runs/current.pid)" 2>/dev/null; then
  echo "ALREADY_RUNNING pid=$(cat output/runs/current.pid) log=$(cat output/runs/current.log)"; exit 0
fi
if [ ! -f .env ]; then
  cp .env.example .env
  echo "NEEDS_ENV: fill LLM_BASE_URL, LLM_API_KEY, LLM_MODEL in $(pwd)/.env, then run again"; exit 2
fi
ts=$(date +%Y%m%d-%H%M%S)
log="$(pwd)/output/runs/$ts.log"
if [ "$1" = "--resume" ]; then
  # either layout: output/<country>/<brand>_<ts>/ or the older output/<brand>_<ts>/
  last=$(ls -1td output/*_*/(N) output/*/*_*/(N) 2>/dev/null | grep -v '/runs/' | grep -E '_[0-9]{8}-[0-9]{6}/$' | head -1)
  [ -n "$last" ] || { echo "NOTHING_TO_RESUME"; exit 3; }
  args=(scrape --resume "$last")
else
  [ -n "$1" ] || { echo 'USAGE: scripts/run_bg.sh "<brand>" [max_locations] [max_reviews] [lite|lite-hidden]'; exit 4; }
  args=(scrape "$1" --max-locations "${2:-0}" --max-reviews "${3:-0}")
  # one message does everything: an unfinished recent run of this brand is finished instead of starting over
  # (FRESH=1 = always start a new run, e.g. "обнови" / "пусни наново")
  if [ -z "${FRESH:-}" ] && [ "${2:-0}${3:-0}" = "00" ] && [ "${5:-all}" = "all" ] && [ "${6:-all}" = "all" ] && [ -z "${7:-}" ]; then
    target=$(.venv/bin/python -m fbreviews resume-target "$1" 2>/dev/null)
    [ -n "$target" ] && { args=(scrape --resume "$target"); echo "RESUMING $target (unfinished run of this brand)"; }
  fi
  if [ "${args[2]}" != "--resume" ] && [ "${args[1]}" != "--resume" ]; then
  case "$4" in
    lite|--lite) args+=(--lite) ;;
    lite-hidden|hidden) args+=(--lite --hidden) ;;
  esac
  [ -n "$5" ] && [ "$5" != "all" ] && args+=(--country "$5")
  case "${6:-}" in noposts|--no-posts) args+=(--no-posts) ;; esac
  [ -n "${7:-}" ] && args+=(--hint "$7")   # free-form instructions from the user, passed to the agent as they are
  fi
fi
nohup zsh scripts/_job.sh "${args[@]}" > "$log" 2>&1 < /dev/null &
echo $! > output/runs/current.pid
echo "$log" > output/runs/current.log
echo "STARTED pid=$! log=$log"
