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

        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS images (request_id TEXT NOT NULL, message_id INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(request_id,message_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS messages (chat_id INTEGER, message_id INTEGER, user_id INTEGER, text TEXT, created REAL, PRIMARY KEY(chat_id,message_id))"
            )
            columns = {r[1] for r in db.execute("PRAGMA table_info(requests)")}
            if "target_task" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN target_task TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS requests_user ON requests(user_id,created)")

    def accept_message(self, message, transcript="", *, existing_id=None, status="receiving"):
        """Commit the receipt with recoverable request state before any network awaits."""
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            inserted = db.execute(
                "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?)",
                (
                    message.chat.id,
                    message.message_id,
                    message.from_user.id,
                    message.text or message.caption or "",
                    now,
                ),
            ).rowcount
            if not inserted:
                return None
            if existing_id:
                row = db.execute(
                    "SELECT * FROM requests WHERE id=? AND user_id=? AND chat_id=? AND status IN ('awaiting_context','proposed')",
                    (existing_id, message.from_user.id, message.chat.id),
                ).fetchone()
                if not row:
                    raise ValueError("Request no longer accepts context")
                if status is not None:
                    db.execute(
                        "UPDATE requests SET transcript=?,status=?,target_task=NULL,error=NULL,updated=? WHERE id=?",
                        (transcript, status, now, existing_id),
                    )
                return existing_id
            rid = uuid.uuid4().hex[:20]
            inserted = db.execute(
                "INSERT OR IGNORE INTO requests (id,user_id,chat_id,message_id,status,transcript,created,updated) VALUES (?,?,?,?,?,?,?,?)",
                (
                    rid,
                    message.from_user.id,
                    message.chat.id,
                    message.message_id,
                    status or "receiving",
                    transcript,
                    now,
                    now,
                ),
            ).rowcount
            return rid if inserted else None

    def latest(self, user_id, chat_id, status):
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM requests WHERE user_id=? AND chat_id=? AND status=? ORDER BY created DESC LIMIT 1",
                (user_id, chat_id, status),
            ).fetchone()
            return dict(row) if row else None

    def add_image(self, rid, message_id, data):
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO images VALUES (?,?,?)", (rid, message_id, data))

    def images(self, rid):
        with self.connect() as db:
            return [
                row[0]
                for row in db.execute(
                    "SELECT data FROM images WHERE request_id=? ORDER BY message_id", (rid,)
                )
            ]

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
            "target_task",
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
            db.execute(
                "UPDATE requests SET status='proposed' WHERE status='checking' AND target_task IS NOT NULL"
            )
            db.execute("UPDATE requests SET status='queued' WHERE status IN ('planning','checking')")
            db.execute(
                "UPDATE requests SET status='failed',error='Перезапуск во время приёма; отправьте сообщение заново' WHERE status='receiving'"
            )

    def save_proposal(self, rid, proposal, digest):
        self.patch(
            rid,
            proposal=json.dumps(proposal, ensure_ascii=False),
            rules_hash=digest,
            proposal_token=uuid.uuid4().hex[:10],
            status="proposed",
        )
