"""Offline tests for the Gmail API → gmail_sync transform boundary.

Feeds raw ``users.threads.get(format="full")``-shaped payloads through
``gmail_client.thread_to_record`` and on into the existing
``gmail_sync.normalize_thread``, asserting the two layers agree on shape:
header flattening, base64url body decoding, MIME-tree walking, SENT-label
handling, and date normalization. No network, no DB writes.

Run either way:
    python -m tests.test_gmail_client     # plain script, no pytest needed
    python -m pytest tests/               # if pytest is installed
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from job_bot.gmail_client import message_to_record, thread_to_record  # noqa: E402
from job_bot.gmail_sync import normalize_thread  # noqa: E402


def _b64(text: str) -> str:
    # Gmail uses unpadded base64url for body data.
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _msg(sender: str, subject: str, date: str, body: str, *,
         labels: list[str] | None = None, to: str = "john@example.com",
         html: bool = False, msg_id: str = "m1") -> dict:
    """A minimal but faithful Gmail API message with a nested MIME tree."""
    mime = "text/html" if html else "text/plain"
    return {
        "id": msg_id,
        "threadId": "t1",
        "labelIds": labels or ["INBOX"],
        "snippet": body[:60],
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "From", "value": sender},
                {"name": "To", "value": to},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": date},
            ],
            "body": {"size": 0},
            "parts": [
                {"mimeType": mime, "body": {"data": _b64(body)}},
            ],
        },
    }


def test_message_flattening():
    rec = message_to_record(_msg(
        "Deloitte Talent <talent@deloitte.com>", "Interview invitation",
        "Tue, 07 Jul 2026 14:03:22 -0400",
        "We would like to invite you to interview for the IT Risk role.",
    ))
    assert rec["from"] == "Deloitte Talent <talent@deloitte.com>"
    assert rec["subject"] == "Interview invitation"
    assert rec["plaintextBody"].startswith("We would like to invite you")
    assert rec["labelIds"] == ["INBOX"]
    assert rec["toRecipients"] == ["john@example.com"]
    print("ok: message flattening")


def test_nested_multipart_and_html_fallback():
    # Deeply nested tree with only an HTML part — should strip tags.
    msg = {
        "id": "m9", "labelIds": ["INBOX"], "snippet": "snip",
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [{"name": "From", "value": "a@b.com"},
                        {"name": "Subject", "value": "S"}],
            "parts": [{
                "mimeType": "multipart/alternative",
                "parts": [{
                    "mimeType": "text/html",
                    "body": {"data": _b64(
                        "<html><style>p{}</style><body><p>Hello <b>Ada</b>,"
                        "</p><p>next steps</p></body></html>")},
                }],
            }],
        },
    }
    rec = message_to_record(msg)
    assert "<" not in rec["plaintextBody"]
    assert "Hello Ada" in rec["plaintextBody"].replace("  ", " ")
    assert "next steps" in rec["plaintextBody"]
    print("ok: nested multipart + html fallback")


def test_thread_to_normalized_record():
    """Full boundary: API thread → thread_to_record → normalize_thread."""
    thread = {
        "id": "thread-abc123",
        "snippet": "We received your application",
        "messages": [_msg(
            "KPMG Careers <noreply@kpmgcareers.com>",
            "Thank you for applying to KPMG",
            "Mon, 06 Jul 2026 09:15:00 +0000",
            "Thank you for applying. Our recruiting team will review.",
        )],
    }
    email = normalize_thread(thread_to_record(thread))
    assert email["gmail_id"] == "thread-abc123"
    assert email["sender"] == "KPMG Careers <noreply@kpmgcareers.com>"
    assert email["subject"] == "Thank you for applying to KPMG"
    assert email["received_at"] == "2026-07-06"  # RFC 2822 → ISO date
    assert "review" in email["body"]
    print("ok: thread -> normalize_thread")


def test_outbound_reply_ignored_for_status():
    """A thread ending in the owner's SENT reply must classify off the recruiter's
    last inbound message, not the reply."""
    thread = {
        "id": "t-conv",
        "messages": [
            _msg("Recruiter <r@ey.com>", "EY phone screen",
                 "Wed, 01 Jul 2026 10:00:00 +0000",
                 "We'd like to schedule a phone screen with you.", msg_id="m1"),
            _msg("Ada Lovelace <ada@example.com>", "Re: EY phone screen",
                 "Wed, 01 Jul 2026 11:00:00 +0000",
                 "Sounds great, I'm available Thursday.",
                 labels=["SENT"], to="r@ey.com", msg_id="m2"),
        ],
    }
    email = normalize_thread(thread_to_record(thread))
    assert email["sender"] == "Recruiter <r@ey.com>"
    assert "phone screen" in email["body"]
    # Both parties still appear for company detection.
    assert "r@ey.com" in email["participants"]
    print("ok: outbound reply ignored for status")


def test_empty_and_missing_fields_are_safe():
    assert thread_to_record({}) == {"id": "", "subject": "", "snippet": "",
                                    "messages": []}
    rec = message_to_record({"id": "x", "payload": {}})
    assert rec["plaintextBody"] == "" and rec["subject"] == ""
    # Corrupt base64 must not raise.
    bad = {"id": "y", "payload": {"mimeType": "text/plain",
                                  "headers": [],
                                  "body": {"data": "!!!not-base64!!!"}}}
    assert message_to_record(bad)["plaintextBody"] == ""
    print("ok: defensive on empty/corrupt input")


if __name__ == "__main__":
    test_message_flattening()
    test_nested_multipart_and_html_fallback()
    test_thread_to_normalized_record()
    test_outbound_reply_ignored_for_status()
    test_empty_and_missing_fields_are_safe()
    print("\nall gmail_client transform tests passed")


def test_catch_up_window_covers_outage():
    from datetime import datetime, timezone
    from job_bot.gmail_client import catch_up_days

    now = datetime(2026, 10, 20, 18, tzinfo=timezone.utc)
    assert catch_up_days(None, floor=7, now=now) == 7
    assert catch_up_days("garbage", floor=7, now=now) == 7
    # Synced an hour ago: the normal window still applies.
    assert catch_up_days("2026-10-20T17:00:00+00:00", floor=7, now=now) == 7
    # Down since Oct 6: the window must reach back past it.
    assert catch_up_days("2026-10-06T20:43:47+00:00", floor=7, now=now) >= 15


def test_gmail_scope_detection():
    from job_bot.google_auth import GMAIL_SCOPE, has_gmail_scope

    assert has_gmail_scope({"scopes": ["openid", GMAIL_SCOPE]})
    assert not has_gmail_scope({"scopes": ["openid",
                                "https://www.googleapis.com/auth/userinfo.email"]})
    assert not has_gmail_scope({})


def test_execute_waits_out_rate_limit():
    from job_bot import gmail_client as g

    class Limited(Exception):
        resp = type("R", (), {"status": 403})()

        def __str__(self):
            return "Quota exceeded ... 'reason': 'rateLimitExceeded'"

    class Req:
        calls = 0

        def execute(self, num_retries=0):
            Req.calls += 1
            if Req.calls < 3:
                raise Limited()
            return {"ok": True}

    waits = []
    assert g._execute(Req(), sleep=waits.append) == {"ok": True}
    assert len(waits) == 2


def test_execute_reraises_other_errors():
    import pytest
    from job_bot import gmail_client as g

    class Req:
        def execute(self, num_retries=0):
            raise ValueError("boom")

    with pytest.raises(ValueError):
        g._execute(Req(), sleep=lambda s: None)


def test_revoked_grant_is_not_gmail_capable():
    from job_bot.google_auth import GMAIL_SCOPE, has_gmail_scope

    assert not has_gmail_scope({"scopes": [GMAIL_SCOPE], "revoked_at": 1.0})


def test_login_without_gmail_replaces_a_revoked_token(tmp_path, monkeypatch):
    """A dead Gmail token must not be kept over a fresh (non-Gmail) login."""
    import json
    from job_bot import google_auth as ga

    token = tmp_path / "google_token.json"
    monkeypatch.setattr(ga, "TOKEN_PATH", token)
    monkeypatch.setattr(ga.config, "ensure_dirs", lambda: None)

    class Resp:
        status_code = 200

        def json(self):
            return {"access_token": "new", "refresh_token": "r2",
                    "scope": "openid email"}

    monkeypatch.setattr(ga.requests, "post", lambda *a, **k: Resp())

    # Live Gmail token: the guard keeps it.
    token.write_text(json.dumps({"refresh_token": "r1",
                                 "scopes": [ga.GMAIL_SCOPE]}))
    ga.exchange_code("c")
    assert json.loads(token.read_text())["refresh_token"] == "r1"

    # Revoked Gmail token: the new login wins, and sync will explain.
    ga.mark_revoked()
    ga.exchange_code("c")
    assert json.loads(token.read_text())["refresh_token"] == "r2"


def test_invalid_grant_marks_token_revoked(tmp_path, monkeypatch):
    import json
    from job_bot import gmail_client as g, google_auth as ga

    token = tmp_path / "google_token.json"
    token.write_text(json.dumps({"refresh_token": "r1",
                                 "scopes": [ga.GMAIL_SCOPE]}))
    monkeypatch.setattr(ga, "TOKEN_PATH", token)
    monkeypatch.setattr(g, "load_status", lambda: {})
    written = {}
    monkeypatch.setattr(g, "_write_status", written.update)
    monkeypatch.setattr(g, "catch_up_days", lambda _: 7)

    def boom(**_):
        raise RuntimeError("invalid_grant: Token has been expired or revoked.")
        yield  # pragma: no cover

    monkeypatch.setattr(g, "iter_recent_threads", boom)
    g.run_sync()
    assert not ga.has_gmail_scope()
    assert "Sign in again" in written["last_error"]
