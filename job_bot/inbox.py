"""Inbox triage: classify recruiting emails into a pipeline category + next
action, and update the tracker.

Pure-logic classifier (works offline on any email text). It can be fed by a
LinkedIn/Gmail export, pasted text, or the Gmail MCP — whatever surfaces the
sender/subject/body. Updates the `tracked_emails` table and, for interview
invites, can seed the `interviews` table.
"""

from __future__ import annotations

import re

from .db import connect
from .skills_ontology import KNOWN_COMPANIES

# category -> (subject/body signal patterns, default next action)
SIGNALS: list[tuple[str, list[str], str]] = [
    # A bare r"\boffer\b" used to lead this list. It matched consumer marketing
    # ("make the most of this 160K Bonus Points offer") and filed Hilton, Amex and
    # Coinbase blasts as job offers, which then propagated into the funnel the
    # coach treats as canonical. Every pattern here must carry employment context.
    ("offer", [r"pleased to offer", r"offer letter", r"offer of employment",
               r"employment offer", r"\bjob offer\b", r"formal offer", r"verbal offer",
               r"contingent offer", r"offer (?:package|documents)",
               r"extend(?:ing)? (?:you )?an offer"],
     "Review the offer; run the offer-comparison checklist and prep negotiation."),
    ("rejection", [r"\bunfortunately\b", r"not (?:be )?moving forward", r"decided to pursue other",
                   r"will not be progressing", r"other candidates", r"won'?t be moving forward",
                   r"regret to inform", r"not (?:be )?proceeding", r"no longer (?:able to )?consider",
                   r"not (?:been )?selected", r"application incomplete", r"do not have an appropriate",
                   r"decided to (?:progress|move forward) with other", r"position (?:has been |is )?filled",
                   r"position (?:has been )?cancelled", r"do not meet the", r"not (?:be )?able to consider",
                   r"we are sorry to let you know", r"sorry to (?:inform|let you know)"],
     "Log the rejection; capture stage + ATS score for the rejection-analysis report."),
    # "complete a .* video interview" / "on-demand .* interview" used to sit
    # here. Both describe a self-recorded, submit-whenever HireVue-style
    # screen, not a scheduled conversation — the "Confirm a time" action text
    # doesn't even apply to one. A JPMorgan HireVue on-demand video screen was
    # landing as a live interview because these matched before the ASYNC_VIDEO
    # check below ever ran. Real live-interview phrasing (an actual invite to
    # a call, a booked slot) still belongs here.
    ("interview_invite", [r"invite you to (?:a |an )?(?:first|phone|video|virtual|on)",
                          r"invite you to interview", r"invitation to interview", r"interview confirmation",
                          r"interview invitation", r"phone screen", r"video interview", r"virtual interview",
                          r"would like to meet", r"schedule (?:a|your) (?:call|interview|time)",
                          r"book a time", r"superday", r"super day",
                          # Requires past/completed selection language ("you have
                          # been selected"), not the bare phrase "selected to
                          # interview" — that also matches the routine hedge
                          # "we'll let you know whether or not you are selected
                          # to interview" in a plain application confirmation,
                          # which fabricated a KPMG interview that never happened.
                          r"you(?:'ve| have| were) been selected (?:for an interview|to interview)",
                          r"pleased to invite you",
                          r"thank you for interviewing", r"details of your video conference interview",
                          r"looks forward to speaking",
                          # A live/scheduled call, not an invite verb: "<Company>
                          # Interview Information", "FFA Upcoming Interview", "1st
                          # Zoom Interview Information" all read as a real interview
                          # to a person but matched none of the invite-phrasing
                          # patterns above and fell through to 'other'. "Zoom
                          # interview" is a synchronous call - keep it out of the
                          # ASYNC_VIDEO_RE / assessment bucket, which is only for
                          # self-recorded, submit-whenever screens.
                          r"interview information", r"upcoming interview", r"zoom interview"],
     "Confirm a time, then generate a prep plan (python -m job_bot.pipeline --prep-plan)."),
    ("assessment", [r"hirevue", r"online assessment", r"\bOA\b", r"coding (?:test|challenge|assessment)",
                    r"take-home", r"hackerrank", r"codility", r"numerical reasoning",
                    r"complete (?:your |an |the )?(?:skills |online )?assessment", r"received your video",
                    r"online screening", r"pre-interview assessment",
                    r"complete a .* video interview", r"on-demand .* interview",
                    r"(?:pre-?recorded|self-?recorded|record(?:ed)? your (?:responses|answers))",
                    # IBM's own phrasing inverts the usual "complete your assessment"
                    # order to "Assessments for completion" - a real assessment
                    # invite (127919 Federal Strategy Consultant) matched none of
                    # the patterns above and fell through to 'other', and an older
                    # classifier had filed the whole batch as 'rejection'.
                    r"assessments? for completion"],
     "Schedule a focused block; practice the matching question type (interview --drill)."),
    # Bare r"connect" and r"\bapplied\b" used to sit in this list. "connect"
    # matches "Coinbase Connect", "connect your wallet", every newsletter
    # footer; a Coinbase Bytes crypto newsletter was filed as a recruiter reply
    # and reached the applications funnel. Sender-side cues ("talent
    # acquisition") stay, but is_noise() now runs before any of these, so an
    # event registration receipt from "IBM Talent Acquisition" is dropped first.
    ("recruiter_reply", [r"recruiter", r"talent acquisition", r"following up", r"thanks? for applying",
                         r"thank you for applying", r"thank you for your application",
                         r"received your (?:job )?application", r"application (?:has been |was )?received",
                         r"thank you for your interest", r"thank you for expressing interest",
                         r"congratulations on applying", r"application is now complete",
                         r"confirming your .{0,30}application", r"successfully (?:applied|submitted)",
                         r"thank you for completing", r"reaching out",
                         r"(?:would|'d) (?:love|like) to connect", r"connect with you",
                         r"(?:you|you've|you have) applied (?:to|for)", r"applied for the"],
     "Reply promptly; if warm, ask about timeline and next steps."),
]

