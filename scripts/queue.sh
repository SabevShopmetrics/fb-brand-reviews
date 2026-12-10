#!/bin/zsh
# Run brands one after another, unattended. One brand per line in the queue file (default output/queue.txt);
# finished lines get "# done <time>" in front. Safe by design:
#   - waits while another run is going (never two at once)
#   - a brand left unfinished (posts / comments left) is run again, at most 3 times in a row
#   - the account pace (output/account_pace.json: daily / hourly limit, work hours, breaks, back-off after a
#     throttle) says wait -> sleeps until it allows page loads again and continues the same brand
#   - a Facebook restriction -> 72 h of rest, then the warm-up again (the queue waits, it does not end)
#   - Facebook asks for a login / security check -> no page loads (never gets around it); the queue does NOT end:
#     it checks every 10 min and goes on by itself once someone has logged in again (24 h of rest, then warm-up)
#   - a line "FRESH <brand>" starts a brand-new run (e.g. a brand that only has an old lite test), then finishes it
#   - OpenWork closed, Facebook logged out, or the model server down -> waits and checks again every 10 min
#     (scripts/queue_ready.py), never burns through the brands with failed or lite runs
# Start:  nohup zsh scripts/queue.sh > output/runs/queue.log 2>&1 &      Stop: touch output/QUEUE_STOP
cd "$(dirname "$0")/.." || exit 1
# the dashboard at http://127.0.0.1:8800/ comes up with the queue (scripts/serve.sh restarts it if it ever stops)
pgrep -f "scripts/serve.sh" >/dev/null || (nohup zsh scripts/serve.sh >/dev/null 2>&1 &)
Q="${1:-output/queue.txt}"
say() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }
busy() { [ -f output/runs/current.pid ] && kill -0 "$(cat output/runs/current.pid)" 2>/dev/null; }
# sleep in steps, so QUEUE_STOP still works during a long pause
nap() { local left=$1; while [ "$left" -gt 0 ]; do s=$(( left > 30 ? 30 : left )); sleep "$s"; left=$((left - s)); [ -f output/QUEUE_STOP ] && { say "QUEUE_STOP — спирам опашката"; rm -f output/QUEUE_STOP; exit 0; }; done; }
# the account-wide pace: wait while it says so; stop for good while the account is on hold
wait_pace() {
  local w
  w=$(.venv/bin/python -m fbreviews pace wait 2>/dev/null); [ -z "$w" ] && w=0
  [ "$w" = "-1" ] && { wait_hold; w=$(.venv/bin/python -m fbreviews pace wait 2>/dev/null); [ -z "$w" ] && w=0; }
  if [ "$w" -gt 0 ]; then
    say "⏸ темпо на акаунта: $(.venv/bin/python -m fbreviews pace 2>/dev/null) — чакам ${w}s"
    nap "$w"
  fi
}
# the account on hold (a login / check): wait for a person, never end the queue
wait_hold() {
  say "⛔ акаунтът е задържан след сигнал от Facebook — нищо не се отваря; чакам някой да влезе / провери акаунта в OpenWork (проверявам на 10 мин)"
  while true; do
    nap 600
    .venv/bin/python -m fbreviews pace auto >/dev/null 2>&1
    [ "$(.venv/bin/python -m fbreviews pace wait 2>/dev/null)" != "-1" ] && { say "▶ акаунтът е наред отново: $(.venv/bin/python -m fbreviews pace 2>/dev/null)"; return; }
  done
}
wait_free() { while busy; do sleep 30; [ -f output/QUEUE_STOP ] && { say "QUEUE_STOP — спирам опашката"; exit 0; }; done; }
# OpenWork's browser up, Facebook logged in, the model answering — otherwise wait (said once per new reason)
wait_ready() {
  local last=""
  while true; do
    r=$(.venv/bin/python scripts/queue_ready.py 2>/dev/null); [ -z "$r" ] && r="error"
    [ "$r" = "ok" ] && { [ -n "$last" ] && say "▶ всичко е готово отново — продължавам"; return; }
    case "$r" in
      no_browser) why="браузърът на OpenWork не е отворен / няма таб" ;;
      logged_out) why="Facebook не е логнат в OpenWork — логни се там" ;;
      no_model)   why="моделът не отговаря" ;;
      *)          why="проверката не мина ($r)" ;;
    esac
    [ "$r" != "$last" ] && say "⏳ чакам: $why — проверявам пак на всеки 10 мин"
    last=$r
    for i in $(seq 20); do sleep 30; [ -f output/QUEUE_STOP ] && { say "QUEUE_STOP — спирам опашката"; rm -f output/QUEUE_STOP; exit 0; }; done
  done
}

