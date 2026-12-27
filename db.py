import os
import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).parent / "app.db"


def get_db_path() -> Path:
    env_path = os.getenv("ADMISSIONS_DB_PATH")
    return Path(env_path) if env_path else DEFAULT_DB_PATH


def get_connection(
    db_path: Path | None = None,
    *,
    explicit_transactions: bool = False,
) -> sqlite3.Connection:
    target = db_path if db_path is not None else get_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None lets us issue explicit BEGIN IMMEDIATE transactions
    # for race-safe mentor capacity allocation.
    conn = sqlite3.connect(
        target,
        timeout=10.0,
        isolation_level=None if explicit_transactions else "",
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def init_db(db_path: Path | None = None) -> None:
    conn = get_connection(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS mentors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                track TEXT NOT NULL CHECK (track IN ('AI/ML', 'Web Dev')),
                max_students INTEGER NOT NULL DEFAULT 3 CHECK (max_students > 0),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS students (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                track TEXT NOT NULL CHECK (track IN ('AI/ML', 'Web Dev')),
                status TEXT NOT NULL DEFAULT 'lead'
                    CHECK (status IN ('lead', 'enrolled', 'onboarding_failed')),
                mentor_id INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (mentor_id) REFERENCES mentors(id)
            );

            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                student_id INTEGER NOT NULL,
                amount_usd REAL NOT NULL CHECK (amount_usd > 0),
                status TEXT NOT NULL CHECK (status IN ('succeeded', 'failed')),
                received_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (student_id) REFERENCES students(id)
            );

            CREATE TABLE IF NOT EXISTS automation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER,
                action TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('ok', 'error')),
                message TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (student_id) REFERENCES students(id)
            );

            CREATE INDEX IF NOT EXISTS idx_students_track_status
                ON students(track, status);
            CREATE INDEX IF NOT EXISTS idx_payments_student_id
                ON payments(student_id);
            CREATE INDEX IF NOT EXISTS idx_logs_status_created_at
                ON automation_logs(status, created_at);
            """
        )

        # Seed default mentors once so the app works immediately out of the box.
        count = conn.execute("SELECT COUNT(*) FROM mentors").fetchone()[0]
        if count == 0:
            conn.executemany(
                """
                INSERT INTO mentors (name, email, track, max_students)
                VALUES (?, ?, ?, ?)
                """,
                [
                    ("Aarav Mehta", "aarav@cohortops.demo", "AI/ML", 2),
                    ("Priya Nair", "priya@cohortops.demo", "Web Dev", 2),
                    ("Kenji Sato", "kenji@cohortops.demo", "AI/ML", 1),
                ],
            )
        conn.commit()
    finally:
        conn.close()
