"""Shared SQLite storage used by the bot and the Telethon history importer."""

import json
import sqlite3
import unicodedata
from pathlib import Path
from contextlib import closing
from datetime import datetime, timezone

from hamyar_bot.core.paths import configured_path, data_path


DB_FILE = str(configured_path("MESSAGES_DB_FILE", data_path("messages.db")))


def _connect(db_file=DB_FILE):
    if str(db_file) != ":memory:":
        Path(db_file).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_file, timeout=30)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=30000")
    connection.create_function(
        "has_report_content", 1,
        lambda value: int(any(char.isalnum() for char in (value or ""))),
        deterministic=True,
    )
    return connection


def init_db(db_file=DB_FILE):
    """Create the database and migrate databases created by the old bot."""
    with closing(_connect(db_file)) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                group_name TEXT,
                topic_id INTEGER,
                date TEXT,
                sender TEXT,
                message TEXT
            )
            """
        )

        existing = {
            row[1] for row in connection.execute("PRAGMA table_info(messages)")
        }
        additions = {
            "chat_id": "INTEGER",
            "message_id": "INTEGER",
            "reply_to_message_id": "INTEGER",
            "sender_id": "INTEGER",
            "sent_at": "TEXT",
            "source": "TEXT",
        }
        for column, column_type in additions.items():
            if column not in existing:
                connection.execute(
                    f"ALTER TABLE messages ADD COLUMN {column} {column_type}"
                )

        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_messages_chat_message
            ON messages(chat_id, message_id)
            WHERE chat_id IS NOT NULL AND message_id IS NOT NULL
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS ix_messages_chat_topic
            ON messages(chat_id, topic_id, sent_at)
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_settings (
                chat_id INTEGER NOT NULL,
                setting_key TEXT NOT NULL,
                setting_value TEXT NOT NULL,
                PRIMARY KEY (chat_id, setting_key)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS historical_voice_raw (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                raw_text TEXT NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS privacy_entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                entity_type TEXT NOT NULL,
                normalized_value TEXT NOT NULL,
                original_value TEXT NOT NULL,
                pseudonym TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                seen_count INTEGER NOT NULL DEFAULT 1,
                UNIQUE(chat_id, entity_type, normalized_value),
                UNIQUE(chat_id, pseudonym)
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS ix_privacy_entities_chat_type
            ON privacy_entities(chat_id, entity_type)
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS api_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                operation TEXT NOT NULL,
                chat_id INTEGER,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                estimated_cost_usd REAL NOT NULL DEFAULT 0,
                response_id TEXT UNIQUE
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS mind_map_profiles (
                chat_id INTEGER NOT NULL,
                topic_id INTEGER NOT NULL,
                profile_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, topic_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS command_snapshots (
                chat_id INTEGER NOT NULL,
                topic_id INTEGER NOT NULL,
                command_name TEXT NOT NULL,
                route_key TEXT NOT NULL,
                last_message_id INTEGER NOT NULL DEFAULT 0,
                result_text TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, topic_id, command_name, route_key)
            )
            """
        )
        connection.commit()


def save_message(
    *,
    chat_id,
    group_name,
    topic_id,
    message_id,
    reply_to_message_id,
    sender_id,
    sender,
    date,
    sent_at,
    message,
    source,
    db_file=DB_FILE,
):
    """Insert a message once. Returns True when a new row was written."""
    if not message or not message.strip():
        return False

    with closing(_connect(db_file)) as connection:
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO messages (
                chat_id, group_name, topic_id, message_id, reply_to_message_id,
                sender_id, sender, date, sent_at, message, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                group_name,
                topic_id or 0,
                message_id,
                reply_to_message_id,
                sender_id,
                sender,
                date,
                sent_at,
                message.strip(),
                source,
            ),
        )
        connection.commit()
        return cursor.rowcount > 0


def get_message_source(chat_id, message_id, db_file=DB_FILE):
    """Read the source of an already imported Telegram message, if any."""
    with closing(_connect(db_file)) as connection:
        row = connection.execute(
            "SELECT source FROM messages WHERE chat_id = ? AND message_id = ? LIMIT 1",
            (chat_id, message_id),
        ).fetchone()
    return row[0] if row else None


