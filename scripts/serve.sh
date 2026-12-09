#!/bin/zsh
# The dashboard over http://127.0.0.1:8800/ (this Mac only). Restarts the server whenever it stops.
# Start detached:  nohup zsh scripts/serve.sh >/dev/null 2>&1 &      Stop:  pkill -f scripts/serve.sh; pkill -f "http.server 8800"
cd "${0:A:h}/.." || exit 1
while true; do
  .venv/bin/python -m http.server 8800 --bind 127.0.0.1 --directory output >> output/runs/serve.log 2>&1
  sleep 2
done
