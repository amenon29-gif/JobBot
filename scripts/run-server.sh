#!/usr/bin/env bash
# Runs from the repo this script lives in - no hardcoded path.
# macOS/Linux port of run-server.cmd.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo ""
echo "  === Job Bot backend ==="
echo "  Dashboard: http://localhost:8000"
echo "  Press Ctrl+C to stop."
echo ""

# ---- Update to the newest code (fast-forward only; see the script) --------
bash scripts/sync-to-latest.sh

# ---- Pick a venv Python if one exists --------------------------------------
PYTHON="python3"
if [[ -x "$ROOT/.venv/bin/python" ]]; then
    PYTHON="$ROOT/.venv/bin/python"
fi

# ---- Rebuild the web UI only when the code has changed ---------------------
SHA="$(git rev-parse HEAD)"
BUILT=""
if [[ -f "data/.built-sha" ]]; then
    BUILT="$(cat data/.built-sha)"
fi

if [[ "$BUILT" != "$SHA" ]]; then
    if [[ ! -d "web/node_modules" ]]; then
        echo "  Installing web dependencies (first time, may take a minute)..."
        (cd web && npm install)
    fi
    echo "  Building the dashboard UI..."
    if (cd web && npm run build); then
        echo "$SHA" > data/.built-sha
    else
        echo ""
        echo "  [!] The UI build failed - starting with the previously built version."
        echo ""
    fi
fi

"$PYTHON" -m uvicorn job_bot.api:app --port 8000

echo ""
echo "  Job Bot backend stopped."
read -r -p "Press Enter to close..." _ || true