CATEGORY_TO_STATUS = {
    "interview_invite": "interview",
    "assessment": "interview",
    "recruiter_reply": "networking",
    "rejection": "rejected",
    "offer": "offer",
}

# How far along a jobs.status is. record_email() only moves a row to a HIGHER
# rank, so an inbound receipt can't push 'applied' back to 'networking'.
STATUS_RANK = {"new": 0, "saved": 0, "networking": 1, "applied": 2, "interview": 3,
               "rejected": 4, "offer": 4}
TERMINAL_STATUSES = {"offer", "rejected"}


# ATS / mail-infra domains and generic local-parts that are NOT the employer.
ATS_DOMAINS = {"myworkday", "myworkdayjobs", "workday", "otp", "icims", "talent", "nurture",
               "avature", "jobvite", "lever", "hire", "greenhouse", "successfactors",
               "smartrecruiters", "ashbyhq", "brassring", "oraclecloud", "icloud", "bamboohr"}
FREEMAIL = {"gmail", "outlook", "yahoo", "icloud", "hotmail", "proton"}
GENERIC_PREFIXES = {"noreply", "no-reply", "donotreply", "do-not-reply", "notification",
                    "notifications", "globalhr", "hr", "careers", "talent", "recruiting",
                    "candidate", "jobs", "mail", "email", "info", "hello", "apply", "team",
                    "systemmessage", "echosign", "interviews", "bizx", "opportunities", "learn",
                    "updates-noreply", "talentcentral", "join-our-team", "workday", "onlineapplication"}
# Second-level domains of generic ATS / e-sign / mail-relay providers — never a company name.
DOMAIN_NOISE = {"invalidemail", "myworkday", "workday", "echosign", "paycomonline", "msg",
                "jobvite", "ripplematch", "oracle", "workflow", "modernhire", "shl", "yello",
                "jotform", "newtonsoftware", "recruitix", "greenhouse-mail", "lever", "hire",
                "icims", "talent", "nurture", "avature", "beehiiv", "linkedin", "paycom",
                # Bulk-mail / CRM campaign relays. A sender routed through one of
                # these is never the employer itself — "viazohocrm.com" mangled
                # into a fake company "Viazohocrm" for a sales nurture email.
                "zohocrm", "zoho", "hubspot", "mailchimp", "sendgrid", "salesforce",
                "pardot", "marketo", "constantcontact", "activecampaign", "klaviyo"}
