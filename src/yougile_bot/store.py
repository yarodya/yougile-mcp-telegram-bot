import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .models import Proposal

ACTIVE = (
    "awaiting_context",
    "matches",
    "stickers",
    "legacy",
    "queued",
    "planning",
    "proposed",
    "checking",
    "writing",
    "receiving",
    "receiving_context",
    "receiving_image",
)
EDITABLE = ("awaiting_context", "matches", "stickers")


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

            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS usage_events(
                id INTEGER PRIMARY KEY,request_id TEXT NOT NULL REFERENCES requests(id),
                at REAL NOT NULL,stage TEXT NOT NULL,model TEXT NOT NULL,outcome TEXT NOT NULL,
                inputs INTEGER,outputs INTEGER,cached INTEGER,writes INTEGER,audio INTEGER,
                cost_nano INTEGER,seconds REAL)""")
            db.execute("CREATE INDEX IF NOT EXISTS usage_by_time ON usage_events(at)")
            db.execute("""CREATE TABLE IF NOT EXISTS reports(day TEXT,recipient INTEGER,status TEXT NOT NULL,
                        PRIMARY KEY(day,recipient))""")
            db.execute("CREATE TABLE IF NOT EXISTS reporting_since(started REAL NOT NULL)")
            db.execute(
                "INSERT INTO reporting_since SELECT ? WHERE NOT EXISTS(SELECT 1 FROM reporting_since)",
                (time.time(),),
            )
            for name, kind in (
                ("split_mid", "INTEGER"),
                ("split_at", "INTEGER"),
                ("album", "TEXT"),
                ("expect_more", "INTEGER"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE requests ADD COLUMN {name} {kind}")
            if "original_id" not in {r[1] for r in db.execute("PRAGMA table_info(images)")}:
                db.execute("ALTER TABLE images ADD COLUMN original_id TEXT")
            if "task_info" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN task_info TEXT")
            if "controls_id" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN controls_id INTEGER")
            if "card_created" not in columns:
                db.execute("ALTER TABLE requests ADD COLUMN card_created REAL")
                for pending in db.execute("SELECT * FROM image_intakes").fetchall():
                    self._abort_image(db, pending)
                db.execute(
                    "UPDATE requests SET status='uncertain',error='Проверьте запись в YouGile' WHERE status='writing'"
                )
                # Keep all pre-upgrade drafts, but never combine or submit them implicitly.
                db.execute("""UPDATE requests SET status='archived'
                    WHERE status IN ('awaiting_context','collecting','queued','planning','checking',
                    'proposed','planning_retryable','receiving','receiving_context')""")
                db.execute("""UPDATE requests SET status='legacy',proposal_token=lower(hex(randomblob(5)))
                    WHERE id IN (SELECT id FROM (SELECT id,row_number() OVER
                    (PARTITION BY user_id ORDER BY created DESC,id DESC) AS rn
                    FROM requests WHERE status='archived' AND result IS NULL) WHERE rn=1)""")
            db.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS one_active ON requests(user_id) WHERE status IN {ACTIVE}"
            )

    def active(self, user_id):
        with self.connect() as db:
            row = db.execute(
                f"SELECT * FROM requests WHERE user_id=? AND status IN {ACTIVE}", (user_id,)
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _boundary(db, rid, mid, album):
        """Remember the first unconfirmed addition, only after successful receipt."""
        db.execute(
            """UPDATE requests SET split_mid=?,split_at=length(transcript)
            WHERE id=? AND message_id<>? AND split_mid IS NULL AND NOT coalesce(expect_more,0)
            AND (? IS NULL OR album IS NOT ?)""",
            (mid, rid, mid, album, album),
        )
        db.execute("UPDATE requests SET album=?,expect_more=0 WHERE id=?", (album, rid))

    def _resolve(self, row, token, action):
        if action not in ("combine", "restart", "cancel") or row["status"] != "awaiting_context":
            return False
        rid = row["id"]
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                """SELECT * FROM requests WHERE id=? AND user_id=? AND chat_id=?
                AND status='awaiting_context' AND proposal_token=? AND split_mid IS NOT NULL""",
                (rid, row["user_id"], row["chat_id"], token),
            ).fetchone()
            if not current:
                return False
            db.execute(
                """UPDATE requests SET status=?,split_mid=NULL,split_at=NULL,
                error=NULL,updated=?,proposal_token=lower(hex(randomblob(5))) WHERE id=?""",
                ("awaiting_context" if action == "combine" else "cancelled", now, rid),
            )
            if action != "restart":
                return True
            mid = current["split_mid"]
            new_id = uuid.uuid4().hex[:20]
            cut = current["split_at"]
            db.execute("UPDATE requests SET transcript=? WHERE id=?", (current["transcript"][:cut], rid))
            db.execute(
                """INSERT INTO requests(id,user_id,chat_id,message_id,status,transcript,
                created,updated,proposal_token,album,controls_id)
                VALUES(?,?,?,?,'awaiting_context',?,?,?,lower(hex(randomblob(5))),?,?)""",
                (
                    new_id,
                    current["user_id"],
                    current["chat_id"],
                    mid,
                    current["transcript"][cut:].strip(),
                    now,
                    now,
                    current["album"],
                    current["controls_id"],
                ),
            )
            # Originals stay in their existing folders even across a crash.
            db.execute(
                """UPDATE images SET original_id=coalesce(original_id,request_id),request_id=?
                WHERE request_id=? AND message_id>=?""",
                (new_id, rid, mid),
            )
            return True

    def finish_voice(self, rid, mid, transcript, album=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._boundary(db, rid, mid, album)
            db.execute(
                """UPDATE requests SET status='awaiting_context', transcript=?,target_task=NULL,
                proposal=NULL,evidence=NULL,error=NULL,proposal_token=lower(hex(randomblob(5))),updated=?
                WHERE id=? AND status IN ('receiving','receiving_context')""",
                (transcript, time.time(), rid),
            )

    def decide(self, row, token, action, limit):
        """Only the owner of the current version can commit an action."""
        rid = row["id"]
        status = row["status"]
        if status not in (*EDITABLE, "legacy") or not token:
            return False
        if row.get("split_mid") is not None:
            return self._resolve(row, token, action)
        proposal = row["proposal"]
        new = "queued"
        choice = None
        if action == "cancel":
            new = "cancelled"
        elif action == "more":
            new = "awaiting_context"
        elif status == "legacy":
            return False
        elif action == "attach" and row["target_task"] and not row["transcript"]:
            choice = -1
        elif action == "create" and row["transcript"] and status == "awaiting_context":
            pass
        elif status == "stickers" and action.startswith("pick-") and action[5:].isdecimal():
            saved = Proposal.model_validate_json(proposal)
            field, _, values = saved.stickers.missing(json.loads(row["evidence"])["catalog"])
            if int(action[5:]) >= len(values):
                return False
            setattr(saved.stickers, field, values[int(action[5:])])
            proposal = saved.model_dump_json()
            choice = -1
        elif status == "matches" and action == "new":
            choice = -1
        elif status == "matches" and action in ("0", "1", "2", "3", "4"):
            choice = int(action)
            if choice >= len(json.loads(row["evidence"])["matches"]):
                return False
        else:
            return False
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (
                new == "queued"
                and db.execute("SELECT count(*) FROM requests WHERE status='queued'").fetchone()[0] >= limit
            ):
                return False
            return bool(
                db.execute(
                    """UPDATE requests SET status=?,choice=?,updated=?,error=NULL,expect_more=?,
                proposal_token=lower(hex(randomblob(5))),
                proposal=CASE WHEN status='legacy' THEN NULL ELSE ? END,
                target_task=CASE WHEN status='legacy' THEN NULL ELSE target_task END
                WHERE id=? AND user_id=? AND chat_id=? AND status=? AND proposal_token=?""",
                    (
                        new,
                        choice,
                        time.time(),
                        action == "more",
                        proposal,
                        rid,
                        row["user_id"],
                        row["chat_id"],
                        status,
                        token,
                    ),
                ).rowcount
            )

    def accept_message(self, message, transcript="", *, existing_id=None, status="receiving"):
        """Commit the receipt with recoverable request state before any network awaits."""
        if status not in {"receiving_context", "awaiting_context", "queued", "receiving", "receiving_image"}:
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
            if (
                not existing_id
                and db.execute(
                    f"SELECT 1 FROM requests WHERE user_id=? AND status IN {ACTIVE}", (message.from_user.id,)
                ).fetchone()
            ):
                raise ValueError("Another request is active")
            if status == "receiving_image" and not existing_id:
                prior = db.execute(
                    "SELECT id FROM requests WHERE chat_id=? AND message_id=? AND user_id=? AND status='failed'",
                    (message.chat.id, message.message_id, message.from_user.id),
                ).fetchone()
                existing_id = prior["id"] if prior else None
            previous_status = None
            if existing_id:
                row = db.execute(
                    "SELECT * FROM requests WHERE id=? AND user_id=? AND chat_id=? AND status IN ('matches','stickers','awaiting_context','failed')",
                    (existing_id, message.from_user.id, message.chat.id),
                ).fetchone()
                if not row:
                    raise ValueError("Request no longer accepts context")
                previous_status = row["status"]
                if status == "awaiting_context":
                    self._boundary(
                        db, existing_id, message.message_id, getattr(message, "media_group_id", None)
                    )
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
            if status == "awaiting_context":
                if not existing_id:
                    self._boundary(db, rid, message.message_id, getattr(message, "media_group_id", None))
                db.execute(
                    "UPDATE requests SET proposal=NULL,evidence=NULL,proposal_token=lower(hex(randomblob(5))) WHERE id=?",
                    (rid,),
                )
            if status == "receiving_image":
                db.execute(
                    "INSERT INTO image_intakes VALUES (?,?,?,?)",
                    (message.chat.id, message.message_id, rid, previous_status),
                )
            return rid

    def finish_image(self, rid, message_id, data, *, transcript, status, target_task=None, album=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute(
                "SELECT * FROM image_intakes WHERE request_id=? AND message_id=?", (rid, message_id)
            ).fetchone()
            if not pending:
                raise ValueError("Image intake is no longer active")
            self._boundary(db, rid, message_id, album)
            db.execute(
                "INSERT INTO images(request_id,message_id,data) VALUES (?,?,?)", (rid, message_id, data)
            )
            db.execute(
                "UPDATE requests SET transcript=?,status=?,target_task=?,error=NULL,proposal=NULL,evidence=NULL,proposal_token=lower(hex(randomblob(5))),updated=? WHERE id=? AND status='receiving_image'",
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

    def previous_result(self, user_id, chat_id, task_id):
        with self.connect() as db:
            row = db.execute(
                """SELECT * FROM requests WHERE user_id=? AND chat_id=? AND target_task=?
                AND result IS NOT NULL ORDER BY updated DESC LIMIT 1""",
                (user_id, chat_id, task_id),
            ).fetchone()
            return dict(row) if row else None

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
            db.execute(
                "INSERT OR IGNORE INTO images(request_id,message_id,data) VALUES (?,?,?)",
                (rid, message_id, data),
            )

    def originals(self, rid):
        with self.connect() as db:
            return [
                self.path.parent / "images" / (row[1] or rid) / f"{row[0]}.original"
                for row in db.execute(
                    "SELECT message_id,original_id FROM images WHERE request_id=? ORDER BY message_id", (rid,)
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
            "task_info",
            "controls_id",
            "card_created",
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
            db.execute("BEGIN IMMEDIATE")
            for pending in db.execute("SELECT * FROM image_intakes").fetchall():
                self._abort_image(db, pending)
            db.execute("""UPDATE requests SET status='uncertain',
                error='Перезапуск во время записи. Проверьте YouGile перед повтором.' WHERE status='writing'""")
            db.execute("""UPDATE requests SET status='awaiting_context',
                proposal_token=lower(hex(randomblob(5))),error=CASE WHEN status IN ('receiving_context','receiving') THEN
                'Аудио не сохранено. Пришлите его ещё раз.' ELSE 'Обработка прервана. Проверьте обращение.' END
                WHERE status IN ('planning','proposed','checking','receiving_context','receiving')""")

    def save_proposal(self, rid, proposal, digest):
        self.patch(
            rid,
            proposal=json.dumps(proposal, ensure_ascii=False),
            rules_hash=digest,
            proposal_token=uuid.uuid4().hex[:10],
            status="proposed",
        )
