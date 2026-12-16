import json
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Optional
from core.config import DATA_DIR, SESSIONS_DIR, ARCHIVE_DIR

DB_PATH = os.path.join(DATA_DIR, "accounts.db")


def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def init_db():
    with _conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                session_name   TEXT PRIMARY KEY,
                added_at       TEXT,
                notes          TEXT DEFAULT '',
                invalid_count  INTEGER DEFAULT 0,
                last_reauth    TEXT,
                last_unread    TEXT,
                last_converted TEXT
            )
        """)
        for col in ("last_converted TEXT", "invalid_reason TEXT", "manually_converted INTEGER", "cooldown_until TEXT",
                    "known_auths TEXT", "sec_flags TEXT", "profile TEXT", "last_audit TEXT", "auth_details TEXT"):
            try:
                conn.execute(f"ALTER TABLE accounts ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        conn.execute("CREATE TABLE IF NOT EXISTS auth_events (ts TEXT, session_name TEXT)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS auth_activity "
            "(session_name TEXT, auth_hash INTEGER, device TEXT, place TEXT, ip TEXT, active INTEGER, seen TEXT)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS auth_activity_idx ON auth_activity (session_name, auth_hash)")
        existing = {row[0] for row in conn.execute("SELECT session_name FROM accounts")}

    new_rows = []
    for base in (SESSIONS_DIR, ARCHIVE_DIR):
        if not os.path.isdir(base):
            continue
        for f in os.listdir(base):
            if not f.endswith(".session"):
                continue
            name = f[:-len(".session")]
            if name in existing:
                continue
            mtime = datetime.fromtimestamp(
                os.path.getmtime(os.path.join(base, f))
            ).isoformat(timespec="seconds")
            new_rows.append((name, mtime))

    if new_rows:
        with _conn() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO accounts (session_name, added_at) VALUES (?, ?)",
                new_rows,
            )


def add_account(name: str):
    with _conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO accounts (session_name, added_at) VALUES (?, ?)",
            (name, _now()),
        )


def get_account(name: str) -> Optional[dict]:
    with _conn() as conn:
        row = conn.execute(
            """SELECT session_name, added_at, notes, invalid_count, last_reauth, last_unread, last_converted, invalid_reason, manually_converted
               FROM accounts WHERE session_name = ?""",
            (name,),
        ).fetchone()
    if not row:
        return None
    return {
        "session_name": row[0],
        "added_at": row[1],
        "notes": row[2] or "",
        "invalid_count": row[3] or 0,
        "last_reauth": row[4],
        "last_unread": row[5],
        "last_converted": row[6],
        "invalid_reason": row[7],
        "manually_converted": bool(row[8]),
    }


def set_note(name: str, text: str):
    with _conn() as conn:
        conn.execute(
            "UPDATE accounts SET notes = ? WHERE session_name = ?",
            (text, name),
        )


def bump_invalid(name: str, reason: str = ""):
    with _conn() as conn:
        conn.execute(
            "UPDATE accounts SET invalid_count = invalid_count + 1, invalid_reason = ? WHERE session_name = ?",
            (reason, name),
        )


def record_login(name: str):
    with _conn() as conn:
        conn.execute("INSERT INTO auth_events (ts, session_name) VALUES (?, ?)", (_now(), name))


def log_auth_activity(name: str, rows: list[dict]):
    with _conn() as conn:
        conn.executemany(
            "INSERT INTO auth_activity (session_name, auth_hash, device, place, ip, active, seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(name, r["hash"], r["device"], r["place"], r["ip"], r["active"], _now()) for r in rows],
        )


def get_auth_activity(name: str, auth_hash: int, limit: int = 5) -> list[int]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT active FROM auth_activity WHERE session_name = ? AND auth_hash = ? "
            "ORDER BY active DESC LIMIT ?", (name, auth_hash, limit),
        ).fetchall()
    return [r[0] for r in rows]


def logins_today() -> int:
    today = datetime.now().strftime("%Y-%m-%d")
    with _conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM auth_events WHERE substr(ts, 1, 10) = ?", (today,)
        ).fetchone()[0]


def mark_reauth(name: str):
    add_account(name)
    with _conn() as conn:
        conn.execute(
            "UPDATE accounts SET last_reauth = ? WHERE session_name = ?",
            (_now(), name),
        )


def mark_unread(name: str):
    with _conn() as conn:
        conn.execute(
            "UPDATE accounts SET last_unread = ? WHERE session_name = ?",
            (_now(), name),
        )


def mark_converted(name: str, manual: bool = False):
    with _conn() as conn:
        conn.execute(
            "UPDATE accounts SET last_converted = ?, manually_converted = ? WHERE session_name = ?",
            (_now(), 1 if manual else 0, name),
        )


def clear_converted(name: str):
    with _conn() as conn:
        conn.execute(
            "UPDATE accounts SET last_converted = NULL, manually_converted = 0 WHERE session_name = ?",
            (name,),
        )


def set_cooldown(name: str, until: datetime):
    add_account(name)
    with _conn() as conn:
        conn.execute(
            "UPDATE accounts SET cooldown_until = ? WHERE session_name = ?",
            (until.isoformat(timespec="seconds"), name),
        )


def clear_cooldown(name: str):
    with _conn() as conn:
        conn.execute(
            "UPDATE accounts SET cooldown_until = NULL WHERE session_name = ?",
            (name,),
        )


def get_cooldown(name: str) -> Optional[datetime]:
    with _conn() as conn:
        row = conn.execute(
            "SELECT cooldown_until FROM accounts WHERE session_name = ?", (name,)
        ).fetchone()
    if not row or not row[0]:
        return None
    try:
        return datetime.fromisoformat(row[0])
    except ValueError:
        return None


def is_in_cooldown(name: str) -> bool:
    until = get_cooldown(name)
    return until is not None and until > datetime.now()


def get_cooldowns() -> list[tuple]:
    now = datetime.now()
    with _conn() as conn:
        rows = conn.execute(
            "SELECT session_name, cooldown_until FROM accounts WHERE cooldown_until IS NOT NULL"
        ).fetchall()
    result = []
    for name, val in rows:
        try:
            dt = datetime.fromisoformat(val)
        except (ValueError, TypeError):
            continue
        if dt > now:
            result.append((name, dt))
    return result


def get_stale_accounts(days: int) -> list[dict]:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with _conn() as conn:
        rows = conn.execute(
            """SELECT session_name, added_at, last_converted
               FROM accounts
               WHERE last_converted IS NULL OR last_converted < ?
               ORDER BY COALESCE(last_converted, added_at) ASC""",
            (cutoff,),
        ).fetchall()
    return [
        {"session_name": r[0], "added_at": r[1], "last_converted": r[2]}
        for r in rows
    ]


def get_security(name: str) -> dict:
    with _conn() as conn:
        row = conn.execute(
            "SELECT known_auths, sec_flags, profile, last_audit FROM accounts WHERE session_name = ?",
            (name,),
        ).fetchone()
    row = row or (None, None, None, None)
    last_audit = None
    if row[3]:
        try:
            last_audit = datetime.fromisoformat(row[3])
        except ValueError:
            pass
    return {
        "known_auths": json.loads(row[0]) if row[0] else None,
        "flags": json.loads(row[1]) if row[1] else {},
        "profile": json.loads(row[2]) if row[2] else {},
        "last_audit": last_audit,
    }


def save_security(name: str, known_auths: list | None, flags: dict, profile: dict, audited: bool,
                  auth_details: dict | None = None):
    add_account(name)
    with _conn() as conn:
        if auth_details is not None:
            conn.execute(
                "UPDATE accounts SET auth_details = ? WHERE session_name = ?",
                (json.dumps(auth_details, ensure_ascii=False), name),
            )
        conn.execute(
            "UPDATE accounts SET known_auths = ?, sec_flags = ?, profile = ? WHERE session_name = ?",
            (json.dumps(known_auths), json.dumps(flags, ensure_ascii=False),
             json.dumps(profile, ensure_ascii=False), name),
        )
        if audited:
            conn.execute(
                "UPDATE accounts SET last_audit = ? WHERE session_name = ?", (_now(), name)
            )


def get_account_auth_details(name: str) -> dict:
    with _conn() as conn:
        row = conn.execute(
            "SELECT auth_details FROM accounts WHERE session_name = ?", (name,)
        ).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def rename_account(old: str, new: str):
    with _conn() as conn:
        for table in ("accounts", "auth_events", "auth_activity"):
            conn.execute(f"UPDATE {table} SET session_name = ? WHERE session_name = ?", (new, old))


def get_auth_details() -> dict[str, dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT session_name, auth_details FROM accounts WHERE auth_details IS NOT NULL"
        ).fetchall()
    return {name: json.loads(raw) for name, raw in rows}


def mark_audit_attempt(name: str):
    add_account(name)
    with _conn() as conn:
        conn.execute("UPDATE accounts SET last_audit = ? WHERE session_name = ?", (_now(), name))


def audit_due(name: str, interval: timedelta) -> bool:
    last = get_security(name)["last_audit"]
    return last is None or datetime.now() - last >= interval