def get_historical_voice_raw(chat_id, message_id, db_file=DB_FILE):
    with closing(_connect(db_file)) as connection:
        row = connection.execute(
            "SELECT raw_text FROM historical_voice_raw WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        if row:
            return row[0]
        row = connection.execute(
            "SELECT message FROM messages WHERE chat_id = ? AND message_id = ? "
            "AND source = 'telethon-history-voice-google'",
            (chat_id, message_id),
        ).fetchone()
        return row[0] if row else None


def save_historical_voice_edited(chat_id, message_id, raw_text, edited_text, db_file=DB_FILE):
    """Atomically retain raw text and promote the AI edit for bot consumption."""
    if not raw_text.strip() or not edited_text.strip():
        return False
    with closing(_connect(db_file)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT source FROM messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        if not existing or existing[0] != "telethon-history-voice-google":
            connection.rollback()
            return False
        connection.execute(
            "INSERT OR IGNORE INTO historical_voice_raw(chat_id, message_id, raw_text) VALUES (?, ?, ?)",
            (chat_id, message_id, raw_text),
        )
        cursor = connection.execute(
            "UPDATE messages SET message = ?, source = 'telethon-history-voice-ai' "
            "WHERE chat_id = ? AND message_id = ? AND source = 'telethon-history-voice-google'",
            (edited_text.strip(), chat_id, message_id),
        )
        connection.commit()
        return cursor.rowcount > 0


def save_historical_voice_transcript(
    *, chat_id, group_name, topic_id, message_id, reply_to_message_id,
    sender_id, sender, date, sent_at, caption, transcript, db_file=DB_FILE,
):
    """Save an offline voice transcript once, retaining any existing caption."""
    transcript = transcript.strip()
    if not transcript:
        return False
    text = "\n\n".join(part for part in (caption.strip(), transcript) if part)
    source = "telethon-history-voice-google"
    with closing(_connect(db_file)) as connection:
        existing = connection.execute(
            "SELECT source FROM messages WHERE chat_id = ? AND message_id = ? LIMIT 1",
            (chat_id, message_id),
        ).fetchone()
        if existing and existing[0] != "telethon-history":
            return False
        if existing:
            cursor = connection.execute(
                """
                UPDATE messages SET message = ?, source = ?, topic_id = ?
                WHERE chat_id = ? AND message_id = ? AND source = 'telethon-history'
                """,
                (text, source, topic_id or 0, chat_id, message_id),
            )
        else:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO messages (
                    chat_id, group_name, topic_id, message_id, reply_to_message_id,
                    sender_id, sender, date, sent_at, message, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_id, group_name, topic_id or 0, message_id,
                    reply_to_message_id, sender_id, sender, date, sent_at,
                    text, source,
                ),
            )
        connection.commit()
        return cursor.rowcount > 0


def update_voice_transcript(*, chat_id, topic_id, message_id, sender_id, message, db_file=DB_FILE, edited=False):
    """Update the same original voice row, preferring a successful edited text."""
    if not message or not message.strip():
        return False
    with closing(_connect(db_file)) as connection:
        cursor = connection.execute(
            """
            UPDATE messages SET message = ?, source = ?
            WHERE chat_id = ? AND topic_id = ? AND message_id = ? AND sender_id = ?
              AND source IN ('bot-live-voice-local-raw', 'bot-live-voice-local-ai')
            """,
            (message.strip(), "bot-live-voice-local-ai" if edited else "bot-live-voice-local-raw",
             chat_id, topic_id or 0, message_id, sender_id),
        )
        connection.commit()
        return cursor.rowcount > 0


def load_messages(chat_id, topic_id=0, group_name=None, db_file=DB_FILE, exclude_sender_id=None,
                  exclude_unedited_voice=False, after_message_id=None,
                  content_only=False, before_message_id=None):
    """Load a chat/topic in chronological order, including legacy rows."""
    incremental_sql = (
        "AND message_id IS NOT NULL AND message_id > ?"
        if after_message_id is not None else ""
    )
    incremental_params = (int(after_message_id or 0),) if after_message_id is not None else ()
    if before_message_id is not None:
        incremental_sql += " AND (message_id IS NULL OR message_id <= ?)"
        incremental_params += (int(before_message_id),)
    if content_only:
        incremental_sql += " AND has_report_content(message) = 1"
    with closing(_connect(db_file)) as connection:
        if group_name is None:
            rows = connection.execute(
                f"""
                SELECT date, sender, message
                FROM messages
                WHERE chat_id = ? AND COALESCE(topic_id, 0) = ?
                  AND (? IS NULL OR sender_id IS NULL OR sender_id != ?)
                  AND (? = 0 OR COALESCE(source, '') NOT IN
                       ('bot-live-voice-local-raw', 'telethon-history-voice-google'))
                  {incremental_sql}
                ORDER BY COALESCE(sent_at, date), rowid
                """,
                (chat_id, topic_id or 0, exclude_sender_id, exclude_sender_id,
                 int(exclude_unedited_voice), *incremental_params),
            ).fetchall()
        else:
            rows = connection.execute(
                f"""
                SELECT date, sender, message
                FROM messages
                WHERE ((chat_id = ? AND COALESCE(topic_id, 0) = ?)
                   OR (chat_id IS NULL AND group_name = ? AND topic_id = ?))
                  AND (? IS NULL OR sender_id IS NULL OR sender_id != ?)
                  AND (? = 0 OR COALESCE(source, '') NOT IN
                       ('bot-live-voice-local-raw', 'telethon-history-voice-google'))
                  {incremental_sql}
                ORDER BY COALESCE(sent_at, date), rowid
                """,
                (chat_id, topic_id or 0, group_name, topic_id, exclude_sender_id,
                 exclude_sender_id, int(exclude_unedited_voice), *incremental_params),
            ).fetchall()
    return rows


def get_latest_message_id(
    chat_id, topic_id=0, db_file=DB_FILE, exclude_sender_id=None,
    exclude_unedited_voice=False,
):
    """Return the newest message id selected by the analysis-source rules."""
    with closing(_connect(db_file)) as connection:
        row = connection.execute(
            """
            SELECT COALESCE(MAX(message_id), 0)
            FROM messages
            WHERE chat_id = ? AND COALESCE(topic_id, 0) = ?
              AND (? IS NULL OR sender_id IS NULL OR sender_id != ?)
              AND (? = 0 OR COALESCE(source, '') NOT IN
                   ('bot-live-voice-local-raw', 'telethon-history-voice-google'))
            """,
            (
                chat_id, topic_id or 0, exclude_sender_id, exclude_sender_id,
                int(exclude_unedited_voice),
            ),
        ).fetchone()
    return int(row[0] or 0)


def get_command_snapshot(chat_id, topic_id, command_name, route_key, db_file=DB_FILE):
    """Load the previous successful output and its source-message checkpoint."""
    with closing(_connect(db_file)) as connection:
        row = connection.execute(
            """
            SELECT last_message_id, result_text, updated_at
            FROM command_snapshots
            WHERE chat_id = ? AND topic_id = ? AND command_name = ? AND route_key = ?
            """,
            (chat_id, topic_id or 0, command_name, route_key),
        ).fetchone()
    if row is None:
        return None
    return {
        "last_message_id": int(row[0] or 0),
        "result_text": row[1],
        "updated_at": row[2],
    }


def save_command_snapshot(
    chat_id, topic_id, command_name, route_key, last_message_id, result_text,
    db_file=DB_FILE,
):
    """Atomically replace a command's successful incremental state."""
    updated_at = datetime.now(timezone.utc).isoformat()
    with closing(_connect(db_file)) as connection:
        connection.execute(
            """
            INSERT INTO command_snapshots(
                chat_id, topic_id, command_name, route_key,
                last_message_id, result_text, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, topic_id, command_name, route_key)
            DO UPDATE SET
                last_message_id = excluded.last_message_id,
                result_text = excluded.result_text,
                updated_at = excluded.updated_at
            """,
            (
                chat_id, topic_id or 0, command_name, route_key,
                int(last_message_id or 0), str(result_text), updated_at,
            ),
        )
        connection.commit()


def set_chat_setting(chat_id, key, value, db_file=DB_FILE):
    with closing(_connect(db_file)) as connection:
        connection.execute(
            """
            INSERT INTO chat_settings(chat_id, setting_key, setting_value)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id, setting_key)
            DO UPDATE SET setting_value = excluded.setting_value
            """,
            (chat_id, key, str(value)),
        )
        connection.commit()


def get_chat_setting(chat_id, key, default=None, db_file=DB_FILE):
    with closing(_connect(db_file)) as connection:
        row = connection.execute(
            """
            SELECT setting_value FROM chat_settings
            WHERE chat_id = ? AND setting_key = ?
            """,
            (chat_id, key),
        ).fetchone()
    return row[0] if row else default


def load_privacy_name_hints(chat_id, db_file=DB_FILE):
    """Return locally known sender names and registered forum-topic titles."""
    with closing(_connect(db_file)) as connection:
        senders = connection.execute(
            "SELECT DISTINCT sender FROM messages WHERE chat_id = ? AND sender IS NOT NULL",
            (chat_id,),
        ).fetchall()
        registered = connection.execute(
            """SELECT setting_value FROM chat_settings
               WHERE chat_id = ? AND (setting_key LIKE 'privacy_topic_name:%'
                                      OR setting_key LIKE 'privacy_name:%')""",
            (chat_id,),
        ).fetchall()
    return [row[0] for row in senders], [row[0] for row in registered]


def _normalize_private_value(value):
    normalized = unicodedata.normalize("NFKC", value or "")
    normalized = normalized.replace("ي", "ی").replace("ك", "ک")
    return " ".join(normalized.casefold().split())


def get_or_create_privacy_alias(
    chat_id,
    entity_type,
    original_value,
    alias_label,
    db_file=DB_FILE,
):
    """Return a stable chat-scoped pseudonym while keeping the mapping local."""
    normalized_value = _normalize_private_value(original_value)
    if not normalized_value:
        raise ValueError("Cannot pseudonymize an empty value")

    now = datetime.now(timezone.utc).isoformat()
    connection = _connect(db_file)
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT pseudonym FROM privacy_entities
            WHERE chat_id = ? AND entity_type = ? AND normalized_value = ?
            """,
            (chat_id, entity_type, normalized_value),
        ).fetchone()
        if row:
            connection.execute(
                """
                UPDATE privacy_entities
                SET last_seen_at = ?, seen_count = seen_count + 1
                WHERE chat_id = ? AND entity_type = ? AND normalized_value = ?
                """,
                (now, chat_id, entity_type, normalized_value),
            )
            connection.commit()
            return row[0]

        sequence = connection.execute(
            """
            SELECT COUNT(*) + 1 FROM privacy_entities
            WHERE chat_id = ? AND entity_type = ?
            """,
            (chat_id, entity_type),
        ).fetchone()[0]
        pseudonym = f"[{alias_label}-{sequence:03d}]"
        connection.execute(
            """
            INSERT INTO privacy_entities (
                chat_id, entity_type, normalized_value, original_value,
                pseudonym, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                entity_type,
                normalized_value,
                original_value.strip(),
                pseudonym,
                now,
                now,
            ),
        )
        connection.commit()
        return pseudonym
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def record_private_entity(
    chat_id,
    entity_type,
    original_value,
    alias_label,
    db_file=DB_FILE,
):
    """Persist a locally extracted entity and return its stable local alias."""
    return get_or_create_privacy_alias(
        chat_id=chat_id,
        entity_type=entity_type,
        original_value=original_value,
        alias_label=alias_label,
        db_file=db_file,
    )


