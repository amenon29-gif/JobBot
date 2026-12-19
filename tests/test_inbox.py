"""Inbox classifier + tracker update rules in job_bot.inbox.

Regressions caught on 2026-09-07: a Coinbase Bytes newsletter and an IBM event
registration receipt were both filed as `recruiter_reply`, and a "thank you for
applying" receipt downgraded a tracker job from 'applied' to 'networking'.
"""

import pytest

from job_bot import inbox
from job_bot.db import connect


@pytest.fixture(autouse=True)
def _clean_db(tmp_path, monkeypatch):
    from job_bot import config
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr("job_bot.db.DB_PATH", tmp_path / "t.db")
    yield


def test_newsletter_sender_is_noise_even_with_a_recruiting_word_in_the_body():
    r = inbox.classify_email(
        "Bitcoin just had its best month in a year. What's next?",
        "Let's connect. You applied for early access to Coinbase One.",
        "Coinbase Bytes <newsletter@mail.coinbase.com>",
    )
    assert r["category"] == "other"
    assert r["status_hint"] is None


def test_event_registration_receipt_is_noise():
    r = inbox.classify_email(
        "Registration Confirmation for The Consulting Edge: Shape What's Next",
        "Thanks for registering. Our talent acquisition team looks forward to seeing you.",
        "IBM Talent Acquisition <talent@ibm.com>",
    )
    assert r["category"] == "other"


def test_price_alerts_are_noise():
    r = inbox.classify_email("Price Alert: Dogecoin (DOGE) is Up 5.30%", "",
                             "Coinbase <no-reply@mail.coinbase.com>")
    assert r["category"] == "other"


def test_application_confirmation_is_still_a_recruiter_reply():
    r = inbox.classify_email("Thank you for applying to Robinhood",
                             "We received your application for Business Analyst (New Grad).",
                             "no-reply@robinhood.com")
    assert r["category"] == "recruiter_reply"
    assert r["company"] == "Robinhood"


def test_interview_invite_survives_an_event_word_in_the_body():
    r = inbox.classify_email(
        "Invitation to interview - Audit Intern",
        "We'd like to invite you to a virtual interview. Join our webinar on interview prep too.",
        "recruiter@kpmg.com",
    )
    assert r["category"] == "interview_invite"


def test_ibm_assessment_for_completion_phrasing_is_assessment_not_other_or_rejection():
    r = inbox.classify_email(
        "Action Required:IBM Assessments for completion Sam Rivera - "
        "127919 Federal Strategy Consultant 2027",
        "", "IBM Talent Acquisition <talent@ibm.com>",
    )
    assert r["category"] == "assessment"


def test_bare_interview_subject_lines_are_interview_invites():
    for subject in ("FFA Interview Information", "FFA Upcoming Interview",
                    "FFA 1st Zoom Interview Information"):
        r = inbox.classify_email(subject, "", "Admin Recruiting <admin.recruiting@floridafa.com>")
        assert r["category"] == "interview_invite", subject


def test_zoom_interview_is_not_confused_with_an_async_video_assessment():
    r = inbox.classify_email("Complete your on-demand video interview", "", "noreply@hirevue.com")
    assert r["category"] == "assessment"
    r = inbox.classify_email("FFA 1st Zoom Interview Information", "",
                             "Jordan Lee <jordan.lee@floridafa.com>")
    assert r["category"] == "interview_invite"


def test_video_interview_assessment_is_not_a_real_interview():
    r = inbox.classify_email("Your Application - Next Steps Video Interview Assessment", "",
                             "WorkdaySystemDoNotReply <lseg@myworkday.com>")
    assert r["category"] == "assessment"


def test_bare_connect_no_longer_triggers_recruiter_reply():
    r = inbox.classify_email("Coinbase Connect is live", "Connect your wallet today.", "info@example.com")
    assert r["category"] == "other"
    r = inbox.classify_email("Quick note", "I'd love to connect about the analyst role.", "jane@acme.com")
    assert r["category"] == "recruiter_reply"


