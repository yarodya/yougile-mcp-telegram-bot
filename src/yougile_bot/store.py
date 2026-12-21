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
            db.execute("""CREATE TABLE IF NOT EXISTS image_intakes (
                chat_id INTEGER, message_id INTEGER, request_id TEXT NOT NULL,
                previous_status TEXT, PRIMARY KEY(chat_id,message_id))""")
            columns = {r[1] for r in db.execute("PRAGMA table_info(requests)")}
            if "target_task" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN target_task TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS requests_user ON requests(user_id,created)")

    def accept_message(self, message, transcript="", *, existing_id=None, status="receiving"):
        """Commit the receipt with recoverable request state before any network awaits."""
        if status not in {"receiving_context", "collecting", "queued", "receiving", "receiving_image"}:
            raise ValueError("Unsupported intake state")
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
            if status == "receiving_image" and not existing_id:
                prior = db.execute(
                    "SELECT id FROM requests WHERE chat_id=? AND message_id=? AND user_id=? AND status='failed'",
                    (message.chat.id, message.message_id, message.from_user.id),
                ).fetchone()
                existing_id = prior["id"] if prior else None
            previous_status = None
            if existing_id:
                row = db.execute(
                    "SELECT * FROM requests WHERE id=? AND user_id=? AND chat_id=? AND status IN ('collecting','awaiting_context','proposed','failed')",
                    (existing_id, message.from_user.id, message.chat.id),
                ).fetchone()
                if not row:
                    raise ValueError("Request no longer accepts context")
                previous_status = row["status"]
                if status in ("receiving_image", "receiving_context"):
                    db.execute(
                        "UPDATE requests SET status=?,updated=? WHERE id=?", (status, now, existing_id)
                    )
                else:
                    db.execute(
                        "UPDATE requests SET transcript=?,status=?,target_task=NULL,error=NULL,updated=? WHERE id=?",
                        (transcript, status, now, existing_id),
                    )
                rid = existing_id
            else:
                rid = uuid.uuid4().hex[:20]
                inserted = db.execute(
                    "INSERT OR IGNORE INTO requests (id,user_id,chat_id,message_id,status,transcript,created,updated) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        rid,
                        message.from_user.id,
                        message.chat.id,
                        message.message_id,
                        status,
                        transcript,
                        now,
                        now,
                    ),
                ).rowcount
                if not inserted:
                    return None
            if status == "receiving_image":
                db.execute(
                    "INSERT INTO image_intakes VALUES (?,?,?,?)",
                    (message.chat.id, message.message_id, rid, previous_status),
                )
            return rid

    def finish_image(self, rid, message_id, data, *, transcript, status, target_task=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute(
                "SELECT * FROM image_intakes WHERE request_id=? AND message_id=?", (rid, message_id)
            ).fetchone()
            if not pending:
                raise ValueError("Image intake is no longer active")
            db.execute("INSERT INTO images VALUES (?,?,?)", (rid, message_id, data))
            db.execute(
                "UPDATE requests SET transcript=?,status=?,target_task=?,error=NULL,updated=? WHERE id=? AND status='receiving_image'",
                (transcript, status, target_task, time.time(), rid),
            )
            db.execute("DELETE FROM image_intakes WHERE request_id=? AND message_id=?", (rid, message_id))

    @staticmethod
    def _abort_image(db, pending):
        db.execute(
            "UPDATE requests SET status=?,error=?,updated=? WHERE id=? AND status='receiving_image'",
            (
                pending["previous_status"] or "failed",
                "Изображение не было сохранено. Пришлите его ещё раз.",
                time.time(),
                pending["request_id"],
            ),
        )
        db.execute(
            "DELETE FROM messages WHERE chat_id=? AND message_id=?",
            (pending["chat_id"], pending["message_id"]),
        )
        db.execute(
            "DELETE FROM image_intakes WHERE chat_id=? AND message_id=?",
            (pending["chat_id"], pending["message_id"]),
        )

    def fail_image(self, chat_id, message_id):
        with self.connect() as db:
            pending = db.execute(
                "SELECT * FROM image_intakes WHERE chat_id=? AND message_id=?", (chat_id, message_id)
            ).fetchone()
            if pending:
                self._abort_image(db, pending)

    def last_destination(self, user_id, chat_id):
        with self.connect() as db:
            row = db.execute(
                """SELECT target_task,result FROM requests WHERE user_id=? AND chat_id=?
            AND status IN ('done','uncertain') ORDER BY updated DESC LIMIT 1""",
                (user_id, chat_id),
            ).fetchone()
            return row["target_task"] if row and row["result"] else None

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

    def originals(self, rid):
        with self.connect() as db:
            return [
                self.path.parent / "images" / rid / f"{row[0]}.original"
                for row in db.execute(
                    "SELECT message_id FROM images WHERE request_id=? ORDER BY message_id", (rid,)
                )
            ]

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

    def owns_created_task(self, user_id, task_id) -> bool:
        # Image-only confirmations also use choice -1, but their saved proposal is empty.
        with self.connect() as db:
            return (
                db.execute(
                    """SELECT 1 FROM requests
                WHERE user_id=? AND target_task=? AND choice=-1 AND result IS NOT NULL
                AND json_type(proposal, '$.title')='text' LIMIT 1""",
                    (user_id, task_id),
                ).fetchone()
                is not None
            )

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

    def retry_planning(self, rid, user_id, chat_id, limit):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT count(*) FROM requests WHERE status='queued'").fetchone()[0] >= limit:
                return False
            return bool(
                db.execute(
                    """UPDATE requests SET status='queued',error=NULL,updated=?
                   WHERE id=? AND user_id=? AND chat_id=? AND status='planning_retryable'
                   AND target_task IS NULL AND result IS NULL""",
                    (time.time(), rid, user_id, chat_id),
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
            db.execute("UPDATE requests SET status='awaiting_context' WHERE status='receiving_context'")
            for pending in db.execute("SELECT * FROM image_intakes").fetchall():
                self._abort_image(db, pending)
            db.execute(
                "UPDATE requests SET status='uncertain',error='Перезапуск во время записи; проверьте YouGile перед повтором' WHERE status='writing'"
            )
            db.execute(
                "UPDATE requests SET status='proposed' WHERE status='checking' AND target_task IS NOT NULL"
            )
            db.execute("""UPDATE requests SET status=CASE WHEN transcript='' OR error IS NOT NULL
                          THEN 'awaiting_context' ELSE 'queued' END WHERE status='collecting'""")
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
