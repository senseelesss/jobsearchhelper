"""Inbox agent: track employer replies in Gmail without sending email content to AI.

Classification is deterministic (regex, German and English). A reply only changes
the application ledger when it matches exactly one tracked company; every
interview/offer-like reply is surfaced in Telegram even when unmatched.
"""

import html
import re
from dataclasses import dataclass, field
from email.utils import parseaddr

from job_radar.agents.outbox import chat_hash, ensure_schema, mark_seen, seen, send_once

ALERT_SENDERS = (
    "jobalerts-noreply@linkedin.com",
    "donotreply@jobalert.indeed.com",
)
KEYWORDS = (
    "application", "applying", "bewerbung", "interview", "vorstellungsgespräch",
    "absage", "leider", "unfortunately", "candidacy", "kennenlernen", "position",
)

REJECTION = re.compile(
    r"unfortunately.{0,120}(?:not|unable|other|decided)|regret to inform|not (?:be )?(?:moving|"
    r"proceed)|decided to (?:move forward|proceed|pursue) with other|other candidates|"
    r"position has been filled|leider.{0,120}(?:nicht|kein|anderen|absage)|absage|"
    r"nicht (?:weiter )?berücksichtig|anderen? (?:kandidat|bewerber)|für eine andere person|"
    r"nicht in die engere auswahl|keine positive",
    re.IGNORECASE | re.DOTALL,
)
INTERVIEW = re.compile(
    r"\binterview|vorstellungsgespräch|kennenlerngespräch|kennenlernen|(?:invite|einladen|"
    r"einladung)\b.{0,60}(?:call|gespräch|meeting|termin|interview|chat)|schedule (?:a|an) "
    r"(?:call|meeting|chat)|calendly\.com|terminvorschl|coding (?:challenge|task)|"
    r"take[- ]home|technical (?:task|assessment)|case study",
    re.IGNORECASE | re.DOTALL,
)
OFFER = re.compile(
    r"job offer|offer letter|pleased to offer|vertragsangebot|arbeitsvertrag|"
    r"freuen uns,? ihnen .{0,40}anbieten",
    re.IGNORECASE | re.DOTALL,
)
ACKNOWLEDGED = re.compile(
    r"received your application|thank you for (?:your )?(?:application|applying)|"
    r"application (?:has been )?(?:received|submitted)|eingang ihrer bewerbung|"
    r"bewerbung (?:ist )?(?:bei uns )?eingegangen|danke für (?:ihre|deine) bewerbung|"
    r"vielen dank für (?:ihre|deine) bewerbung",
    re.IGNORECASE,
)
LEGAL_SUFFIX = re.compile(
    r"\b(gmbh|ag|og|kg|e\.?u\.?|mbh|co|inc|ltd|llc|se|plc|group|austria|österreich|"
    r"holding|gesellschaft|m\.b\.h\.)\b\.?",
    re.IGNORECASE,
)
TAGS = re.compile(r"<[^>]+>")

# Ledger transitions the agent may perform automatically; manual states win.
ALLOWED = {
    "applied": {"not_applied", "saved"},
    "interview": {"not_applied", "saved", "applied"},
    "rejected": {"not_applied", "saved", "applied", "interview"},
    "offer": {"not_applied", "saved", "applied", "interview"},
}
LABELS = {
    "interview": "🎉 Запрошення / наступний етап",
    "offer": "🏆 Схоже на офер",
    "rejected": "❌ Відмова",
    "applied": "📨 Підтвердження заявки",
}


@dataclass
class InboxResult:
    scanned: int = 0
    classified: int = 0
    updated: int = 0
    unmatched: int = 0
    notified: bool = False
    events: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def gmail_query(days: int) -> str:
    excluded = " ".join(f"-from:{sender}" for sender in ALERT_SENDERS)
    words = " OR ".join(KEYWORDS)
    return f"newer_than:{days}d {excluded} -category:promotions -category:social ({words})"


def classify(subject: str, body: str) -> str | None:
    text = f"{subject}\n{body}"[:20000]
    if REJECTION.search(text):
        return "rejected"
    if OFFER.search(text):
        return "offer"
    if INTERVIEW.search(text):
        return "interview"
    if ACKNOWLEDGED.search(text):
        return "applied"
    return None


def normalize_company(value: str) -> str:
    value = LEGAL_SUFFIX.sub(" ", value.lower())
    value = re.sub(r"[^a-z0-9äöüß]+", " ", value)
    return " ".join(value.split())


def _plain(message) -> str:
    body = message.text or TAGS.sub(" ", message.html or "")
    return html.unescape(body)