def restore_privacy_aliases(text, chat_id, db_file=DB_FILE):
    """Restore locally stored aliases for display inside the Telegram group."""
    if not text:
        return text
    with closing(_connect(db_file)) as connection:
        rows = connection.execute(
            """
            SELECT pseudonym, original_value
            FROM privacy_entities
            WHERE chat_id = ?
            ORDER BY LENGTH(pseudonym) DESC
            """,
            (chat_id,),
        ).fetchall()
    from hamyar_bot.privacy.aliases import restore_display_aliases

    return restore_display_aliases(text, rows)


def record_api_usage(
    *,
    provider,
    model,
    operation,
    chat_id,
    input_tokens,
    cached_input_tokens,
    output_tokens,
    reasoning_tokens,
    estimated_cost_usd,
    response_id=None,
    db_file=DB_FILE,
):
    """Persist per-response token usage locally for future cost reporting."""
    with closing(_connect(db_file)) as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO api_usage (
                recorded_at, provider, model, operation, chat_id,
                input_tokens, cached_input_tokens, output_tokens,
                reasoning_tokens, estimated_cost_usd, response_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now(timezone.utc).isoformat(),
                provider,
                model,
                operation,
                chat_id,
                int(input_tokens or 0),
                int(cached_input_tokens or 0),
                int(output_tokens or 0),
                int(reasoning_tokens or 0),
                float(estimated_cost_usd or 0),
                response_id,
            ),
        )
        connection.commit()


