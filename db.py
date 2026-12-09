"""SQLite state for the 658304 attendance bot.

Only stdlib.  One file is enough: the bot is single-process and single-group.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

DB_PATH = Path(__file__).with_name("data") / "bot.sqlite3"

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS students (
    student_id  INTEGER PRIMARY KEY,
    fio         TEXT NOT NULL,
    fio_norm    TEXT NOT NULL UNIQUE,
    telegram_id INTEGER UNIQUE,
    subgroup    INTEGER,
    role        TEXT NOT NULL DEFAULT 'student',
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lessons (
    lesson_id      INTEGER PRIMARY KEY,
    term_hours_id  INTEGER NOT NULL,
    date           TEXT NOT NULL,
    subject        TEXT NOT NULL,
    lesson_type    TEXT NOT NULL,
    hours          INTEGER NOT NULL,
    subgroup       INTEGER NOT NULL DEFAULT 0,
    topic          TEXT NOT NULL DEFAULT '',
    start_time     TEXT NOT NULL DEFAULT '',
    end_time       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_lessons_date ON lessons(date);

CREATE TABLE IF NOT EXISTS attendance (
    lesson_id  INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    status     TEXT NOT NULL CHECK (status IN
        ('present', 'absent_respectful', 'absent_disrespectful')),
    source     TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (lesson_id, student_id)
);

CREATE TABLE IF NOT EXISTS pending_push (
    lesson_id  INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    due_at     TEXT NOT NULL,
    hours      INTEGER NOT NULL,
    PRIMARY KEY (lesson_id, student_id)
);

CREATE TABLE IF NOT EXISTS iis_omissions (
    lesson_id  INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    hours      INTEGER NOT NULL,
    respectful INTEGER NOT NULL DEFAULT 0,
    synced_at  TEXT NOT NULL,
    PRIMARY KEY (lesson_id, student_id)
);

CREATE TABLE IF NOT EXISTS spravki (
    id            INTEGER PRIMARY KEY,
    student_id    INTEGER NOT NULL,
    date_from     TEXT NOT NULL,
    date_to       TEXT NOT NULL,
    note          TEXT NOT NULL DEFAULT '',
    photo_file_id TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS states (
    telegram_id INTEGER PRIMARY KEY,
    state       TEXT NOT NULL,
    data        TEXT NOT NULL DEFAULT '{}',
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id      INTEGER PRIMARY KEY,
    ts      TEXT NOT NULL,
    actor   INTEGER,
    action  TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS prompts (
    lesson_id  INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    sent_at    TEXT NOT NULL,
    PRIMARY KEY (lesson_id, student_id)
);

CREATE TABLE IF NOT EXISTS responses (
    lesson_id  INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    seconds    INTEGER NOT NULL,
    marked_at  TEXT NOT NULL,
    PRIMARY KEY (lesson_id, student_id)
);

CREATE TABLE IF NOT EXISTS friendships (
    requester_id INTEGER NOT NULL,
    addressee_id INTEGER NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('pending', 'accepted')),
    created_at   TEXT NOT NULL,
    accepted_at  TEXT,
    PRIMARY KEY (requester_id, addressee_id)
);
"""


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def normalize_fio(value: str) -> str:
    s = value.strip().lower().replace("ё", "е")
    s = re.sub(r"[.,]", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


class Db:
    def __init__(self, path: Path | str = DB_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(lessons)")}
        if "topic" not in cols:
            self.conn.execute("ALTER TABLE lessons ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
        if "start_time" not in cols:
            self.conn.execute("ALTER TABLE lessons ADD COLUMN start_time TEXT NOT NULL DEFAULT ''")
        if "end_time" not in cols:
            self.conn.execute("ALTER TABLE lessons ADD COLUMN end_time TEXT NOT NULL DEFAULT ''")
        scol = {r["name"] for r in self.conn.execute("PRAGMA table_info(spravki)")}
        if "photo_file_id" not in scol:
            self.conn.execute("ALTER TABLE spravki ADD COLUMN photo_file_id TEXT NOT NULL DEFAULT ''")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def backup(self, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(target)
        try:
            self.conn.backup(dst)
        finally:
            dst.close()

    # ---- settings / state -------------------------------------------------
    def setting(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()

    def state(self, telegram_id: int) -> tuple[str, dict[str, Any]] | None:
        row = self.conn.execute(
            "SELECT state,data FROM states WHERE telegram_id=?", (telegram_id,)
        ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row["data"])
        except json.JSONDecodeError:
            data = {}
        return str(row["state"]), data if isinstance(data, dict) else {}

    def set_state(self, telegram_id: int, state: str, data: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO states(telegram_id,state,data,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(telegram_id) DO UPDATE SET state=excluded.state,"
            "data=excluded.data,updated_at=excluded.updated_at",
            (telegram_id, state, json.dumps(data or {}, ensure_ascii=False), now()),
        )
        self.conn.commit()

    def clear_state(self, telegram_id: int) -> None:
        self.conn.execute("DELETE FROM states WHERE telegram_id=?", (telegram_id,))
        self.conn.commit()

    # ---- roster -----------------------------------------------------------
    def sync_roster(self, rows: list[dict]) -> int:
        self.conn.execute("UPDATE students SET active=0")
        for row in rows:
            sid = int(row["studentId"])
            fio = str(row.get("fullName") or "").strip()
            if not sid or not fio:
                continue
            info = row.get("educationInfo") or {}
            status = str(info.get("status") or "")
            active = 0 if status == "EXPELLED" else 1
            old = self.conn.execute(
                "SELECT created_at FROM students WHERE student_id=?", (sid,)
            ).fetchone()
            created = str(old["created_at"]) if old else now()
            self.conn.execute(
                "INSERT INTO students(student_id,fio,fio_norm,active,created_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(student_id) DO UPDATE SET "
                "fio=excluded.fio,fio_norm=excluded.fio_norm,active=excluded.active",
                (sid, fio, normalize_fio(fio), active, created),
            )
        self.conn.commit()
        return len(rows)

    def find_student_by_fio(self, fio: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM students WHERE fio_norm=? AND active=1",
            (normalize_fio(fio),),
        ).fetchone()

    def find_by_short_name(self, name: str) -> sqlite3.Row | None:
        norm = normalize_fio(name)
        return self.conn.execute(
            "SELECT * FROM students WHERE active=1 AND "
            "(fio_norm=? OR fio_norm LIKE ?) ORDER BY fio_norm=? DESC LIMIT 1",
            (norm, norm + " %", norm),
        ).fetchone()

    def set_subgroups(self, mapping: dict[int, list[str]]) -> tuple[int, list[str]]:
        matched = 0
        missing = []
        for subgroup, names in mapping.items():
            for name in names:
                row = self.find_by_short_name(name)
                if not row:
                    missing.append(name)
                    continue
                self.conn.execute(
                    "UPDATE students SET subgroup=? WHERE student_id=?",
                    (int(subgroup), int(row["student_id"])),
                )
                matched += 1
        self.conn.commit()
        return matched, missing

    def student_by_telegram(self, telegram_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM students WHERE telegram_id=?", (telegram_id,)
        ).fetchone()

    def student_by_id(self, student_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM students WHERE student_id=?", (student_id,)
        ).fetchone()

    def register(self, telegram_id: int, student_id: int, subgroup: int, role: str) -> None:
        self.conn.execute(
            "UPDATE students SET telegram_id=?, subgroup=?, role=? WHERE student_id=?",
            (telegram_id, subgroup, role, student_id),
        )
        self.conn.commit()

    def set_subgroup(self, student_id: int, subgroup: int) -> None:
        self.conn.execute(
            "UPDATE students SET subgroup=? WHERE student_id=?", (subgroup, student_id)
        )
        self.conn.commit()

    def roster(self, active_only: bool = True) -> list[sqlite3.Row]:
        q = "SELECT * FROM students"
        if active_only:
            q += " WHERE active=1"
        return list(self.conn.execute(q + " ORDER BY fio").fetchall())

    # ---- lessons ----------------------------------------------------------
    def upsert_lesson(self, lesson: dict) -> None:
        self.conn.execute(
            "INSERT INTO lessons(lesson_id,term_hours_id,date,subject,lesson_type,hours,subgroup,topic,start_time,end_time) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(lesson_id) DO UPDATE SET "
            "term_hours_id=excluded.term_hours_id,date=excluded.date,subject=excluded.subject,"
            "lesson_type=excluded.lesson_type,hours=excluded.hours,subgroup=excluded.subgroup,"
            "topic=CASE WHEN excluded.topic<>'' THEN excluded.topic ELSE lessons.topic END,"
            "start_time=CASE WHEN excluded.start_time<>'' THEN excluded.start_time ELSE lessons.start_time END,"
            "end_time=CASE WHEN excluded.end_time<>'' THEN excluded.end_time ELSE lessons.end_time END",
            (
                int(lesson["lesson_id"]), int(lesson["term_hours_id"]),
                str(lesson["date"]), str(lesson["subject"]),
                str(lesson["lesson_type"]), int(lesson["hours"]),
                int(lesson.get("subgroup") or 0), str(lesson.get("topic") or ""),
                str(lesson.get("start_time") or ""), str(lesson.get("end_time") or ""),
            ),
        )
        self.conn.commit()

    def lesson(self, lesson_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM lessons WHERE lesson_id=?", (lesson_id,)
        ).fetchone()

    def set_topic(self, lesson_id: int, topic: str) -> None:
        self.conn.execute("UPDATE lessons SET topic=? WHERE lesson_id=?", (topic, lesson_id))
        self.conn.commit()

    def lessons_on(self, day: str) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM lessons WHERE date=? "
            "ORDER BY CASE WHEN start_time='' THEN 1 ELSE 0 END, start_time, subject, lesson_type, lesson_id",
            (day,),
        ).fetchall())

    # ---- IIS omissions snapshot ------------------------------------------
    def replace_iis_omissions(self, lesson_ids: list[int], rows: list[dict]) -> None:
        if lesson_ids:
            marks = ",".join("?" for _ in lesson_ids)
            self.conn.execute(f"DELETE FROM iis_omissions WHERE lesson_id IN ({marks})", lesson_ids)
        ts = now()
        for r in rows:
            self.conn.execute(
                "INSERT INTO iis_omissions(lesson_id,student_id,hours,respectful,synced_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(lesson_id,student_id) DO UPDATE SET "
                "hours=excluded.hours,respectful=excluded.respectful,synced_at=excluded.synced_at",
                (int(r["lesson_id"]), int(r["student_id"]), int(r["hours"]),
                 int(bool(r.get("respectful"))), ts),
            )
        self.conn.commit()

    def already_omitted(self, lesson_id: int, student_id: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM iis_omissions WHERE lesson_id=? AND student_id=?",
            (lesson_id, student_id),
        ).fetchone() is not None

    def queue_push(self, lesson_id: int, student_id: int, hours: int, due_at: str) -> None:
        self.conn.execute(
            "INSERT INTO pending_push(lesson_id,student_id,due_at,hours) VALUES(?,?,?,?) "
            "ON CONFLICT(lesson_id,student_id) DO UPDATE SET due_at=excluded.due_at, hours=excluded.hours",
            (lesson_id, student_id, due_at, hours),
        )
        self.conn.commit()

    def cancel_push(self, lesson_id: int, student_id: int) -> None:
        self.conn.execute(
            "DELETE FROM pending_push WHERE lesson_id=? AND student_id=?",
            (lesson_id, student_id),
        )
        self.conn.commit()

    def due_pushes(self, moment: str) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM pending_push WHERE due_at<=? ORDER BY due_at", (moment,)
        ))

    def iis_omissions_count(self, lesson_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) n FROM iis_omissions WHERE lesson_id=?", (lesson_id,)
        ).fetchone()
        return int(row["n"])

    def iis_omission(self, lesson_id: int, student_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM iis_omissions WHERE lesson_id=? AND student_id=?",
            (lesson_id, student_id),
        ).fetchone()

    def add_iis_omissions(self, rows: list[dict]) -> None:
        ts = now()
        for r in rows:
            self.conn.execute(
                "INSERT INTO iis_omissions(lesson_id,student_id,hours,respectful,synced_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(lesson_id,student_id) DO UPDATE SET "
                "hours=excluded.hours,respectful=excluded.respectful,synced_at=excluded.synced_at",
                (int(r["lesson_id"]), int(r["student_id"]), int(r["hours"]),
                 int(bool(r.get("respectful"))), ts),
            )
        self.conn.commit()

    # ---- attendance -------------------------------------------------------
    def set_attendance(self, lesson_id: int, student_id: int, status: str, source: str) -> None:
        self.conn.execute(
            "INSERT INTO attendance(lesson_id,student_id,status,source,updated_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(lesson_id,student_id) DO UPDATE SET "
            "status=excluded.status,source=excluded.source,updated_at=excluded.updated_at",
            (lesson_id, student_id, status, source, now()),
        )
        self.conn.commit()

    def attendance_for(self, lesson_id: int) -> dict[int, sqlite3.Row]:
        rows = self.conn.execute(
            "SELECT * FROM attendance WHERE lesson_id=?", (lesson_id,)
        ).fetchall()
        return {int(r["student_id"]): r for r in rows}

    def delete_attendance(self, lesson_id: int, student_id: int) -> None:
        self.conn.execute(
            "DELETE FROM attendance WHERE lesson_id=? AND student_id=?",
            (lesson_id, student_id),
        )
        self.conn.commit()

    def unregister_student(self, student_id: int) -> str:
        row = self.conn.execute(
            "SELECT fio FROM students WHERE student_id=?", (student_id,)
        ).fetchone()
        fio = str(row["fio"]) if row else ""
        self.conn.execute(
            "UPDATE students SET telegram_id=NULL, role='student', subgroup=0 WHERE student_id=?",
            (student_id,),
        )
        self.conn.execute("DELETE FROM attendance WHERE student_id=?", (student_id,))
        self.conn.execute("DELETE FROM responses WHERE student_id=?", (student_id,))
        self.conn.execute(
            "DELETE FROM friendships WHERE requester_id=? OR addressee_id=?",
            (student_id, student_id),
        )
        self.conn.commit()
        return fio

    def roster_for_lesson(self, lesson: sqlite3.Row) -> list[sqlite3.Row]:
        q = "SELECT * FROM students WHERE active=1"
        args: list[Any] = []
        sg = int(lesson["subgroup"] or 0)
        if sg:
            q += " AND subgroup=?"
            args.append(sg)
        q += " ORDER BY fio"
        return list(self.conn.execute(q, args).fetchall())

    def set_all_present(self, lesson_id: int, student_ids: list[int], source: str) -> int:
        for sid in student_ids:
            self.set_attendance(lesson_id, int(sid), "present", source)
        return len(student_ids)

    def set_absent(self, lesson_id: int, student_ids: list[int], status: str, source: str) -> int:
        for sid in student_ids:
            self.set_attendance(lesson_id, int(sid), status, source)
        return len(student_ids)

    # ---- spravki ----------------------------------------------------------
    def add_spravka(self, student_id: int, date_from: str, date_to: str, note: str = "",
                    photo_file_id: str = "") -> None:
        self.conn.execute(
            "INSERT INTO spravki(student_id,date_from,date_to,note,photo_file_id,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (student_id, date_from, date_to, note, photo_file_id, now()),
        )
        self.conn.commit()

    def apply_spravka(self, student_id: int, date_from: str, date_to: str) -> int:
        """Пропуски внутри периода справки становятся уважительными."""
        rows = self.conn.execute(
            "SELECT a.lesson_id FROM attendance a JOIN lessons l ON l.lesson_id=a.lesson_id "
            "WHERE a.student_id=? AND a.status='absent_disrespectful' "
            "AND l.date BETWEEN ? AND ?",
            (student_id, date_from, date_to),
        ).fetchall()
        changed = 0
        for row in rows:
            lid = int(row["lesson_id"])
            if self.already_omitted(lid, student_id):
                continue
            self.set_attendance(lid, student_id, "absent_respectful", "spravka")
            changed += 1
        return changed

    def active_spravka(self, student_id: int, day: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM spravki WHERE student_id=? AND date_from<=? AND date_to>=? LIMIT 1",
            (student_id, day, day),
        ).fetchone() is not None

    def delete_spravka(self, record_id: int, student_id: int | None = None) -> bool:
        if student_id:
            cur = self.conn.execute(
                "DELETE FROM spravki WHERE id=? AND student_id=?", (record_id, student_id)
            )
        else:
            cur = self.conn.execute("DELETE FROM spravki WHERE id=?", (record_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def spravki(self, student_id: int | None = None) -> list[sqlite3.Row]:
        if student_id:
            return list(self.conn.execute(
                "SELECT s.*, st.fio FROM spravki s JOIN students st ON st.student_id=s.student_id "
                "WHERE s.student_id=? ORDER BY s.date_from DESC", (student_id,)
            ).fetchall())
        return list(self.conn.execute(
            "SELECT s.*, st.fio FROM spravki s JOIN students st ON st.student_id=s.student_id "
            "ORDER BY s.date_from DESC"
        ).fetchall())

    # ---- audit ------------------------------------------------------------
    def audit(self, actor: int | None, action: str, payload: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO audit(ts,actor,action,payload) VALUES(?,?,?,?)",
            (now(), actor, action, json.dumps(payload or {}, ensure_ascii=False)),
        )
        self.conn.commit()

    # ---- response time / stats -------------------------------------------
    def note_prompt(self, lesson_id: int, student_id: int) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO prompts(lesson_id,student_id,sent_at) VALUES(?,?,?)",
            (lesson_id, student_id, now()),
        )
        self.conn.commit()

    def note_response(self, lesson_id: int, student_id: int) -> None:
        row = self.conn.execute(
            "SELECT sent_at FROM prompts WHERE lesson_id=? AND student_id=?",
            (lesson_id, student_id),
        ).fetchone()
        if not row:
            return
        try:
            sent = datetime.fromisoformat(str(row["sent_at"]))
            seconds = max(0, int((datetime.now().astimezone() - sent).total_seconds()))
        except ValueError:
            return
        self.conn.execute(
            "INSERT INTO responses(lesson_id,student_id,seconds,marked_at) VALUES(?,?,?,?) "
            "ON CONFLICT(lesson_id,student_id) DO UPDATE SET seconds=excluded.seconds,"
            "marked_at=excluded.marked_at",
            (lesson_id, student_id, seconds, now()),
        )
        self.conn.commit()

    def stats(self) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT s.student_id, s.fio, COUNT(a.lesson_id) AS total, "
            "SUM(a.status='present') AS present, "
            "SUM(a.status='absent_respectful') AS respectful, "
            "SUM(a.status='absent_disrespectful') AS disrespectful, "
            "AVG(r.seconds) AS avg_sec, COUNT(r.seconds) AS timed "
            "FROM attendance a JOIN students s ON s.student_id=a.student_id "
            "LEFT JOIN responses r ON r.lesson_id=a.lesson_id AND r.student_id=a.student_id "
            "WHERE a.source LIKE 'self%' GROUP BY s.student_id, s.fio"
        ).fetchall())

    def source_stats(self) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT source, COUNT(*) AS marks, COUNT(DISTINCT student_id) AS people "
            "FROM attendance GROUP BY source ORDER BY marks DESC"
        ).fetchall())

    # ---- friendships -----------------------------------------------------
    def friend_status(self, a: int, b: int) -> str | None:
        row = self.conn.execute(
            "SELECT status FROM friendships WHERE "
            "(requester_id=? AND addressee_id=?) OR (requester_id=? AND addressee_id=?)",
            (a, b, b, a),
        ).fetchone()
        return str(row["status"]) if row else None

    def friend_request(self, a: int, b: int) -> str:
        if a == b:
            return "self"
        status = self.friend_status(a, b)
        if status == "accepted":
            return "already"
        if status == "pending":
            return "pending"
        self.conn.execute(
            "INSERT INTO friendships(requester_id,addressee_id,status,created_at) "
            "VALUES(?,?, 'pending', ?)", (a, b, now()),
        )
        self.conn.commit()
        return "sent"

    def friend_accept(self, requester: int, addressee: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM friendships WHERE requester_id=? AND addressee_id=? AND status='pending'",
            (requester, addressee),
        ).fetchone()
        if not row:
            return False
        self.conn.execute(
            "UPDATE friendships SET status='accepted', accepted_at=? "
            "WHERE requester_id=? AND addressee_id=?",
            (now(), requester, addressee),
        )
        self.conn.commit()
        return True

    def friend_decline(self, requester: int, addressee: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM friendships WHERE requester_id=? AND addressee_id=? AND status='pending'",
            (requester, addressee),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def friend_remove(self, a: int, b: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM friendships WHERE "
            "(requester_id=? AND addressee_id=?) OR (requester_id=? AND addressee_id=?)",
            (a, b, b, a),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def friends(self, student_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT s.* FROM friendships f "
            "JOIN students s ON s.student_id=CASE WHEN f.requester_id=? "
            "THEN f.addressee_id ELSE f.requester_id END "
            "WHERE f.status='accepted' AND (f.requester_id=? OR f.addressee_id=?) "
            "ORDER BY s.fio",
            (student_id, student_id, student_id),
        ).fetchall())

    def pending_in(self, student_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT s.* FROM friendships f JOIN students s ON s.student_id=f.requester_id "
            "WHERE f.addressee_id=? AND f.status='pending' ORDER BY f.created_at",
            (student_id,),
        ).fetchall())

    def pending_out(self, student_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT s.* FROM friendships f JOIN students s ON s.student_id=f.addressee_id "
            "WHERE f.requester_id=? AND f.status='pending' ORDER BY f.created_at",
            (student_id,),
        ).fetchall())

    def are_friends(self, a: int, b: int) -> bool:
        return self.friend_status(a, b) == "accepted"