# lines a run prints only when it saved new data (a location, a Page's posts, the comments of a post)
PROGRESS="Коментари: пост [0-9]+/|✓ Записах|✓ Постове на"
say "опашка: $Q"
while true; do
  [ -f output/QUEUE_STOP ] && { say "QUEUE_STOP — спирам опашката"; rm -f output/QUEUE_STOP; exit 0; }
  line=$(grep -v '^\s*#' "$Q" | grep -v '^\s*$' | head -1)
  [ -z "$line" ] && { say "опашката е празна — край"; exit 0; }
  brand="${line#FRESH }"; fresh_run=""; [ "$brand" != "$line" ] && fresh_run=1
  tries=0; bad=0; progressed=0
  wait_free
  # a brand finished in the last 3 days (nothing left to collect) is not run again
  fresh=$(.venv/bin/python - "$brand" <<'PY'
import sys, time
from pathlib import Path
from fbreviews.fburl import slug
from fbreviews.layout import find_runs
from fbreviews.pipeline import unfinished_run
b = sys.argv[1]
runs = [d / "report.json" for d in find_runs(Path("output"), f"{slug(b)}_*") if (d / "report.json").exists()]
print("yes" if runs and time.time() - runs[0].stat().st_mtime < 3 * 86400 and not unfinished_run(Path("output"), b) else "")
PY
)
  if [ "$fresh" = "yes" ] && [ -z "$fresh_run" ]; then
    say "• $brand вече е готов (последните 3 дни) — пропускам"
  else
  while true; do
    wait_free
    wait_pace
    wait_ready
    tries=$((tries + 1))
    say "▶ $brand (опит $tries)"
    if [ -n "$fresh_run" ] && [ $tries -eq 1 ]; then out=$(FRESH=1 scripts/run_bg.sh "$brand"); else out=$(scripts/run_bg.sh "$brand"); fi
    say "  $out"
    sleep 5
    wait_free
    log=$(cat output/runs/current.log)
    if grep -qE "Спрях заради Facebook|login_required|blocked at|⛔" "$log"; then
      say "⛔ Facebook поиска вход/проверка при $brand — спирам отварянето и чакам (не я заобикалям)"
      # make sure the account is on hold (a stop seen outside the helpers), so the next start cannot hit it again
      [ "$(.venv/bin/python -m fbreviews pace wait 2>/dev/null)" = "-1" ] || .venv/bin/python -m fbreviews pace hold login >/dev/null 2>&1
      wait_pace   # on hold: waits for someone to log in again, then the rest and the warm-up
      tries=0
      continue
    fi
    # the run could not even start (model / OpenWork gone), lost OpenWork's browser midway, or fell back to lite
    # (logged out): not a real try — wait_ready waits for the browser, then run_bg.sh resumes the unfinished run
    if grep -qE "✗ моделът не отговаря|BridgeError|минавам автоматично на лек режим|✗ браузърът на OpenWork изчезна" "$log"; then
      bad=$((bad + 1))
      if [ $bad -le 6 ]; then  # at most 6 such restarts per brand, so a wrong check can never loop for ever
        say "  $brand не тръгна както трябва (модел / браузър / вход) — изчаквам и пускам пак"
        tries=$((tries - 1))
        sleep 60
        continue
      fi
    fi
    # only the run's own end line: short pauses inside a run ("… спирам рунда") are waited out by the run itself
    if grep -qE "Дневният лимит.*(спирам за днес|не започвам)" "$log"; then
      say "⏸ темпото на акаунта спря $brand — изчаквам и продължавам същия бранд"
      wait_pace
      tries=0
      continue
    fi
    .venv/bin/python -m fbreviews dashboard >/dev/null 2>&1
    left=$(.venv/bin/python -m fbreviews resume-target "$brand" 2>/dev/null)
    # a big brand needs many runs (e.g. Kaufland: comments under 600+ posts): a run that read something is not a
    # failed try, only runs that read nothing count toward the 3 (with a high cap, so it can never loop for ever)
    if [ -n "$left" ] && grep -qE "$PROGRESS" "$log" && [ $progressed -lt 40 ]; then
      progressed=$((progressed + 1))
      say "  $brand не е довършен ($left), но напредна — продължавам"
      tries=0
      continue
    fi
    if [ -n "$left" ] && [ $tries -lt 3 ]; then
      say "  $brand не е довършен ($left) — пускам пак"
      continue
    fi
    break
  done
  fi
  # mark the first pending line with this brand as done
  python3 - "$Q" "$brand" "$line" <<'PY'
import sys, datetime
path, brand, line = sys.argv[1], sys.argv[2], sys.argv[3]
lines = open(path, encoding="utf-8").read().splitlines()
for i, l in enumerate(lines):
    if l.strip() == line.strip():
        lines[i] = f"# done {datetime.datetime.now():%Y-%m-%d %H:%M} {brand}"
        break
open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")
PY
  say "✓ $brand — готово; табло: output/index.html"
done