def get_api_usage_summary(chat_id=None, db_file=DB_FILE):
    """Return locally recorded usage totals (tracking starts after deployment)."""
    where = "WHERE chat_id = ?" if chat_id is not None else ""
    params = (chat_id,) if chat_id is not None else ()
    with closing(_connect(db_file)) as connection:
        row = connection.execute(
            f"""
            SELECT COUNT(*), COALESCE(SUM(input_tokens), 0),
                   COALESCE(SUM(cached_input_tokens), 0),
                   COALESCE(SUM(output_tokens), 0),
                   COALESCE(SUM(reasoning_tokens), 0),
                   COALESCE(SUM(estimated_cost_usd), 0)
            FROM api_usage
            {where}
            """,
            params,
        ).fetchone()
    return {
        "requests": row[0],
        "input_tokens": row[1],
        "cached_input_tokens": row[2],
        "output_tokens": row[3],
        "reasoning_tokens": row[4],
        "estimated_cost_usd": row[5],
    }


def get_provider_usage_since(provider, since_utc_iso, db_file=DB_FILE):
    """Return global provider usage since an ISO-8601 UTC boundary."""
    with closing(_connect(db_file)) as connection:
        row = connection.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(estimated_cost_usd), 0)
            FROM api_usage
            WHERE provider = ? AND recorded_at >= ?
            """,
            (provider, since_utc_iso),
        ).fetchone()
    return {
        "requests": int(row[0] or 0),
        "estimated_cost_usd": float(row[1] or 0),
    }


def load_mind_map_profile(chat_id, topic_id, db_file=DB_FILE):
    """Load the latest locally cached profile for one Telegram topic."""
    with closing(_connect(db_file)) as connection:
        row = connection.execute(
            """
            SELECT profile_json
            FROM mind_map_profiles
            WHERE chat_id = ? AND topic_id = ?
            """,
            (chat_id, int(topic_id or 0)),
        ).fetchone()
    if row is None:
        return {}
    try:
        value = json.loads(row[0])
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def save_mind_map_profile(chat_id, topic_id, profile, db_file=DB_FILE):
    """Persist a pseudonymized profile locally without losing topic scope."""
    payload = json.dumps(profile, ensure_ascii=False)
    with closing(_connect(db_file)) as connection:
        connection.execute(
            """
            INSERT INTO mind_map_profiles (chat_id, topic_id, profile_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id, topic_id) DO UPDATE SET
                profile_json = excluded.profile_json,
                updated_at = excluded.updated_at
            """,
            (
                chat_id,
                int(topic_id or 0),
                payload,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        connection.commit()


def record_openai_response_usage(
    response,
    *,
    model,
    operation,
    chat_id,
    input_cost_per_million=2.0,
    cached_input_cost_per_million=0.2,
    output_cost_per_million=10.0,
    db_file=DB_FILE,
):
    """Extract Responses API usage and store an estimated standard-tier cost."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    input_details = getattr(usage, "input_tokens_details", None)
    output_details = getattr(usage, "output_tokens_details", None)
    cached_tokens = int(getattr(input_details, "cached_tokens", 0) or 0)
    reasoning_tokens = int(getattr(output_details, "reasoning_tokens", 0) or 0)
    regular_input_tokens = max(0, input_tokens - cached_tokens)
    estimated_cost = (
        regular_input_tokens * float(input_cost_per_million)
        + cached_tokens * float(cached_input_cost_per_million)
        + output_tokens * float(output_cost_per_million)
    ) / 1_000_000
    record_api_usage(
        provider="openai",
        model=model,
        operation=operation,
        chat_id=chat_id,
        input_tokens=input_tokens,
        cached_input_tokens=cached_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        estimated_cost_usd=estimated_cost,
        response_id=getattr(response, "id", None),
        db_file=db_file,
    )
