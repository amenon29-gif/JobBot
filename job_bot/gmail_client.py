"""Gmail fetcher: pulls recent job-related threads via the Gmail API and feeds
them to the existing ``gmail_sync`` transform.

Split into two layers so the interesting part stays offline-testable:

* **Transform boundary** (pure, no network): ``thread_to_record`` maps one raw
  Gmail API thread (``users.threads.get`` with ``format="full"``) to the
  thread shape ``gmail_sync.normalize_thread`` expects — headers flattened,
  text/plain bodies base64url-decoded, SENT label preserved so outbound
  messages are recognized.
* **I/O layer**: ``fetch_recent_threads`` (list + get against the API) and
  ``run_sync`` (fetch → ``gmail_sync.sync_threads`` → persist a status file
  the dashboard's sync indicator reads).

Auth comes from the refresh token ``google_auth`` stored at login; google-auth
refreshes the access token transparently.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from datetime import datetime, timezone

from . import config, google_auth

# Recruiting-flavored Gmail query. Deliberately broad — gmail_sync's noise
# filter + drop_other do the real filtering — but keyword-scoped so a sync
# doesn't page through the whole inbox every 15 minutes.
DEFAULT_QUERY = (
    "-in:chat -in:spam -in:trash "
    "(interview OR application OR recruiter OR offer OR assessment OR "
    'applying OR candidacy OR hirevue OR "talent acquisition" OR '
    '"phone screen" OR "moving forward" OR position)'
)
SYNC_QUERY = os.getenv("GMAIL_SYNC_QUERY", DEFAULT_QUERY)
SYNC_DAYS = int(os.getenv("GMAIL_SYNC_DAYS", "7"))
SYNC_MAX_THREADS = int(os.getenv("GMAIL_SYNC_MAX_THREADS", "50"))
CATCH_UP_MAX_THREADS = int(os.getenv("GMAIL_CATCH_UP_MAX_THREADS", "2000"))

STATUS_PATH = config.OUTPUT_DIR / "gmail_sync_status.json"

# Gmail meters quota per user per minute, and this project's ceiling is low:
# a back-to-back catch-up tripped it after ~60 threads (2026-10). Pace the gets
# to about one a second, and when the limit still hits, wait out the minute
# and resume rather than failing the whole sync.
_GET_SPACING_S = 1.0
_RATE_LIMIT_WAIT_S = 65
_RATE_LIMIT_TRIES = 5


def _is_rate_limited(exc: Exception) -> bool:
    status = getattr(getattr(exc, "resp", None), "status", None)
    return status in (403, 429) and "ateLimitExceeded" in str(exc)


def _execute(request, *, sleep=time.sleep):
    """``request.execute()`` that waits out per-minute quota exhaustion."""
    for attempt in range(_RATE_LIMIT_TRIES):
        try:
            return request.execute(num_retries=2)
        except Exception as exc:
            if not _is_rate_limited(exc) or attempt == _RATE_LIMIT_TRIES - 1:
                raise
            sleep(_RATE_LIMIT_WAIT_S)


# One sync at a time: the 15-minute job and POST /api/sync-now share this.
_sync_lock = threading.Lock()


# --- Transform boundary (pure — tested offline in tests/test_gmail_client.py) --

def _b64url_decode(data: str) -> str:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode(
            "utf-8", errors="replace")
    except Exception:
        return ""


def _headers(payload: dict) -> dict[str, str]:
    """Flatten payload headers to a lowercase-keyed dict (first value wins)."""
    out: dict[str, str] = {}
    for h in payload.get("headers") or []:
        name = str(h.get("name", "")).lower()
        if name and name not in out:
            out[name] = str(h.get("value", ""))
    return out


def _strip_html(html: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _plain_body(payload: dict) -> str:
    """Best text body in the MIME tree: prefer text/plain, fall back to
    stripped text/html. Walks nested multipart/* parts depth-first."""
    plain: list[str] = []
    html: list[str] = []

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data:
            if mime == "text/plain":
                plain.append(_b64url_decode(data))
            elif mime == "text/html":
                html.append(_b64url_decode(data))
        for sub in part.get("parts") or []:
            walk(sub)

    walk(payload)
    if plain:
        return "\n".join(plain).strip()
    if html:
        return _strip_html("\n".join(html))
    return ""


def message_to_record(msg: dict) -> dict:
    """One Gmail API message → the flat shape gmail_sync reads per message."""
    payload = msg.get("payload") or {}
    h = _headers(payload)
    return {
        "id": msg.get("id", ""),
        "from": h.get("from", ""),
        "subject": h.get("subject", ""),
        "date": h.get("date", ""),
        "plaintextBody": _plain_body(payload),
        "snippet": msg.get("snippet", ""),
        "labelIds": msg.get("labelIds") or [],
        "toRecipients": [h["to"]] if h.get("to") else [],
        "ccRecipients": [h["cc"]] if h.get("cc") else [],
    }


def thread_to_record(thread: dict) -> dict:
    """One Gmail API thread → the record gmail_sync.normalize_thread expects."""
    msgs = [message_to_record(m) for m in thread.get("messages") or []]
    first = msgs[0] if msgs else {}
    return {
        "id": thread.get("id", ""),
        "subject": first.get("subject", ""),
        "snippet": thread.get("snippet") or first.get("snippet", ""),
        "messages": msgs,
    }


# --- Gmail API I/O ---------------------------------------------------------------

def _credentials():
    from google.oauth2.credentials import Credentials

    rec = google_auth.token_record()
    if not rec:
        raise RuntimeError("not logged in — no Google refresh token stored")
    if not google_auth.has_gmail_scope(rec):
        raise RuntimeError(
            "Gmail access was not granted at the last Google login. Sign in "
            "again at /auth/login and tick \"View your email messages and "
            "settings\" on the consent screen.")
    return Credentials.from_authorized_user_info(rec)


def _service():
    from googleapiclient.discovery import build

    # cache_discovery=False: the file cache needs oauth2client and just warns.
    return build("gmail", "v1", credentials=_credentials(), cache_discovery=False)


def iter_recent_threads(days: int = SYNC_DAYS,
                        max_threads: int = SYNC_MAX_THREADS,
                        query: str = SYNC_QUERY):
    """Yield recent job-related threads, newest first, mapped for gmail_sync."""
    svc = _service()
    q = f"newer_than:{days}d {query}".strip()
    refs: list[dict] = []
    page_token = None
    while len(refs) < max_threads:
        resp = _execute(svc.users().threads().list(
            userId="me", q=q, maxResults=min(max_threads - len(refs), 100),
            pageToken=page_token,
        ))
        refs.extend(resp.get("threads") or [])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    for ref in refs[:max_threads]:
        raw = _execute(svc.users().threads().get(
            userId="me", id=ref["id"], format="full"))
        yield thread_to_record(raw)
        time.sleep(_GET_SPACING_S)


def fetch_recent_threads(days: int = SYNC_DAYS,
                         max_threads: int = SYNC_MAX_THREADS,
                         query: str = SYNC_QUERY) -> list[dict]:
    """Recent job-related threads, already mapped for gmail_sync."""
    return list(iter_recent_threads(days, max_threads, query))


# --- Sync orchestration + status -------------------------------------------------

def load_status() -> dict:
    if not STATUS_PATH.exists():
        return {"last_sync": None, "last_result": None, "last_error": None}
    try:
        return json.loads(STATUS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"last_sync": None, "last_result": None, "last_error": None}


def _write_status(status: dict) -> None:
    config.ensure_dirs()
    STATUS_PATH.write_text(json.dumps(status, indent=2), encoding="utf-8")


def sync_running() -> bool:
    return _sync_lock.locked()


def catch_up_days(last_sync: str | None, floor: int = SYNC_DAYS,
                  now: datetime | None = None) -> int:
    """Look-back window that covers everything since the last good sync.

    A fixed window silently loses mail whenever sync is down longer than it
    (laptop off, expired grant). Widen to the gap plus a day of overlap;
    dedupe in gmail_sync makes the re-scanned overlap free.
    """
    if not last_sync:
        return floor
    try:
        last = datetime.fromisoformat(last_sync)
    except ValueError:
        return floor
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    gap = ((now or datetime.now(timezone.utc)) - last).days + 2
    return max(floor, gap)


def run_sync(days: int | None = None, max_threads: int | None = None) -> dict:
    """Fetch → classify/dedupe/persist (gmail_sync) → record status.

    Returns the status dict. Never raises: an error lands in ``last_error`` so
    the scheduler survives and the dashboard can surface it. If a sync is
    already in flight, returns the current status untouched.
    """
    from .gmail_sync import sync_threads

    if not _sync_lock.acquire(blocking=False):
        return load_status()
    try:
        threads: list[dict] = []
        try:
            if days is None:
                days = catch_up_days(load_status().get("last_sync"))
            if max_threads is None:
                # A catch-up must not be truncated: threads come newest first,
                # so a cap would drop the oldest mail of the outage for good.
                max_threads = (SYNC_MAX_THREADS if days <= SYNC_DAYS
                               else CATCH_UP_MAX_THREADS)
            threads.extend(iter_recent_threads(days=days, max_threads=max_threads))
            summary = sync_threads(threads)
            status = {
                "last_sync": datetime.now(timezone.utc).isoformat(),
                "last_result": {k: summary[k] for k in
                                ("scanned", "new", "skipped", "noise", "dropped",
                                 "by_category")},
                "last_error": None,
            }
        except Exception as exc:
            status = load_status()
            status["last_error"] = f"{type(exc).__name__}: {exc}"
            if google_auth.is_invalid_grant(exc):
                google_auth.mark_revoked()
                status["last_error"] = (
                    "Google expired or revoked the saved Gmail sign-in. Sign in "
                    "again and tick \"View your email messages and settings\". "
                    "If this recurs about weekly, the Google Cloud OAuth app is "
                    "in Testing mode (7-day refresh tokens): publish it to "
                    "Production on the OAuth consent screen page.")
            status["last_error_at"] = datetime.now(timezone.utc).isoformat()
            # Keep what was fetched before the failure (dedupe makes the next
            # run's re-scan free) but leave last_sync alone, so that run
            # covers the same window again instead of skipping past the gap.
            if threads:
                try:
                    sync_threads(threads)
                    status["partial"] = len(threads)
                except Exception:
                    pass
        _write_status(status)
        return status
    finally:
        _sync_lock.release()


def run_sync_if_logged_in() -> None:
    """Scheduler entry point: no-op until the user has logged in once."""
    if google_auth.token_record():
        run_sync()


if __name__ == "__main__":  # manual one-shot: python -m job_bot.gmail_client
    from .gmail_sync import format_report, sync_threads

    t0 = time.time()
    threads = fetch_recent_threads()
    print(format_report(sync_threads(threads)))
    print(f"({time.time() - t0:.1f}s)")