# Local-part codes that map to a specific employer.
SENDER_PREFIX_MAP = {"wf": "Wells Fargo", "rb": "Federal Reserve Bank", "cbh": "Cherry Bekaert",
                     "aba": "American Bankers Association", "uhyus": "UHY",
                     "osv_enterprise": "Enterprise Bank & Trust"}

# Sender host (substring of the part after @) that maps cleanly to one employer —
# used when the body/subject doesn't spell the company out (relay/ATS senders).
SENDER_DOMAIN_MAP = {"gt.com": "Grant Thornton", "thekrogerco.com": "Kroger",
                     "alaskaair.com": "Alaska Airlines", "claconnect.com": "CLA",
                     "schgroup.com": "SC&H Group", "castroco.com": "Castro & Company",
                     # Domain-fallback squishes multi-word names into one token
                     # ("westmonroe.com" -> "Westmonroe"), which canon() does not
                     # reconcile with the spaced name a manually-logged job row
                     # uses - a West Monroe rejection silently matched zero rows
                     # and never advanced the tracker.
                     "westmonroe.com": "West Monroe",
                     "uviewapts.com": "University View Apartments", "robinhood.com": "Robinhood",
                     "bofa.com": "Bank of America", "frb.gov": "Federal Reserve Board",
                     "jpmchase.com": "JPMorgan", "amazon.jobs": "Amazon", "cbiz.com": "CBIZ"}

# Employer names not in the skills ontology but worth resolving from subject/body text.
COMPANY_HINTS = {"the scion group": "The Scion Group", "scion group": "The Scion Group",
                 "citrin cooperman": "Citrin Cooperman", "alaska airlines": "Alaska Airlines",
                 "bank of america": "Bank of America", "federal reserve board": "Federal Reserve Board",
                 "jpmorganchase": "JPMorgan", "jpmorgan chase": "JPMorgan", "goldman sachs": "Goldman Sachs",
                 "dun & bradstreet": "Dun & Bradstreet", "cerity partners": "Cerity Partners",
                 "uline": "Uline", "usaa": "USAA", "crowe": "Crowe", "kroger": "Kroger",
                 "citrin": "Citrin Cooperman", "raymond james": "Raymond James", "pepsico": "PepsiCo",
                 # BambooHR relays Vamonos IT's mail; SMBC's campus mail mentions
                 # Google (calendar links) in the body, which won on alias length.
                 "vamonos it": "Vamonos IT", "vamonosit": "Vamonos IT",
                 "smbc campus": "SMBC", "smbcgroup": "SMBC",
                 # A separate employer from Accenture. Without the long alias,
                 # "Accenture Federal Services Interview Availability" matched
                 # plain "accenture" and gave Accenture an interview it never had.
                 "accenture federal services": "Accenture Federal Services",
                 "accenture federal": "Accenture Federal Services"}

# Sender domains that are the employer itself and outrank any name mentioned in
# the text: AFS mail routinely says "Accenture" in the body, which the alias
# pass would otherwise match first.
EMPLOYER_DOMAINS = {"afs.com": "Accenture Federal Services"}

# Account-setup / credential / newsletter mail that should NOT be tracked as a status.
NOISE_PATTERNS = [
    r"verify your (candidate )?(email|account)", r"confirm your email", r"reset your password",
    r"password reset", r"completing your form later", r"return to the form",
    r"activate your account", r"what'?s new at", r"\bnewsletter\b",
    # one-time-passcode / identity confirmation (an ATS login step, not a status change)
    r"confirm your identity", r"one-?time pass\s?code", r"verification code",
    # employer-brand / PR blasts that match a company name but carry no application signal
    r"great place to work", r"is hiring", r"we'?re hiring", r"join our talent",
    r"talent (?:community|network) (?:update|newsletter)", r"upcoming (?:event|webinar)",
    # Consumer marketing blasts - loyalty programs, retail promos, product upsells.
    # These carry no application signal, and before the offer patterns above were
    # tightened they were landing in the funnel as offers.
    r"bonus points", r"reward points", r"cash ?back", r"\d+% off",
    r"limited[- ]time", r"ends (?:today|tonight|soon)", r"shop now", r"free shipping",
    r"save (?:up to )?\$?\d+", r"redeem your", r"exclusive (?:deal|savings)",
    r"your (?:statement|balance) is ready", r"price drop", r"flash sale",
    # Anti-fraud / scam-awareness mail. These use "job offer", "offer letter",
    # etc. defensively — "here's how to spot a FAKE offer" — which tripped the
    # offer classifier into recording an actual offer. IBM's recurring
    # "Protect Yourself From Fake Job Offers" newsletter is one instance.
    r"protect yourself from fake", r"(?:fake|fraudulent) job offer",
    r"recruitment (?:scam|fraud)", r"job (?:offer )?scam",
]

