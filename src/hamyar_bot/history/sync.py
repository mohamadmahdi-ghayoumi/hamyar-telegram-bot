"""Merge one approved local history group into Hadi's server database over SSH."""

import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path


SERVER_APP_DIR = "/home/r00t/hamyar-bot"
MESSAGE_COLUMNS = (
    "group_name", "topic_id", "date", "sender", "message", "chat_id",
    "message_id", "reply_to_message_id", "sender_id", "sent_at", "source",
)


def _run(command, *, input_text=None, timeout=90):
    for attempt in range(3):
        result = subprocess.run(
            command, input=input_text, text=True, encoding="utf-8",
            capture_output=True, timeout=timeout, check=False,
        )
        if result.returncode == 0:
            return result.stdout.strip()
        if result.returncode == 255 and attempt < 2:
            time.sleep(5 * (attempt + 1))
            continue
        # Do not include command arguments or document contents in bot replies.
        detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "no details"
        raise RuntimeError(f"History server transfer failed ({result.returncode}): {detail[:250]}")


def make_group_snapshot(source_db, target_db, chat_id):
    """Copy only the selected group's messages; never upload other local groups."""
    source_uri = Path(source_db).resolve().as_uri() + "?mode=ro"
    columns = ", ".join(MESSAGE_COLUMNS)
    with closing(sqlite3.connect(target_db, uri=True)) as connection:
        connection.execute("ATTACH DATABASE ? AS origin", (source_uri,))
        connection.execute(
            f"CREATE TABLE messages AS SELECT {columns} FROM origin.messages WHERE chat_id = ?",
            (chat_id,),
        )
        count = connection.execute("SELECT count(1) FROM messages").fetchone()[0]
        connection.commit()
    return count


def _remote_import_script(stage_name, chat_id):
    # stage_name is generated locally, not taken from Telegram messages.
    return f'''
import json, os, sqlite3
app={SERVER_APP_DIR!r}
stage=os.path.join(app,{stage_name!r})
target=os.path.join(app,'data','messages.db')
chat_id={int(chat_id)!r}
if os.path.realpath(app)!={SERVER_APP_DIR!r} or not os.path.isfile(stage) or not os.path.isfile(target):
    raise SystemExit('Unexpected Hadi application path')
os.chmod(stage,0o600)
db=sqlite3.connect(target,timeout=30)
db.execute('pragma busy_timeout=30000')
db.execute('attach database ? as hist',(stage,))
source_count=db.execute('select count(1) from hist.messages').fetchone()[0]
wrong_group=db.execute('select count(1) from hist.messages where chat_id != ? or chat_id is null',(chat_id,)).fetchone()[0]
wrong_source=db.execute("select count(1) from hist.messages where source not in ('telethon-history','telethon-history-voice-google','telethon-history-voice-ai')").fetchone()[0]
if wrong_group or wrong_source:
    raise SystemExit('Staged history failed group/source validation')
missing=db.execute('select count(1) from hist.messages h left join main.messages m on m.chat_id=h.chat_id and m.message_id=h.message_id where m.message_id is null').fetchone()[0]
upgrades=db.execute("select count(1) from hist.messages h join main.messages m on m.chat_id=h.chat_id and m.message_id=h.message_id where h.source='telethon-history-voice-ai' and m.source='telethon-history-voice-google'").fetchone()[0]
backup=None
inserted=0
upgraded=0
if missing or upgrades:
    backup=os.path.join(app,'data','messages.db.before-history-'+{stage_name!r}.split('.')[0]+'.bak')
    if os.path.exists(backup): raise SystemExit('Backup target already exists')
    destination=sqlite3.connect(backup)
    try:
        db.backup(destination,name='main')
    finally:
        destination.close()
    os.chmod(backup,0o600)
    db.execute('begin immediate')
    try:
        cursor=db.execute('insert or ignore into main.messages ({", ".join(MESSAGE_COLUMNS)}) select {", ".join(MESSAGE_COLUMNS)} from hist.messages where chat_id=?',(chat_id,))
        inserted=cursor.rowcount
        cursor=db.execute("update main.messages set message=(select h.message from hist.messages h where h.chat_id=main.messages.chat_id and h.message_id=main.messages.message_id), source='telethon-history-voice-ai' where chat_id=? and source='telethon-history-voice-google' and exists(select 1 from hist.messages h where h.chat_id=main.messages.chat_id and h.message_id=main.messages.message_id and h.source='telethon-history-voice-ai')",(chat_id,))
        upgraded=cursor.rowcount
        db.commit()
    except BaseException:
        db.rollback()
        raise
remaining=db.execute('select count(1) from hist.messages h left join main.messages m on m.chat_id=h.chat_id and m.message_id=h.message_id where m.message_id is null').fetchone()[0]
integrity=db.execute('pragma main.quick_check').fetchone()[0]
total=db.execute('select count(1) from main.messages where chat_id=?',(chat_id,)).fetchone()[0]
db.close()
if remaining or integrity!='ok': raise SystemExit('Post-merge database verification failed')
print(json.dumps({{'source_count':source_count,'inserted':inserted,'upgraded':upgraded,'existing':source_count-inserted,'server_group_total':total,'backup':backup}},ensure_ascii=False))
'''