def _job(company, status, title="Analyst"):
    con = connect()
    cur = con.execute("INSERT INTO jobs (company, title, site, status, date_posted, url) "
                      "VALUES (?,?,?,?,?,?)",
                      (company, title, "tracker", status, "2026-09-07",
                       f"https://x/{company}/{status}/{title}"))
    con.commit()
    jid = cur.lastrowid
    con.close()
    return jid


def _status(jid):
    con = connect()
    s = con.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()[0]
    con.close()
    return s


def test_confirmation_receipt_does_not_downgrade_applied_to_networking():
    jid = _job("Robinhood", "applied")
    inbox.record_email("2026-09-07", "no-reply@robinhood.com", "Thank you for applying to Robinhood",
                       "We received your application.", gmail_id="g1")
    assert _status(jid) == "applied"


def test_receipt_still_lifts_a_saved_job_to_networking():
    jid = _job("Robinhood", "saved")
    inbox.record_email("2026-09-07", "no-reply@robinhood.com", "Thank you for applying to Robinhood",
                       "", gmail_id="g2")
    assert _status(jid) == "networking"


def test_interview_invite_lifts_applied_to_interview_but_not_offer():
    applied = _job("KPMG", "applied")
    offer = _job("KPMG", "offer")
    inbox.record_email("2026-09-07", "recruiter@kpmg.com", "Invitation to interview",
                       "phone screen next week", gmail_id="g3")
    assert _status(applied) == "interview"
    assert _status(offer) == "offer"


def test_rejection_at_one_posting_does_not_reject_other_active_postings_same_company():
    strategy = _job("KPMG", "applied", "Advisory Associate, Strategy")
    strategy_people = _job("KPMG", "applied", "Advisory Associate, Strategy People")
    inbox.record_email(
        "2026-09-22", "kpmg@avature.net",
        "Update on your KPMG Advisory Associate, Strategy People application",
        "Unfortunately we will not be moving forward with your application.",
        gmail_id="g4",
    )
    assert _status(strategy_people) == "rejected"
    assert _status(strategy) == "applied"


def test_ambiguous_rejection_across_multiple_postings_touches_neither():
    first = _job("Navy Federal Credit Union", "applied", "Data Analyst Intern")
    second = _job("Navy Federal Credit Union", "applied", "Business Analyst Intern")
    inbox.record_email(
        "2026-09-22", "careers@navyfederal.org", "Application Status Update",
        "Unfortunately we will not be moving forward with your application at this time.",
        gmail_id="g5",
    )
    assert _status(first) == "applied"
    assert _status(second) == "applied"


def test_accenture_federal_is_not_accenture():
    from job_bot.inbox import detect_company
    from job_bot.applications import canon

    afs = "Accenture Federal Services"
    assert detect_company("Accenture Federal Services Interview Availability",
                          "Skye <skye.silansky@afs.com>",
                          "Accenture Federal Services Interview Availability") == afs
    # Sender domain wins even when only "Accenture" appears in the text.
    assert detect_company("Your Accenture interview", "x@afs.com",
                          "Technology Showcase Interview") == afs
    assert detect_company("Thanks for your interest in Accenture!",
                          "Accenture Careers <accenture@myworkday.com>",
                          "Thanks for your interest in Accenture!") == "Accenture"
    assert canon("Afs") == afs and canon("Accenture") == "Accenture"


def test_offer_disclaimer_in_rejection_is_not_an_offer():
    """Wells Fargo's rejection footer says 'This email is not an offer of employment.'"""
    from job_bot.inbox import classify_email

    body = ("Although we were impressed with your skills and qualifications, we "
            "decided to move forward with other applicants who demonstrated a "
            "stronger alignment with the desired qualifications for the role.\n\n"
            "Note: This email is not an offer of employment.")
    r = classify_email("Wells Fargo Careers: Thank you for your time and interest", body,
                       "WellsFargoHR <wellsfargoworkday@wellsfargo.com>")
    assert r["category"] == "rejection"
    # A real offer still reads as one.
    real = classify_email("Employment Offer with Vamonos IT",
                          "We are pleased to offer you the position of Help Desk Technician.",
                          "notifications@app.bamboohr.com")
    assert real["category"] == "offer"
