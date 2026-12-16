"""SQLite storage. Every row is scoped by business_id (tenant separation)."""
import contextlib
import json
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "pearl.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS appointments(
  id TEXT PRIMARY KEY, business_id TEXT NOT NULL, customer_name TEXT, customer_phone TEXT,
  customer_email TEXT, service TEXT, staff TEXT, start TEXT NOT NULL, duration_min INTEGER,
  notes TEXT, status TEXT DEFAULT 'booked', reminder_sent INTEGER DEFAULT 0, created_at TEXT);
CREATE TABLE IF NOT EXISTS messages(
  id TEXT PRIMARY KEY, business_id TEXT NOT NULL, for_whom TEXT, caller_name TEXT,
  caller_contact TEXT, message TEXT, urgency TEXT, status TEXT DEFAULT 'unread', created_at TEXT);
CREATE TABLE IF NOT EXISTS escalations(
  id TEXT PRIMARY KEY, business_id TEXT NOT NULL, reason TEXT, summary TEXT,
  customer_contact TEXT, priority TEXT, status TEXT DEFAULT 'open', created_at TEXT);
CREATE TABLE IF NOT EXISTS sessions(
  key TEXT PRIMARY KEY, business_id TEXT NOT NULL, last_interaction_id TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY, business_id TEXT NOT NULL, session_key TEXT NOT NULL, channel TEXT,
  caller TEXT, role TEXT NOT NULL, content TEXT NOT NULL, tool_calls TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS calls(
  id TEXT PRIMARY KEY, business_id TEXT NOT NULL, call_sid TEXT UNIQUE, caller TEXT,
  status TEXT DEFAULT 'in-progress', duration_sec INTEGER DEFAULT 0, transferred_to TEXT,
  created_at TEXT, ended_at TEXT);
CREATE INDEX IF NOT EXISTS idx_appt_biz ON appointments(business_id, start);
CREATE INDEX IF NOT EXISTS idx_msg_biz ON messages(business_id, created_at);
CREATE INDEX IF NOT EXISTS idx_esc_biz ON escalations(business_id, status);
CREATE INDEX IF NOT EXISTS idx_conv_biz ON conversations(business_id, session_key, created_at);
CREATE INDEX IF NOT EXISTS idx_calls_biz ON calls(business_id, created_at);
"""

MIGRATIONS = [
    ("appointments", "reminder_sent", "INTEGER DEFAULT 0"),
    ("messages", "status", "TEXT DEFAULT 'unread'"),
]


@contextlib.contextmanager
def conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    try:
        with c:
            yield c
    finally:
        c.close()


def init_db():
    with conn() as c:
        c.executescript(SCHEMA)
        for table, col, typedef in MIGRATIONS:
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
            if col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typedef}")


init_db()


def _now():
    return datetime.now().isoformat(timespec="seconds")


def new_id():
    return uuid.uuid4().hex[:8].upper()


def insert(table: str, row: dict) -> str:
    row = {"id": new_id(), "created_at": _now(), **row}
    cols = ",".join(row)
    with conn() as c:
        c.execute(f"INSERT INTO {table}({cols}) VALUES({','.join('?' * len(row))})", list(row.values()))
    return row["id"]


def query(sql: str, args=()):
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def execute(sql: str, args=()) -> int:
    with conn() as c:
        return c.execute(sql, args).rowcount


# --- conversation sessions (so customers never repeat themselves) ---
def get_session(business_id: str, key: str) -> str | None:
    r = query("SELECT last_interaction_id FROM sessions WHERE key=? AND business_id=?", (key, business_id))
    return r[0]["last_interaction_id"] if r else None


def save_session(business_id: str, key: str, interaction_id: str):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?)", (key, business_id, interaction_id, _now()))


def clear_session(business_id: str, key: str):
    execute("DELETE FROM sessions WHERE key=? AND business_id=?", (key, business_id))


# --- conversation transcript logging ---
def log_turn(business_id: str, session_key: str, channel: str, caller: str | None,
             role: str, content: str, tool_calls: list[str] | None = None) -> str:
    return insert("conversations", {
        "business_id": business_id,
        "session_key": session_key,
        "channel": channel,
        "caller": caller or "",
        "role": role,
        "content": content,
        "tool_calls": json.dumps(tool_calls) if tool_calls else None,
    })


def list_conversations(business_id: str, limit: int = 30) -> list[dict]:
    """Return recent conversation sessions with their latest message and turn count."""
    sessions = query(
        """SELECT session_key, channel, MAX(caller) AS caller, COUNT(*) AS turns,
                  MIN(created_at) AS started_at, MAX(created_at) AS last_at
           FROM conversations WHERE business_id=?
           GROUP BY session_key ORDER BY last_at DESC LIMIT ?""",
        (business_id, limit),
    )
    for s in sessions:
        turns = query(
            "SELECT role, content, tool_calls, created_at FROM conversations "
            "WHERE business_id=? AND session_key=? ORDER BY created_at ASC, rowid ASC",
            (business_id, s["session_key"]),
        )
        s["messages"] = turns
    return sessions


# --- call tracking ---
def record_call_start(business_id: str, call_sid: str, caller: str = "") -> str:
    existing = query("SELECT id FROM calls WHERE call_sid=?", (call_sid,))
    if existing:
        return existing[0]["id"]
    return insert("calls", {
        "business_id": business_id, "call_sid": call_sid, "caller": caller, "status": "in-progress"
    })


def update_call(call_sid: str, status: str | None = None, duration_sec: int | None = None,
                transferred_to: str | None = None, ended: bool = False) -> int:
    sets, vals = [], []
    if status is not None:
        sets.append("status=?")
        vals.append(status)
    if duration_sec is not None:
        sets.append("duration_sec=?")
        vals.append(duration_sec)
    if transferred_to is not None:
        sets.append("transferred_to=?")
        vals.append(transferred_to)
    if ended:
        sets.append("ended_at=?")
        vals.append(_now())
    if not sets:
        return 0
    vals.append(call_sid)
    return execute(f"UPDATE calls SET {', '.join(sets)} WHERE call_sid=?", tuple(vals))


# --- admin status updates ---
VALID_STATUSES = {
    "appointments": {"booked", "completed", "cancelled", "no_show"},
    "messages": {"unread", "read", "handled"},
    "escalations": {"open", "in_progress", "resolved"},
}


def update_record_status(table: str, business_id: str, record_id: str, status: str) -> bool:
    if table not in VALID_STATUSES or status not in VALID_STATUSES[table]:
        raise ValueError(f"Invalid status '{status}' for {table}")
    n = execute(f"UPDATE {table} SET status=? WHERE id=? AND business_id=?", (status, record_id.upper(), business_id))
    return bool(n)


# --- analytics summary ---
def analytics(business_id: str) -> dict:
    def _count(sql, args=(business_id,)):
        rows = query(sql, args)
        return rows[0]["c"] if rows else 0

    return {
        "appointments_booked": _count("SELECT COUNT(*) AS c FROM appointments WHERE business_id=? AND status='booked'"),
        "appointments_total": _count("SELECT COUNT(*) AS c FROM appointments WHERE business_id=?"),
        "messages_unread": _count("SELECT COUNT(*) AS c FROM messages WHERE business_id=? AND status='unread'"),
        "messages_total": _count("SELECT COUNT(*) AS c FROM messages WHERE business_id=?"),
        "escalations_open": _count("SELECT COUNT(*) AS c FROM escalations WHERE business_id=? AND status='open'"),
        "escalations_total": _count("SELECT COUNT(*) AS c FROM escalations WHERE business_id=?"),
        "conversations_total": _count("SELECT COUNT(DISTINCT session_key) AS c FROM conversations WHERE business_id=?"),
        "calls_total": _count("SELECT COUNT(*) AS c FROM calls WHERE business_id=?"),
    }


def health_check() -> bool:
    try:
        query("SELECT 1")
        return True
    except Exception:
        return False