def sync_group_to_server(source_db, chat_id, ssh_target):
    """Return counts after an idempotent, backed-up merge into the bot database."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9.-]+", ssh_target or ""):
        raise ValueError("HISTORY_SERVER_SSH_TARGET is missing or invalid")
    if chat_id >= 0:
        raise ValueError("A numeric Telegram group ID is required")
    stage_name = "history_" + uuid.uuid4().hex + ".db"
    remote_stage = SERVER_APP_DIR + "/" + stage_name
    ssh_options = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    with tempfile.TemporaryDirectory(prefix="hamyar-history-") as temporary_dir:
        snapshot = Path(temporary_dir) / stage_name
        local_count = make_group_snapshot(source_db, snapshot, chat_id)
        if local_count == 0:
            return {"source_count": 0, "inserted": 0, "upgraded": 0, "existing": 0, "server_group_total": 0, "backup": None}
        uploaded = False
        try:
            uploaded = True
            _run(["scp", "-q", *ssh_options, str(snapshot), f"{ssh_target}:{remote_stage}"], timeout=90)
            time.sleep(5)
            output = _run(
                ["ssh", *ssh_options, ssh_target, "python3", "-"],
                input_text=_remote_import_script(stage_name, chat_id), timeout=90,
            )
            return json.loads(output.splitlines()[-1])
        finally:
            if uploaded:
                cleanup = (
                    "import os\n"
                    f"p={remote_stage!r}\n"
                    f"assert os.path.realpath(p)==p and os.path.dirname(p)=={SERVER_APP_DIR!r}\n"
                    "if os.path.isfile(p): os.unlink(p)\n"
                )
                try:
                    _run(["ssh", *ssh_options, ssh_target, "python3", "-"], input_text=cleanup, timeout=30)
                except (RuntimeError, subprocess.TimeoutExpired):
                    # The stage contains only this approved chat; log/alert at caller.
                    pass


def merge_group_locally(source_db, server_db, chat_id):
    """Merge one history group when companion and bot run on the same host."""
    if chat_id >= 0:
        raise ValueError("A numeric Telegram group ID is required")
    source = Path(source_db).resolve(strict=True)
    target = Path(server_db).resolve(strict=True)
    if source == target:
        raise ValueError("History and bot databases must be separate")
    if not source.is_file() or not target.is_file():
        raise ValueError("History and bot database files are required")
    columns = ", ".join(MESSAGE_COLUMNS)
    backup = None
    with closing(sqlite3.connect(str(target), timeout=30, uri=True)) as db:
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("ATTACH DATABASE ? AS hist", (source.as_uri() + "?mode=ro",))
        source_count = db.execute(
            "SELECT count(1) FROM hist.messages WHERE chat_id=?", (chat_id,)
        ).fetchone()[0]
        wrong_source = db.execute(
            "SELECT count(1) FROM hist.messages WHERE chat_id=? "
            "AND source NOT IN ('telethon-history','telethon-history-voice-google','telethon-history-voice-ai')",
            (chat_id,),
        ).fetchone()[0]
        if wrong_source:
            raise ValueError("History source validation failed")
        missing = db.execute(
            "SELECT count(1) FROM hist.messages h LEFT JOIN main.messages m "
            "ON m.chat_id=h.chat_id AND m.message_id=h.message_id "
            "WHERE h.chat_id=? AND m.message_id IS NULL", (chat_id,),
        ).fetchone()[0]
        upgrades = db.execute(
            "SELECT count(1) FROM hist.messages h JOIN main.messages m "
            "ON m.chat_id=h.chat_id AND m.message_id=h.message_id "
            "WHERE h.chat_id=? AND h.source='telethon-history-voice-ai' "
            "AND m.source='telethon-history-voice-google'", (chat_id,),
        ).fetchone()[0]
        inserted = upgraded = 0
        if missing or upgrades:
            backup = target.with_name(
                target.name + ".before-history-" + uuid.uuid4().hex + ".bak"
            )
            with closing(sqlite3.connect(backup)) as destination:
                db.backup(destination, name="main")
            os.chmod(backup, 0o600)
            db.execute("BEGIN IMMEDIATE")
            try:
                inserted = db.execute(
                    f"INSERT OR IGNORE INTO main.messages ({columns}) "
                    f"SELECT {columns} FROM hist.messages WHERE chat_id=?", (chat_id,),
                ).rowcount
                upgraded = db.execute(
                    "UPDATE main.messages SET message=(SELECT h.message FROM hist.messages h "
                    "WHERE h.chat_id=main.messages.chat_id AND h.message_id=main.messages.message_id), "
                    "source='telethon-history-voice-ai' WHERE chat_id=? "
                    "AND source='telethon-history-voice-google' AND EXISTS "
                    "(SELECT 1 FROM hist.messages h WHERE h.chat_id=main.messages.chat_id "
                    "AND h.message_id=main.messages.message_id AND h.source='telethon-history-voice-ai')",
                    (chat_id,),
                ).rowcount
                db.commit()
            except BaseException:
                db.rollback()
                raise
        if db.execute("PRAGMA main.quick_check").fetchone()[0] != "ok":
            raise RuntimeError("Bot database integrity check failed")
        total = db.execute(
            "SELECT count(1) FROM main.messages WHERE chat_id=?", (chat_id,)
        ).fetchone()[0]
    return {
        "source_count": source_count, "inserted": inserted,
        "upgraded": upgraded, "existing": source_count - inserted,
        "server_group_total": total, "backup": str(backup) if backup else None,
    }


def get_local_voice_text(chat_id, message_id, server_db):
    """Read a stored voice without SSH when both services share the bot DB."""
    if chat_id >= 0 or message_id <= 0:
        raise ValueError("A group ID and original voice message ID are required")
    path = Path(server_db).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT message FROM messages WHERE chat_id=? AND message_id=? "
            "AND source IN ('telethon-history-voice-google', "
            "'telethon-history-voice-ai', 'bot-live-voice-local-raw', 'bot-live-voice-local-ai') LIMIT 1",
            (chat_id, message_id),
        ).fetchone()
    return row[0] if row else None


def get_server_voice_text(chat_id, message_id, ssh_target):
    """Read one voice transcript from Hadi's server DB; return None if absent."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9.-]+", ssh_target or ""):
        raise ValueError("HISTORY_SERVER_SSH_TARGET is missing or invalid")
    if chat_id >= 0 or message_id <= 0:
        raise ValueError("A group ID and original voice message ID are required")
    script = f'''
import json,sqlite3
p={SERVER_APP_DIR + '/data/messages.db'!r}
c=sqlite3.connect('file:'+p+'?mode=ro',uri=True)
r=c.execute("select message from messages where chat_id=? and message_id=? and source in ('telethon-history-voice-google','telethon-history-voice-ai','bot-live-voice-local-raw','bot-live-voice-local-ai') limit 1",({int(chat_id)!r},{int(message_id)!r})).fetchone()
c.close()
print(json.dumps({{'text':r[0] if r else None}},ensure_ascii=False))
'''
    options = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    output = _run(["ssh", *options, ssh_target, "python3", "-"], input_text=script, timeout=45)
    return json.loads(output.splitlines()[-1])["text"]