# Subject-only noise. These words are common inside legitimate recruiting mail
# ("join our webinar before your interview"), so they are only trusted when they
# ARE the subject.
SUBJECT_NOISE_PATTERNS = [
    # Crypto / brokerage account chatter (Coinbase, Robinhood consumer mail).
    r"price alert", r"top mover", r"your (?:crypto )?portfolio", r"buying guide",
    # Event / webinar registration receipts. "Registration Confirmation for The
    # Consulting Edge" from IBM Talent Acquisition is an event RSVP, not an
    # application, and was landing in the funnel as one.
    r"registration confirm", r"thank you for registering", r"you(?:'re| are) (?:now )?registered",
    r"registered for", r"event (?:confirmation|registration|reminder)", r"save the date",
    r"\bwebinar\b", r"info(?:rmation)? session", r"virtual session", r"career fair",
    # Unsolicited "come work for us" blasts. These advertise an opening to a list;
    # they are not a response to anything applied for. "Club Pilates - Sales Team
    # Hiring Phone Screening" tripped the phone-screen rule and fabricated an
    # interview for a job never applied to.
    r"team hiring", r"hiring candidate", r"now hiring", r"hiring event", r"hiring day",
]

# Sender local-parts that are marketing/newsletter streams, never a recruiter.
# Checked against the address only, so "Coinbase Bytes <newsletter@mail.coinbase.com>"
# is noise even when the subject carries no newsletter wording.
NEWSLETTER_SENDERS = {"newsletter", "newsletters", "news", "marketing", "promo", "promotions",
                      "digest", "bytes", "insights", "community", "events", "event", "webinars"}

# Whole sender domains that are never a recruiter, no matter what the body says.
# A Reddit digest quoting "job offer" in a post title, or a bulk-mail relay
# domain, should never be able to win a status category on content alone.
SOCIAL_NOISE_DOMAINS = {"redditmail.com", "reddit.com", "facebookmail.com", "quora.com",
                        "pinterest.com", "nextdoor.com", "x.com", "twitter.com"}

# Strips tracking-link URLs before any pattern match against body text. A long
# base64-ish tracking token is effectively random text, and a short pattern
# like the "OA" (online-assessment) abbreviation WILL eventually appear inside
# one by coincidence with clean word boundaries either side — a Vivid Seats
# concert-marketing email got filed as a job assessment this way, purely from
# "...oa-Mix4eVUcF7p0Br..." inside a click-tracking link.
_URL_RE = re.compile(r"https?://\S+|www\.\S+")


def is_noise(subject: str, body: str = "", sender: str = "") -> bool:
    host = sender.lower().split("@")[-1].strip().strip(">") if "@" in sender else ""
    if any(host == d or host.endswith("." + d) for d in SOCIAL_NOISE_DOMAINS):
        return True
    t = f"{subject} {_URL_RE.sub(' ', body)}".lower()
    if any(re.search(p, t) for p in NOISE_PATTERNS):
        return True
    s = (subject or "").lower()
    if any(re.search(p, s) for p in SUBJECT_NOISE_PATTERNS):
        return True
    if m := re.search(r"([a-z0-9_\-.+]+)@", sender.lower()):
        local = m.group(1).split("+")[0]
        if local in NEWSLETTER_SENDERS or local.startswith("newsletter"):
            return True
    return False


# Aliases this short ("EY", "BDO", "CLA") collide with ordinary words and URL
# fragments, so they only count when they appear in the subject or the sender -
# never loose in a body. Hilton Honors mail used to register as an EY offer via
# a stray two-letter match deep in the message text.
SHORT_ALIAS_MAX = 3


