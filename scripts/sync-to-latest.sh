#!/usr/bin/env bash
# Bring the app checkout up to the newest Job Bot code before the server starts.
# macOS/Linux port of sync-to-latest.ps1 - keep the two in sync if you change one.
#
# Rules, in order:
#   1. Never touch a dirty working tree - somebody is mid-edit, run what's there.
#   2. Fetch origin, but keep working offline if that fails.
#   3. Target the newer of local 'main' and 'origin/main' (whichever is a
#      descendant). If they've diverged, don't guess - leave it alone and say so.
#   4. Never move BACKWARD: only fast-forward to a descendant of the current HEAD.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if ! command -v git >/dev/null 2>&1; then
    echo "  [!] git not found on PATH - not updating."
    exit 0
fi

# --- 1. Dirty tree: run as-is -----------------------------------------------
dirty="$(git status --porcelain --untracked-files=no)"
if [[ -n "$dirty" ]]; then
    echo "  [!] Uncommitted changes here - running them as-is, not updating:"
    echo "$dirty" | head -5 | sed 's/^/      /'
    extra=$(( $(echo "$dirty" | wc -l) - 5 ))
    if (( extra > 0 )); then echo "      ...and $extra more"; fi
    exit 0
fi

# --- 2. Fetch (offline is fine) ---------------------------------------------
git fetch --quiet origin main >/dev/null 2>&1 || true

# --- 3. Pick the newer of local main / origin-main ---------------------------
local_ref="$(git rev-parse --verify -q main 2>/dev/null || true)"
remote_ref="$(git rev-parse --verify -q origin/main 2>/dev/null || true)"

if [[ -z "$local_ref" && -z "$remote_ref" ]]; then
    echo "  [!] No 'main' branch found - not updating."
    exit 0
fi

if [[ -z "$remote_ref" ]]; then
    target="$local_ref"
elif [[ -z "$local_ref" ]]; then
    target="$remote_ref"
else
    local_behind=0
    remote_behind=0
    git merge-base --is-ancestor "$local_ref" "$remote_ref" 2>/dev/null && local_behind=1 || true
    git merge-base --is-ancestor "$remote_ref" "$local_ref" 2>/dev/null && remote_behind=1 || true

    if (( local_behind )); then
        target="$remote_ref"
    elif (( remote_behind )); then
        target="$local_ref"
    else
        echo "  [!] local 'main' and 'origin/main' have diverged - not updating."
        echo "      Reconcile them by hand, then relaunch."
        exit 0
    fi
fi

# --- 4. Fast-forward only ----------------------------------------------------
head="$(git rev-parse HEAD)"
if [[ "$head" == "$target" ]]; then
    echo "  Already on the latest code."
    exit 0
fi

if ! git merge-base --is-ancestor "$head" "$target" 2>/dev/null; then
    echo "  [!] Newest branch is not ahead of what's checked out - not moving backward."
    exit 0
fi

short="$(git rev-parse --short "$target")"
subject="$(git log -1 --format=%s "$target")"
echo "  Updating to $short - $subject"
git checkout --detach "$target" --quiet
