"""Read imported Telegram history locally without connecting to Telegram or AI."""

import argparse
import sqlite3
import sys
from pathlib import Path


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Show text stored in a history database.")
    parser.add_argument("--db", type=Path, required=True, help="Imported SQLite database path.")
    parser.add_argument("--chat", type=int, help="Restrict results to one Telegram group ID.")
    parser.add_argument("--topic", type=int, help="Restrict results to one topic ID.")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--voices", action="store_true", help="Show all voice transcripts (default).")
    selection.add_argument("--all", action="store_true", help="Show all saved text and voice transcripts.")
    selection.add_argument("--message-id", type=int, help="Show one original Telegram message.")
    return parser.parse_args(argv)


def read_messages(db_file, *, chat_id=None, topic_id=None, voice_only=True, message_id=None):
    path = Path(db_file).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Database not found: {path}")
    filters = []
    params = []
    if chat_id is not None:
        filters.append("chat_id = ?")
        params.append(chat_id)
    if topic_id is not None:
        filters.append("COALESCE(topic_id, 0) = ?")
        params.append(topic_id)
    if message_id is not None:
        filters.append("message_id = ?")
        params.append(message_id)
    elif voice_only:
        filters.append("source IN (?, ?)")
        params.extend(("telethon-history-voice-google", "telethon-history-voice-ai"))
    where = " WHERE " + " AND ".join(filters) if filters else ""
    sql = (
        "SELECT chat_id, group_name, topic_id, message_id, date, source, message "
        "FROM messages" + where +
        " ORDER BY group_name, chat_id, COALESCE(topic_id, 0), "
        "COALESCE(sent_at, date), message_id"
    )
    # Read-only URI prevents accidentally creating an empty database.
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def main(argv=None):
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        rows = read_messages(
            args.db,
            chat_id=args.chat,
            topic_id=args.topic,
            voice_only=not args.all and args.message_id is None,
            message_id=args.message_id,
        )
    except (FileNotFoundError, sqlite3.Error) as error:
        raise SystemExit(str(error))
    if not rows:
        print("پیامی با این مشخصات در دیتابیس پیدا نشد.")
        return
    print(f"تعداد پیام‌ها: {len(rows)}")
    for chat_id, group_name, topic_id, message_id, date, source, message in rows:
        print()
        print(f"گروه: {group_name} ({chat_id}) | تاپیک: {topic_id or 0} | پیام: {message_id}")
        print(f"تاریخ: {date or 'نامشخص'} | منبع: {source or 'نامشخص'}")
        print(message)


if __name__ == "__main__":
    main()