def detect_company(text: str, sender: str = "", subject: str = "") -> str | None:
    host = sender.lower().split("@")[-1].strip().strip(">") if "@" in sender else ""
    if any(host == d or host.endswith("." + d) for d in SOCIAL_NOISE_DOMAINS):
        return None
    for dom, disp in EMPLOYER_DOMAINS.items():
        if host == dom or host.endswith("." + dom):
            return disp
    text = _URL_RE.sub(" ", text)
    hay = f"{sender} {text}".lower()
    strong = f"{sender} {subject}".lower() if subject else hay
    # 1. Known employer name in subject/body/sender — match longest alias first.
    #    Merge the ontology with local hints for names the ontology doesn't carry.
    aliases = {**COMPANY_HINTS, **KNOWN_COMPANIES}
    for key, disp in sorted(aliases.items(), key=lambda kv: -len(kv[0])):
        field = strong if len(key) <= SHORT_ALIAS_MAX else hay
        if re.search(rf"(?<![a-z]){re.escape(key)}(?![a-z])", field):
            return disp
    # 2. Sender host maps cleanly to one employer (relay/ATS domains).
    host = sender.lower().split("@")[-1]
    for frag, disp in SENDER_DOMAIN_MAP.items():
        if frag in host:
            return disp
    # 3. Sender local-part (before @, stripped of +tags) — code map, then literal.
    if m := re.match(r"([a-z0-9_\-.+]+)@", sender.lower()):
        local = m.group(1).split("+")[0]
        if local in SENDER_PREFIX_MAP:
            return SENDER_PREFIX_MAP[local]
        if (local not in GENERIC_PREFIXES and not local.startswith("no")
                and "." not in local and len(local) >= 3):
            return local.replace("-", " ").title()
    # 4. Domain fallback (skip ATS infra, freemail, and generic mail relays).
    # Use the registrable domain, not the first label: "noreply@h5.hilton.com" is
    # Hilton, not "H5", and "noreply@mail.coinbase.com" is Coinbase, not "Mail".
    if "@" in sender:
        host = sender.lower().split("@")[-1].strip().strip(">").rstrip(".")
        labels = [x for x in host.split(".") if x]
        if len(labels) >= 2:
            dom = labels[-2]
            # Substring, not equality: campaign relays prefix their tenant onto the
            # domain ("viazohocrm.com"), which an exact-match check waved through
            # and capitalized into the fake employer "Viazohocrm".
            relay = any(tok in dom for tok in DOMAIN_NOISE)
            if (dom not in ATS_DOMAINS and dom not in FREEMAIL and not relay
                    and len(dom) >= 3 and not dom.isdigit()):
                return dom.capitalize()
    return None


# A subject that plainly reads as an application-received confirmation. Real
# confirmation emails often carry boilerplate ("we'll reach out to schedule an
# interview if you're a match") that would otherwise win interview_invite —
# checked earlier in SIGNALS — purely from body text. The subject is the one
# line the sender wrote on purpose; it outranks body boilerplate.
_CONFIRMATION_SUBJECT_RE = re.compile(
    r"received your (?:job )?application|application (?:has been |was )?(?:received|submitted)"
    r"|thank you for applying|thank you for your application|successfully (?:applied|submitted)"
    r"|application is (?:now )?complete", re.I)

# A self-recorded, submit-whenever video screen (HireVue and equivalents), not
# a scheduled conversation with a person. Checked before SIGNALS because
# "video interview" alone — kept as a genuine interview_invite trigger for a
# live/scheduled call — would otherwise win first: JPMorgan's HireVue email
# ("complete your required on-demand/recorded video interview") matched
# "video interview" and was recorded as a real interview that never happened.
_ASYNC_VIDEO_RE = re.compile(
    r"on-?demand.{0,20}(?:video )?interview|record(?:ed)?.{0,20}video interview"
    r"|pre-?recorded (?:video )?interview"
    # LSEG's own product literally names itself "Video Interview Assessment" -
    # a self-recorded screen, not a scheduled call. "video interview" alone
    # would have matched the interview_invite signal below first and logged a
    # real interview that never happened.
    r"|video interview assessment", re.I)


# Boilerplate that *denies* an offer. Wells Fargo's rejection footer reads
# "Note: This email is not an offer of employment." and "offer of employment"
# alone won the offer signal (checked before rejection), so a plain rejection
# showed up in the funnel as an offer (2026-11). Strip these before matching.
_NEGATED_OFFER_RE = re.compile(
    r"\b(?:is|does|shall|will|should) not (?:be )?(?:constitute |considered |construed as )?"
    r"(?:an? |any )?(?:formal |binding )?(?:offer of employment|employment offer|job offer|offer)\b",
    re.I)


