#!/usr/bin/env bash
# Double-click entry point for macOS (Finder runs .command files in Terminal).
# Mac equivalent of start-job-bot.cmd. There's no Orca on macOS, so this opens
# two plain Terminal.app tabs instead: one running the backend, one running
# the Career Coach.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

echo ""
echo "  Starting Job Bot..."
echo ""

# ---- Start the backend in its own Terminal tab, unless one's already up ----
if curl -fsS -o /dev/null -m 2 "http://127.0.0.1:8000/api/health" 2>/dev/null; then
    echo "  Backend is already running on http://localhost:8000."
else
    osascript <<EOF
tell application "Terminal"
    activate
    do script "cd $(printf '%q' "$ROOT") && bash scripts/run-server.sh"
    set custom title of front window to "Job Bot Server"
end tell
EOF
fi

# ---- Open the Career Coach in a second Terminal tab ------------------------
osascript <<EOF
tell application "Terminal"
    activate
    do script "cd $(printf '%q' "$ROOT") && bash scripts/career-coach.sh"
    set custom title of front window to "Career Coach"
end tell
EOF

# ---- Open the dashboard once the backend answers ---------------------------
(
    for _ in $(seq 1 180); do
        if curl -fsS -o /dev/null -m 2 "http://127.0.0.1:8000/api/health" 2>/dev/null; then
            open "http://localhost:8000"
            break
        fi
        sleep 0.5
    done
) &

exit 0
