"""
SQLite store for tool call outputs.

Persists tool outputs across requests so the proxy can inject them
into history messages on subsequent turns (mimicking Warp's stateful server).
"""

import sqlite3
import os
import threading
import time

_DB_PATH = os.environ.get("TOOL_STORE_PATH", os.path.join(
    os.environ.get("WARP_PROXY_LOG_DIR", os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    "tool_store.db"
))

_local = threading.local()


def _get_conn() -> sqlite3.Connection:
    if not hasattr(_local, "conn") or _local.conn is None:
        _local.conn = sqlite3.connect(_DB_PATH, timeout=5)
        _local.conn.execute("PRAGMA journal_mode=WAL")
        _local.conn.execute("""
            CREATE TABLE IF NOT EXISTS tool_outputs (
                conversation_id TEXT NOT NULL,
                tool_call_id TEXT NOT NULL,
                output TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (conversation_id, tool_call_id)
            )
        """)
        _local.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_conv ON tool_outputs(conversation_id)
        """)
        _local.conn.commit()
    return _local.conn


def save_tool_output(conversation_id: str, tool_call_id: str, output: str):
    if not conversation_id or not tool_call_id:
        return
    conn = _get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO tool_outputs (conversation_id, tool_call_id, output, created_at) VALUES (?, ?, ?, ?)",
        (conversation_id, tool_call_id, output, time.time())
    )
    conn.commit()


def get_tool_output(conversation_id: str, tool_call_id: str) -> str | None:
    if not conversation_id or not tool_call_id:
        return None
    conn = _get_conn()
    row = conn.execute(
        "SELECT output FROM tool_outputs WHERE conversation_id = ? AND tool_call_id = ?",
        (conversation_id, tool_call_id)
    ).fetchone()
    return row[0] if row else None


def get_all_outputs(conversation_id: str) -> dict[str, str]:
    if not conversation_id:
        return {}
    conn = _get_conn()
    rows = conn.execute(
        "SELECT tool_call_id, output FROM tool_outputs WHERE conversation_id = ?",
        (conversation_id,)
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def cleanup_old(max_age_hours: int = 4380):
    _ensure_user_queries_table()
    conn = _get_conn()
    cutoff = time.time() - (max_age_hours * 3600)
    conn.execute("DELETE FROM tool_outputs WHERE created_at < ?", (cutoff,))
    conn.execute("DELETE FROM user_queries WHERE created_at < ?", (cutoff,))
    conn.commit()


def _ensure_user_queries_table():
    conn = _get_conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_queries (
            conversation_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            query TEXT NOT NULL,
            seq INTEGER NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (conversation_id, request_id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_uq_conv ON user_queries(conversation_id)
    """)
    conn.commit()


def save_user_query(conversation_id: str, request_id: str, query: str):
    """Save a user query associated with a request_id for later injection."""
    if not conversation_id or not request_id or not query:
        return
    _ensure_user_queries_table()
    conn = _get_conn()
    # Use seq = current count to preserve ordering
    row = conn.execute(
        "SELECT MAX(seq) FROM user_queries WHERE conversation_id = ?",
        (conversation_id,)
    ).fetchone()
    seq = (row[0] or 0) + 1
    conn.execute(
        "INSERT OR REPLACE INTO user_queries (conversation_id, request_id, query, seq, created_at) VALUES (?, ?, ?, ?, ?)",
        (conversation_id, request_id, query, seq, time.time())
    )
    conn.commit()


def get_user_queries(conversation_id: str) -> dict[str, str]:
    """Get all saved user queries for a conversation, keyed by request_id."""
    if not conversation_id:
        return {}
    _ensure_user_queries_table()
    conn = _get_conn()
    rows = conn.execute(
        "SELECT request_id, query FROM user_queries WHERE conversation_id = ? ORDER BY seq",
        (conversation_id,)
    ).fetchall()
    return {r[0]: r[1] for r in rows}

