import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DB_PATH = Path(os.getenv("DB_PATH", "cookies.db"))
COOKIES_TXT_PATH = Path(os.getenv("COOKIES_TXT_PATH", "cookies.txt"))
NETFLIX_COOKIE_RE = re.compile(r"NetflixId=[A-Za-z0-9%._~=-]+")


def get_tz() -> ZoneInfo:
    return ZoneInfo(os.getenv("TIMEZONE", "Asia/Jakarta"))


def now_local() -> datetime:
    return datetime.now(get_tz())


def today_str() -> str:
    return now_local().strftime("%Y-%m-%d")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cookies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                netflix_id TEXT UNIQUE NOT NULL,
                raw_message TEXT,
                fetched_at TEXT NOT NULL,
                fetched_date TEXT NOT NULL,
                attempt_num INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'active',
                last_checked_at TEXT
            )
            """
        )
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(cookies)").fetchall()}
        if "status" not in cols:
            conn.execute("ALTER TABLE cookies ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
        if "last_checked_at" not in cols:
            conn.execute("ALTER TABLE cookies ADD COLUMN last_checked_at TEXT")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_runs (
                run_date TEXT PRIMARY KEY,
                success_count INTEGER NOT NULL DEFAULT 0,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                last_status TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.commit()


def parse_netflix_cookies(text: str) -> list[str]:
    if not text:
        return []
    matches = NETFLIX_COOKIE_RE.findall(text)
    seen = set()
    result = []
    for m in matches:
        # Minimum sanity length for a real NetflixId token
        if len(m) >= 30 and m not in seen:
            seen.add(m)
            result.append(m)
    return result


def get_daily_stats(run_date: str | None = None) -> dict:
    init_db()
    target_date = run_date or today_str()
    max_limit = int(os.getenv("MAX_DAILY_LIMIT", "7"))
    with get_conn() as conn:
        row = conn.execute(
            "SELECT success_count, attempt_count, last_status, updated_at FROM daily_runs WHERE run_date = ?",
            (target_date,),
        ).fetchone()
        total = conn.execute("SELECT COUNT(*) FROM cookies").fetchone()[0]
    if row is None:
        return {
            "date": target_date,
            "success_count": 0,
            "attempt_count": 0,
            "remaining": max_limit,
            "max_limit": max_limit,
            "last_status": "idle",
            "updated_at": None,
            "total_cookies": total,
        }
    success = row["success_count"]
    return {
        "date": target_date,
        "success_count": success,
        "attempt_count": row["attempt_count"],
        "remaining": max(0, max_limit - success),
        "max_limit": max_limit,
        "last_status": row["last_status"],
        "updated_at": row["updated_at"],
        "total_cookies": total,
    }


def record_attempt(status: str, success_increment: int = 0, run_date: str | None = None) -> None:
    init_db()
    target_date = run_date or today_str()
    ts = now_local().isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO daily_runs (run_date, success_count, attempt_count, last_status, updated_at)
            VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(run_date) DO UPDATE SET
                success_count = success_count + ?,
                attempt_count = attempt_count + 1,
                last_status = excluded.last_status,
                updated_at = excluded.updated_at
            """,
            (target_date, success_increment, status, ts, success_increment),
        )
        conn.commit()


def reset_daily_quota(run_date: str | None = None) -> None:
    init_db()
    target_date = run_date or today_str()
    with get_conn() as conn:
        conn.execute("DELETE FROM daily_runs WHERE run_date = ?", (target_date,))
        conn.commit()


def save_cookie(netflix_id: str, raw_message: str, attempt_num: int) -> tuple[bool, int]:
    init_db()
    ts = now_local().isoformat()
    dt = today_str()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO cookies (netflix_id, raw_message, fetched_at, fetched_date, attempt_num)
            VALUES (?, ?, ?, ?, ?)
            """,
            (netflix_id, raw_message, ts, dt, attempt_num),
        )
        inserted = cur.rowcount > 0
        total = conn.execute("SELECT COUNT(*) FROM cookies").fetchone()[0]
        conn.commit()
    return inserted, total


def import_existing_cookies_txt(cookies_path: Path = COOKIES_TXT_PATH) -> int:
    init_db()
    if not cookies_path.exists():
        return 0
    content = cookies_path.read_text(encoding="utf-8", errors="ignore")
    found = parse_netflix_cookies(content)
    imported = 0
    for c in found:
        inserted, _ = save_cookie(c, "[imported from existing cookies.txt]", 0)
        if inserted:
            imported += 1
    return imported


def sync_cookies_txt(cookies_path: Path = COOKIES_TXT_PATH) -> int:
    init_db()
    with get_conn() as conn:
        rows = conn.execute("SELECT netflix_id FROM cookies ORDER BY id ASC").fetchall()
    ordered = [r["netflix_id"] for r in rows]
    formatted = "\n\n".join(ordered) + ("\n" if ordered else "")
    cookies_path.write_text(formatted, encoding="utf-8")
    return len(ordered)


def get_all_cookies(newest_first: bool = False) -> list[dict]:
    init_db()
    order = "DESC" if newest_first else "ASC"
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, netflix_id, fetched_at, fetched_date, attempt_num, status, last_checked_at FROM cookies ORDER BY id {order}"
        ).fetchall()
    return [dict(r) for r in rows]


def mark_cookie_alive(cookie_id: int) -> None:
    init_db()
    ts = now_local().isoformat()
    with get_conn() as conn:
        conn.execute(
            "UPDATE cookies SET status = 'active', last_checked_at = ? WHERE id = ?",
            (ts, cookie_id),
        )
        conn.commit()


def delete_cookie(cookie_id: int) -> None:
    init_db()
    with get_conn() as conn:
        conn.execute("DELETE FROM cookies WHERE id = ?", (cookie_id,))
        conn.commit()


def get_latest_cookies(limit: int = 7) -> list[dict]:
    init_db()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, netflix_id, fetched_at, fetched_date, attempt_num, status, last_checked_at FROM cookies ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_setting(key: str, default: str | None = None) -> str | None:
    init_db()
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    init_db()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()