def classify_email(subject: str, body: str = "", sender: str = "") -> dict:
    text = f"{subject}\n{_URL_RE.sub(' ', body)}".lower()
    text = _NEGATED_OFFER_RE.sub(" ", text)
    category, action = "other", "Review and file; no clear action."
    # Noise first. gmail_sync already pre-filters with is_noise(), but every
    # other caller (CLI triage, tests, pasted text) reached SIGNALS directly and
    # newsletters could still earn a recruiting label.
    if not is_noise(subject, body, sender):
        host = sender.lower().split("@")[-1].strip().strip(">") if "@" in sender else ""
        is_hirevue_sender = host == "hirevue.com" or host.endswith(".hirevue.com")
        if _CONFIRMATION_SUBJECT_RE.search(subject or ""):
            category, action = ("recruiter_reply",
                                 "Reply promptly; if warm, ask about timeline and next steps.")
        elif is_hirevue_sender or _ASYNC_VIDEO_RE.search(text):
            category, action = ("assessment",
                                 "Schedule a focused block; practice the matching question type "
                                 "(interview --drill).")
        else:
            for cat, patterns, act in SIGNALS:
                if any(re.search(p, text, re.I) for p in patterns):
                    category, action = cat, act
                    break
    return {
        "category": category,
        "action": action,
        "company": detect_company(f"{subject} {body}", sender, subject=subject),
        "status_hint": CATEGORY_TO_STATUS.get(category),
    }


# One email is a status update about one application. If a detected name somehow
# still resolves to more rows than this, treat it as a misdetection and touch none.
MAX_JOBS_PER_EMAIL = 10


def _matching_jobs(con, company: str | None) -> list:
    """Job rows whose company is the SAME EMPLOYER as `company`, most advanced first.

    Compares on `applications.canon()` - the same normalization the funnel uses -
    rather than a substring match, so "EY" can never select "Morgan Stanley".
    """
    if not company:
        return []
    from .applications import canon

    # canon() returns None for blank/unparseable names, so coerce before comparing.
    target = (canon(company) or "").strip().lower()
    if not target:
        return []
    rows = con.execute("SELECT id, company, status, title FROM jobs ORDER BY priority DESC").fetchall()
    return [r for r in rows if (canon(r["company"] or "") or "").strip().lower() == target]


# Function words too common to disambiguate one posting from another at the
# same employer - left in, "Strategy" vs "Strategy People" or "Associate" vs
# "Intern" still disambiguates fine on the words that remain.
_TITLE_STOPWORDS = {
    "the", "a", "an", "of", "and", "or", "in", "at", "to", "for", "with", "on",
    "your", "you", "we", "is", "are", "position", "role", "job", "opening",
    "application", "applications", "open", "evergreen", "multiple", "locations",
    "location", "summer", "fall", "spring", "winter",
}


def _title_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", (text or "").lower()) if w not in _TITLE_STOPWORDS}


def _disambiguate(candidates: list, text: str) -> list:
    """Narrow same-company matches down to the ONE posting an email is about.

    Company-only matching used to apply a status change to every non-terminal
    posting at that employer in one shot. Navy Federal alone had 24 open rows
    at once - a single rejection email for one of them would have marked all
    24 rejected. Score each candidate's job title against the email text; act
    only when exactly one candidate is the clear best match. Ambiguous (no
    title words in the email, or a tie) means touch nothing rather than guess
    wrong - the email is still recorded either way.
    """
    if len(candidates) <= 1:
        return list(candidates)
    text_words = _title_words(text)
    if not text_words:
        return []
    scored = sorted(
        ((len(_title_words(c["title"]) & text_words), c) for c in candidates),
        key=lambda pair: pair[0], reverse=True,
    )
    if scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return [scored[0][1]]
    return []


