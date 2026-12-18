"""Exactly-once-or-visible Telegram delivery for agent messages.

Reuses ``notification_outbox`` semantics from the daily digest: the payload is
reserved before the remote call; a crash during the call leaves ``unknown`` so
nothing is blindly resent.
"""

import hashlib
import json
from datetime import datetime, timezone



def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_schema(repository) -> None:
    """Kept for callers; ``agent_seen`` is part of the repository schema."""


def chat_hash(chat_id: str) -> str:
    return hashlib.sha256(str(chat_id).encode()).hexdigest()[:16]


def seen(repository, agent: str, item_id: str) -> bool:
    return repository.agent_seen(agent, item_id)


def mark_seen(repository, agent: str, item_id: str, result: str = "") -> None:
    repository.mark_agent_seen(agent, item_id, result)


def last_seen_at(repository, agent: str) -> str | None:
    return repository.agent_last_seen_at(agent)


def send_once(repository, telegram, chat_id, key, text, reply_markup=None) -> str:
    """Return sent | already_sent | already_unknown | failed | unknown | preview."""
    from job_radar.telegram import TelegramRejectedRequest

    repository.reserve_notification(
        key, json.dumps({"text": text[:4000], "reply_markup": reply_markup}, ensure_ascii=False)
    )
    row = repository.notification(key)
    if row["status"] == "sent":
        return "already_sent"
    if row["status"] == "unknown":
        return "already_unknown"
    if telegram is None:
        return "preview"
    repository.mark_notification_unknown(key)
    payload = json.loads(row["payload"])
    try:
        message_id = telegram.send_message(chat_id, payload["text"], payload["reply_markup"])
    except TelegramRejectedRequest:
        repository.mark_notification_pending(key)
        return "failed"
    except Exception:
        return "unknown"
    repository.mark_notification_sent(key, message_id)
    return "sent"
