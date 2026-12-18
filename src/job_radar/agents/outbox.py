"""Exactly-once-or-visible Telegram delivery for agent messages.

Reuses ``notification_outbox`` semantics from the daily digest: the payload is
reserved before the remote call; a crash during the call leaves ``unknown`` so
nothing is blindly resent.
"""

import hashlib
import json
from datetime import datetime, timezone

AGENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_seen (
    agent TEXT NOT NULL,
    item_id TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (agent, item_id)
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_schema(repository) -> None:
    repository.connection.executescript(AGENT_SCHEMA)
    repository.connection.commit()


def chat_hash(chat_id: str) -> str:
    return hashlib.sha256(str(chat_id).encode()).hexdigest()[:16]


def seen(repository, agent: str, item_id: str) -> bool:
    return bool(
        repository.connection.execute(
            "SELECT 1 FROM agent_seen WHERE agent=? AND item_id=?", (agent, item_id)
        ).fetchone()
    )


def mark_seen(repository, agent: str, item_id: str, result: str = "") -> None:
    repository.connection.execute(
        "INSERT OR IGNORE INTO agent_seen VALUES (?, ?, ?, ?)", (agent, item_id, result, now())
    )
    repository.connection.commit()


def last_seen_at(repository, agent: str) -> str | None:
    row = repository.connection.execute(
        "SELECT MAX(created_at) FROM agent_seen WHERE agent=?", (agent,)
    ).fetchone()
    return row[0] if row else None


def send_once(repository, telegram, chat_id, key, text, reply_markup=None) -> str:
    """Return sent | already_sent | already_unknown | failed | unknown | preview."""
    from job_radar.telegram import TelegramRejectedRequest

    with repository.connection:
        repository.connection.execute(
            "INSERT OR IGNORE INTO notification_outbox(notification_key,payload,updated_at) "
            "VALUES (?, ?, ?)",
            (
                key,
                json.dumps({"text": text[:4000], "reply_markup": reply_markup}, ensure_ascii=False),
                now(),
            ),
        )
    row = repository.connection.execute(
        "SELECT * FROM notification_outbox WHERE notification_key=?", (key,)
    ).fetchone()
    if row["status"] == "sent":
        return "already_sent"
    if row["status"] == "unknown":
        return "already_unknown"
    if telegram is None:
        return "preview"
    repository.connection.execute(
        "UPDATE notification_outbox SET status='unknown', updated_at=? WHERE notification_key=?",
        (now(), key),
    )
    repository.connection.commit()
    payload = json.loads(row["payload"])
    try:
        message_id = telegram.send_message(chat_id, payload["text"], payload["reply_markup"])
    except TelegramRejectedRequest:
        repository.connection.execute(
            "UPDATE notification_outbox SET status='pending' WHERE notification_key=?", (key,)
        )
        repository.connection.commit()
        return "failed"
    except Exception:
        return "unknown"
    repository.connection.execute(
        "UPDATE notification_outbox SET status='sent', message_id=?, updated_at=? "
        "WHERE notification_key=?",
        (message_id, now(), key),
    )
    repository.connection.commit()
    return "sent"