def record_email(received_at: str, sender: str, subject: str, body: str = "",
                 gmail_id: str | None = None) -> dict:
    """Classify + persist one email; bump the matching job's status if known.

    If `gmail_id` is given and already recorded, this is a no-op (returns the
    classification with `skipped=True`) so re-scanning the inbox never double-logs.
    """
    result = classify_email(subject, body, sender)
    con = connect()
    if gmail_id:
        existing = con.execute("SELECT 1 FROM tracked_emails WHERE gmail_id=? LIMIT 1",
                               (gmail_id,)).fetchone()
        if existing:
            con.close()
            return {**result, "skipped": True}
    con.execute(
        "INSERT INTO tracked_emails (received_at, sender, subject, company, category, action, gmail_id) "
        "VALUES (?,?,?,?,?,?,?)",
        (received_at, sender, subject, result["company"], result["category"], result["action"],
         gmail_id),
    )
    # Which job rows does this email actually refer to?
    #
    # This used to be an unbounded `WHERE lower(company) LIKE '%name%'` UPDATE.
    # With no anchoring and no row cap, a Codecademy promo detected as "Itr"
    # rewrote MITRE and Citrin Cooperman, and a Hilton blast detected as "EY"
    # rewrote Morgan Stanley, Berkley, Eagle Eye, ICEYE and Kearney - 46 postings
    # the owner never applied to were left marked 'offer', in place, unrecoverably.
    # Match on the same canonical name the applications funnel uses, and refuse
    # to touch anything if one email somehow still resolves to a wide blast.
    matches = _matching_jobs(con, result["company"])
    prior_status = matches[0]["status"] if matches else None

    if result["status_hint"] and matches:
        if len(matches) > MAX_JOBS_PER_EMAIL:
            # Almost certainly a misdetection. Record the email, change nothing.
            matches = []
        else:
            # Only ever move a job FORWARD. A "thank you for applying" receipt
            # hints 'networking', which used to overwrite the 'applied' the owner had
            # just logged through intake - a downgrade in the tracker UI.
            hint_rank = STATUS_RANK.get(result["status_hint"], 0)
            candidates = [m for m in matches
                         if STATUS_RANK.get(m["status"] or "new", 0) < hint_rank
                         and (m["status"] or "") not in TERMINAL_STATUSES]
            # Multiple active postings at the same employer: only apply the
            # status change to the one the email is actually about.
            winners = _disambiguate(candidates, f"{subject}\n{body}") if len(candidates) > 1 else candidates
            ids = [m["id"] for m in winners]
            if ids:
                con.execute(
                    "UPDATE jobs SET status=? WHERE id IN (%s)" % ",".join("?" * len(ids)),
                    (result["status_hint"], *ids),
                )
    con.commit()
    con.close()

    # Auto-log rejections so they feed the rejection-analysis report.
    if result["category"] == "rejection" and result["company"]:
        from .rejections import STATUS_TO_STAGE, log_rejection
        log_rejection(result["company"], stage=STATUS_TO_STAGE.get(prior_status or "", "ats_screen"),
                      source="inbox", rejected_on=received_at or None)
    return {**result, "skipped": False}


def triage(emails: list[dict], drop_other: bool = False) -> list[dict]:
    """Classify a batch. Each email dict: {received_at, sender, subject, body, gmail_id?}.

    When `drop_other` is set (used by bulk historical scans), emails that carry no
    recruiting signal — classified as ``other`` with no known company — are
    classified but NOT persisted, so a wide Gmail sweep never logs stray
    newsletters/marketing as tracker rows. Genuinely actionable mail (any non-other
    category, or an ``other`` from a recognized employer) is still recorded.
    """
    out = []
    for e in emails:
        # Fold every thread participant into the classification text so company
        # detection can resolve a thread by its recruiter's domain even when the
        # latest message we picked is one the owner sent. Stored fields are unchanged.
        body = e.get("body", "")
        parts = e.get("participants", "")
        text = f"{body}\n{parts}".strip() if parts else body
        if drop_other:
            preview = classify_email(e.get("subject", ""), text, e.get("sender", ""))
            if preview["category"] == "other" and not preview["company"]:
                out.append({**e, **preview, "skipped": True, "dropped": True})
                continue
        r = record_email(e.get("received_at", ""), e.get("sender", ""),
                         e.get("subject", ""), text, e.get("gmail_id"))
        out.append({**e, **r})
    # surface the most actionable first
    order = {"offer": 0, "interview_invite": 1, "assessment": 2, "recruiter_reply": 3,
             "rejection": 4, "other": 5}
    out.sort(key=lambda x: order.get(x["category"], 9))
    return out