def match_company(message, companies: dict[str, list[dict]]) -> list[dict]:
    name, address = parseaddr(message.sender)
    domain = address.rsplit("@", 1)[-1].lower() if "@" in address else ""
    haystack = normalize_company(f"{name} {domain.replace('.', ' ')} {message.subject}")
    body = normalize_company(_plain(message)[:5000])
    best: list[dict] = []
    best_len = 0
    for company, rows in companies.items():
        if len(company) < 3:
            continue
        pattern = re.compile(rf"(?<![a-z0-9]){re.escape(company)}(?![a-z0-9])")
        squashed = company.replace(" ", "")
        hit = (
            pattern.search(haystack)
            or (len(squashed) >= 4 and squashed in domain.replace("-", ""))
            or pattern.search(body)
        )
        if hit and len(company) > best_len:
            best, best_len = rows, len(company)
        elif hit and len(company) == best_len:
            best = best + rows
    return best


def _tracked_companies(repository) -> dict[str, list[dict]]:
    companies: dict[str, list[dict]] = {}
    for row in repository.all():
        if row["screening_status"] not in {"eligible", "review"}:
            continue
        state = repository.application_for(row["dedupe_key"])
        key = normalize_company(row["company"])
        if not key:
            continue
        companies.setdefault(key, []).append(
            {
                "dedupe_key": state.get("dedupe_key", row["dedupe_key"]),
                "semantic_key": row["semantic_key"],
                "title": row["title"],
                "company": row["company"],
                "state": state["state"],
            }
        )
    return companies


def _pick(rows: list[dict]) -> dict | None:
    """Prefer the vacancy already in an active application state; else unique."""
    unique = {row["semantic_key"]: row for row in rows}
    active = [r for r in unique.values() if r["state"] in {"applied", "interview"}]
    if len(active) == 1:
        return active[0]
    if len(unique) == 1:
        return next(iter(unique.values()))
    return None


def inbox_agent(
    repository, fetch_messages, *, telegram=None, chat_id="", limit=50
) -> InboxResult:
    ensure_schema(repository)
    result = InboxResult()
    companies = _tracked_companies(repository)
    for message in fetch_messages():
        if result.scanned >= limit:
            break
        if seen(repository, "inbox", message.message_id):
            continue
        result.scanned += 1
        sender = parseaddr(message.sender)[1].lower()
        if sender in ALERT_SENDERS:
            mark_seen(repository, "inbox", message.message_id, "alert")
            continue
        kind = classify(message.subject, _plain(message))
        if kind is None:
            mark_seen(repository, "inbox", message.message_id, "ignored")
            continue
        result.classified += 1
        target = _pick(match_company(message, companies))
        event = {
            "kind": kind,
            "subject": message.subject[:140],
            "sender": parseaddr(message.sender)[0][:60] or sender.split("@")[-1],
            "company": target["company"] if target else "",
            "title": target["title"] if target else "",
            "updated": False,
        }
        if target and target["state"] in ALLOWED[kind]:
            try:
                repository.set_application(
                    target["dedupe_key"],
                    kind,
                    f"inbox:{message.message_id}",
                    actor="inbox-agent",
                    note=message.subject[:200],
                )
                event["updated"] = True
                result.updated += 1
                target["state"] = kind
            except ValueError as error:
                result.errors.append(f"Inbox: {error}")
        elif not target:
            result.unmatched += 1
        mark_seen(repository, "inbox", message.message_id, kind)
        # Pure acknowledgements are only worth a ping when they changed state.
        if kind != "applied" or event["updated"]:
            result.events.append(event)
    if result.events:
        lines = ["📬 Inbox agent · відповіді роботодавців"]
        for event in result.events:
            where = (
                f"{event['company']} · {event['title'][:80]}"
                if event["company"]
                else f"{event['sender']} (не зіставлено з вакансією)"
            )
            status = " → статус оновлено" if event["updated"] else ""
            lines.append(f"\n{LABELS[event['kind']]}{status}\n{where}\n«{event['subject']}»")
        keys = ",".join(sorted(e["subject"] for e in result.events))
        import hashlib

        digest = hashlib.sha256(keys.encode()).hexdigest()[:16]
        status = send_once(
            repository,
            telegram,
            chat_id,
            f"inbox:{digest}:{chat_hash(chat_id)}",
            "\n".join(lines),
        )
        result.notified = status == "sent"
        if status in {"failed", "unknown"}:
            result.errors.append(f"Inbox: Telegram delivery {status}")
    return result
