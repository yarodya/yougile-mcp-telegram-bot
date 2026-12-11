import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_name TEXT,
                language_code TEXT, created REAL NOT NULL, updated REAL NOT NULL)""")

            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL, status TEXT NOT NULL, transcript TEXT NOT NULL DEFAULT '',
                proposal TEXT, rules_hash TEXT, rules_read_hash TEXT, evidence TEXT, proposal_token TEXT, choice INTEGER, result TEXT, error TEXT,
                created REAL NOT NULL, updated REAL NOT NULL,
                UNIQUE(chat_id, message_id))""")

    def save_user(self, user):
        now = time.time()
        with self.connect() as db:
            db.execute(
                """INSERT INTO users VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                username=excluded.username, first_name=excluded.first_name,
                last_name=excluded.last_name, language_code=excluded.language_code, updated=excluded.updated""",
                (user.id, user.username, user.first_name, user.last_name, user.language_code, now, now),
            )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self, user_id: int, chat_id: int, message_id: int, transcript="") -> str | None:
        rid = uuid.uuid4().hex[:20]
        with self.connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO requests (id,user_id,chat_id,message_id,status,transcript,created,updated) VALUES (?,?,?,?,?,?,?,?)",
                (rid, user_id, chat_id, message_id, "receiving", transcript, time.time(), time.time()),
            ).rowcount
        return rid if inserted else None

    def get(self, rid):
        with self.connect() as db:
            row = db.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
            return dict(row) if row else None

    def patch(self, rid, **fields):
        allowed = {
            "status",
            "transcript",
            "proposal",
            "rules_hash",
            "choice",
            "result",
            "error",
            "evidence",
            "proposal_token",
            "rules_read_hash",
        }
        if not fields.keys() <= allowed:
            raise ValueError("Unsupported fields")
        fields["updated"] = time.time()
        with self.connect() as db:
            db.execute(
                f"UPDATE requests SET {','.join(f'{key}=?' for key in fields)} WHERE id=?",
                (*fields.values(), rid),
            )

    def claim(self, rid, user_id, old, new, choice=None, token=None) -> bool:
        condition = " AND proposal_token=?" if token is not None else ""
        values = (new, choice, time.time(), rid, user_id, old)
        if token is not None:
            values += (token,)
        with self.connect() as db:
            return bool(
                db.execute(
                    "UPDATE requests SET status=?,choice=?,updated=? WHERE id=? AND user_id=? AND status=?"
                    + condition,
                    values,
                ).rowcount
            )

    def pending(self):
        with self.connect() as db:
            return [
                dict(r) for r in db.execute("SELECT * FROM requests WHERE status='queued' ORDER BY created")
            ]

    def recover(self):
        # A write may have reached YouGile; never replay it automatically.
        with self.connect() as db:
            db.execute(
                "UPDATE requests SET status='uncertain',error='Перезапуск во время записи; проверьте YouGile перед повтором' WHERE status='writing'"
            )
            db.execute("UPDATE requests SET status='queued' WHERE status IN ('planning','checking')")
            db.execute(
                "UPDATE requests SET status='failed',error='Перезапуск во время загрузки аудио; отправьте сообщение заново' WHERE status='receiving'"
            )

    def save_proposal(self, rid, proposal, digest):
        self.patch(
            rid,
            proposal=json.dumps(proposal, ensure_ascii=False),
            rules_hash=digest,
            proposal_token=uuid.uuid4().hex[:10],
            status="proposed",
        )
