"""Telegram cards for the owner brief.

One local long-poll process. No webhook. Approval stores the decision and
does not publish, send mail, or write back to Gmail.

    python -m telegram_actions
"""

from __future__ import annotations

import logging
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    snooze_until TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actions_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    action TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    telegram_user_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS content_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL
);
"""

_ACTIONS = {
    "done",
    "snooze1d",
    "snooze1w",
    "skip",
    "keep",
    "details",
    "note",
    "approve",
    "revise",
    "reject",
    "preview",
    "undo",
}
_TERMINAL = {"done", "skipped", "approved", "rejected"}


def apply_schema(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA_SQL.split(";"):
        sql = statement.strip()
        if sql:
            conn.execute(sql)


def ensure_schema(db_path: str | Path) -> None:
    with _connect(db_path) as conn:
        apply_schema(conn)


def hidden_source_ids(db_path: str | Path, today: date) -> set[str]:
    """Sources the next brief must leave out."""
    if not Path(db_path).exists():
        return set()
    try:
        with _connect(db_path) as conn:
            if not _table(conn, "items"):
                return set()
            rows = conn.execute(
                "SELECT source_id, status, snooze_until FROM items"
            ).fetchall()
    except sqlite3.Error:
        return set()
    hidden: set[str] = set()
    for source_id, status, snooze_until in rows:
        source = str(source_id or "")
        if _is_hidden(status, snooze_until, today):
            hidden.update(_expand_source(source))
    return hidden


def refresh_cards(
    db_path: str | Path,
    today: date | None = None,
    now: datetime | None = None,
    limit: int | None = 3,
) -> list[dict[str, Any]]:
    """Create cards for mail that is still waiting. Done and skipped rows stay as they are."""
    from briefing import _pending_rows

    moment = now or datetime.now(timezone.utc)
    day = today or moment.date()
    try:
        from desk_work import list_commitments

        commitments = list_commitments(db_path, ("open", "blocked"))
    except Exception:
        commitments = []
    return sync_cards(db_path, _pending_rows(db_path), commitments, day, moment, limit)


def sync_cards(
    db_path: str | Path,
    rows: list[dict[str, Any]],
    commitments: list[dict[str, Any]],
    today: date,
    now: datetime | None = None,
    limit: int | None = 3,
) -> list[dict[str, Any]]:
    """One open card per brief line. The morning send keeps three. /list keeps all of them."""
    from action_brief import select_owner_items

    moment = now or datetime.now(timezone.utc)
    do_today, decide, _clear, _fyi = select_owner_items(
        rows, commitments, today, hidden_source_ids(db_path, today)
    )
    chosen = do_today + decide
    if limit is not None:
        chosen = chosen[:limit]
    cards = []
    for entry in chosen:
        sources = [str(source) for source in entry.get("source_ids") or [] if source]
        kind = str(entry.get("kind") or "email")
        title = str(entry.get("title") or entry.get("line") or "Item")
        if kind == "approval" and len(sources) > 1:
            names = entry.get("source_titles") or {}
            card = ensure_item(db_path, "approval", "group:" + ",".join(sources), title, moment)
            for source in sources:
                ensure_item(db_path, "approval", source, str(names.get(source) or title), moment)
            cards.append(card)
            continue
        source = sources[0] if sources else title[:40]
        cards.append(ensure_item(db_path, kind, source, title, moment))
    return cards


def card_payload(item: dict[str, Any]) -> dict[str, Any]:
    """The button message sent after the plain summary."""
    return {
        "text": _card_text(item),
        "reply_markup": {"inline_keyboard": _buttons(item)},
    }


def create_content(
    db_path: str | Path,
    title: str,
    body: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    moment = now or datetime.now(timezone.utc)
    item = ensure_item(db_path, "content", f"draft:{title}", title, moment)
    with _connect(db_path) as conn:
        version = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM content_drafts WHERE item_id = ?",
            (item["id"],),
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO content_drafts (item_id, version, body, status)
            VALUES (?, ?, ?, 'draft')
            """,
            (item["id"], int(version) + 1, body),
        )
    return item


def handle_callback(
    db_path: str | Path,
    data: str,
    *,
    user_id: str,
    allow_user: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Apply one button tap. A rejected user and a second Done do not write a new done row."""
    moment = now or datetime.now(timezone.utc)
    if not _allowed(user_id, allow_user):
        logger.warning("Telegram action ignored for a user outside the allowlist")
        return {"accepted": False, "answer": "", "edit": None}
    parsed = parse_callback(data)
    if parsed is None:
        return {"accepted": False, "answer": "That button is not valid.", "edit": None}
    action, item_id = parsed
    ensure_schema(db_path)
    with _connect(db_path) as conn:
        item = _item(conn, item_id)
        if item is None:
            return {"accepted": False, "answer": "That item is gone.", "edit": None}
        if action == "undo":
            return _undo(conn, item, user_id, moment)
        if action in {"details", "preview"}:
            return _inspect(conn, item, action, user_id, moment)
        if action in {"note", "revise"}:
            return _prompt(conn, item, action, user_id, moment)
        if action == "keep" and str(item["source_id"]).startswith("group:"):
            body = f"Send /details {item['id']} and then /keep a role id."
            return {"accepted": True, "answer": body, "text": body, "edit": None, "changed": False}
        if action == "keep" and item["kind"] != "approval":
            body = "Use /done for that item."
            return {"accepted": False, "answer": body, "text": body, "edit": None, "changed": False}
        if item["status"] in _TERMINAL:
            return {"accepted": True, "answer": "Already done", "edit": None, "changed": False}
        result = _apply(conn, item, action, user_id, moment, "")
        desk = result.pop("desk", [])
    for source_id, keep in desk:
        _decide_role(db_path, source_id, keep)
    return result


def handle_text(
    db_path: str | Path,
    text: str,
    *,
    user_id: str,
    allow_user: str | None = None,
    now: datetime | None = None,
    reply_to: str = "",
) -> dict[str, Any] | None:
    """Commands, a note reply, or done/snooze/skip on a card. None lets the chat path answer."""
    moment = now or datetime.now(timezone.utc)
    raw = (text or "").strip()
    if not raw:
        return None
    if not _allowed(user_id, allow_user):
        logger.warning("Telegram action ignored for a user outside the allowlist")
        return {"accepted": False, "answer": "", "text": ""}
    ensure_schema(db_path)
    if raw.startswith("/"):
        return _command(db_path, raw, user_id, moment)
    with _connect(db_path) as conn:
        waiting = _open_prompt(conn, user_id)
    if waiting is not None:
        return _store_reply(db_path, waiting, raw, user_id, moment)
    card_id = _card_id(reply_to)
    word = raw.lower()
    if card_id and word in {"done", "skip", "snooze", "snooze 1d", "snooze 1w"}:
        action = {"done": "done", "skip": "skip", "snooze": "snooze1d", "snooze 1d": "snooze1d", "snooze 1w": "snooze1w"}[word]
        return handle_callback(
            db_path,
            f"{action}:{card_id}",
            user_id=user_id,
            allow_user=allow_user or user_id,
            now=moment,
        )
    return None


def _without_group_members(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The group card stands for its members. /list does not repeat each title."""
    covered: set[str] = set()
    for item in items:
        if str(item.get("source_id") or "").startswith("group:"):
            covered.update(_expand_source(str(item["source_id"])))
    return [item for item in items if item.get("source_id") not in covered]


_LIST_FILTERS = {
    "": ("open", "snoozed", "revision_requested"),
    "done": ("done",),
    "skipped": ("skipped",),
}


def list_open(db_path: str | Path, which: str = "") -> list[dict[str, Any]]:
    """Default is what still needs you. done, skipped, and all narrow or widen that."""
    ensure_schema(db_path)
    choice = which.strip().lower()
    with _connect(db_path) as conn:
        if choice == "all":
            rows = conn.execute(
                """
                SELECT id, kind, source_id, title, status, snooze_until, created_at, updated_at
                FROM items
                ORDER BY created_at, id
                """
            ).fetchall()
        else:
            statuses = _LIST_FILTERS.get(choice)
            if statuses is None:
                return []
            marks = ",".join("?" for _ in statuses)
            rows = conn.execute(
                f"""
                SELECT id, kind, source_id, title, status, snooze_until, created_at, updated_at
                FROM items
                WHERE status IN ({marks})
                ORDER BY created_at, id
                """,
                statuses,
            ).fetchall()
    return [_row_item(row) for row in rows]


def log_count(db_path: str | Path, item_id: str, action: str) -> int:
    with _connect(db_path) as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM actions_log WHERE item_id = ? AND action = ?",
                (item_id, action),
            ).fetchone()[0]
        )


def latest_note(db_path: str | Path, item_id: str) -> str:
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT note FROM actions_log
            WHERE item_id = ? AND note != ''
            ORDER BY id DESC LIMIT 1
            """,
            (item_id,),
        ).fetchone()
    return "" if row is None else str(row[0])


def get_item(db_path: str | Path, item_id: str) -> dict[str, Any] | None:
    with _connect(db_path) as conn:
        return _item(conn, item_id)


def get_by_source(db_path: str | Path, source_id: str) -> dict[str, Any] | None:
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, kind, source_id, title, status, snooze_until, created_at, updated_at
            FROM items WHERE source_id = ?
            """,
            (source_id,),
        ).fetchone()
    return None if row is None else _row_item(row)


def send_brief_cards(db_path: str | Path, today: date | None = None) -> int:
    """Send the cards after the plain summary. Missing Telegram config sends nothing."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip() or os.getenv("TELEGRAM_USER_ID", "").strip()
    if not token or not chat_id:
        return 0
    day = today or datetime.now().astimezone().date()
    try:
        cards = refresh_cards(db_path, day)
    except Exception:
        logger.warning("Telegram cards could not be built")
        return 0
    from telegram_inbox import send_reply

    sent = 0
    for card in cards:
        payload = card_payload(card)
        try:
            send_reply(payload["text"], token, chat_id, payload["reply_markup"])
            sent += 1
        except Exception:
            logger.warning("Telegram card could not be sent")
    return sent


def parse_callback(data: str) -> tuple[str, str] | None:
    raw = (data or "").strip()
    if not raw or len(raw.encode("utf-8")) > 64 or raw.count(":") != 1:
        return None
    action, item_id = raw.split(":", 1)
    if action not in _ACTIONS or not item_id or len(item_id) > 16:
        return None
    return action, item_id


def ensure_item(
    db_path: str | Path,
    kind: str,
    source_id: str,
    title: str,
    now: datetime,
) -> dict[str, Any]:
    ensure_schema(db_path)
    stamp = _iso(now)
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, kind, source_id, title, status, snooze_until, created_at, updated_at
            FROM items WHERE source_id = ?
            """,
            (source_id,),
        ).fetchone()
        if row is not None:
            current = _row_item(row)
            if title and current["title"] != title:
                conn.execute(
                    "UPDATE items SET title = ?, updated_at = ? WHERE id = ?",
                    (title, stamp, current["id"]),
                )
                current["title"] = title
            return current
        item_id = _new_id(conn)
        conn.execute(
            """
            INSERT INTO items (
                id, kind, source_id, title, status, snooze_until, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'open', '', ?, ?)
            """,
            (item_id, kind, source_id, title, stamp, stamp),
        )
        return _item(conn, item_id) or {}


def main() -> None:
    """Block on local long polling. The laptop desk does not poll beside this."""
    if not os.getenv("TELEGRAM_CHAT_ID", "").strip() and os.getenv("TELEGRAM_USER_ID", "").strip():
        os.environ["TELEGRAM_CHAT_ID"] = os.environ["TELEGRAM_USER_ID"].strip()
    from telegram_inbox import _loop

    _loop()


def _command(db_path: str | Path, text: str, user_id: str, now: datetime) -> dict[str, Any] | None:
    parts = text.split(maxsplit=2)
    command = parts[0].split("@", 1)[0].lower()
    if command == "/list":
        which = parts[1].strip().lower() if len(parts) > 1 else ""
        if which not in {"", "all", "done", "skipped"}:
            body = "Use /list, /list all, /list done, or /list skipped."
            return {"accepted": False, "answer": body, "text": body, "edit": None}
        refresh_cards(db_path, now=now, limit=None)
        items = _without_group_members(list_open(db_path, which))
        lines = [f"{item['id']} {item['status']} {item['kind']} {item['title']}" for item in items]
        empty = {
            "": "Nothing is waiting.",
            "all": "Nothing recorded.",
            "done": "Nothing is done.",
            "skipped": "Nothing is skipped.",
        }[which]
        body = "\n".join(lines) if lines else empty
        return {"accepted": True, "answer": body, "text": body, "edit": None}
    if command not in {"/done", "/skip", "/keep", "/details", "/snooze", "/approve", "/feedback", "/undo"}:
        return None
    if len(parts) < 2:
        return {"accepted": False, "answer": f"Usage: {command} <id>", "text": f"Usage: {command} <id>", "edit": None}
    item_id = parts[1]
    if command == "/done":
        return handle_callback(db_path, f"done:{item_id}", user_id=user_id, allow_user=user_id, now=now)
    if command == "/skip":
        return handle_callback(db_path, f"skip:{item_id}", user_id=user_id, allow_user=user_id, now=now)
    if command == "/keep":
        return handle_callback(db_path, f"keep:{item_id}", user_id=user_id, allow_user=user_id, now=now)
    if command == "/details":
        return handle_callback(db_path, f"details:{item_id}", user_id=user_id, allow_user=user_id, now=now)
    if command == "/undo":
        return handle_callback(db_path, f"undo:{item_id}", user_id=user_id, allow_user=user_id, now=now)
    if command == "/approve":
        return handle_callback(db_path, f"approve:{item_id}", user_id=user_id, allow_user=user_id, now=now)
    if command == "/snooze":
        window = parts[2].strip().lower() if len(parts) > 2 else "1d"
        action = "snooze1w" if window in {"1w", "w", "week"} else "snooze1d"
        return handle_callback(db_path, f"{action}:{item_id}", user_id=user_id, allow_user=user_id, now=now)
    note = parts[2] if len(parts) > 2 else ""
    return _store_feedback(db_path, item_id, note, user_id, now)


def _store_feedback(db_path: str | Path, item_id: str, note: str, user_id: str, now: datetime) -> dict[str, Any]:
    with _connect(db_path) as conn:
        item = _item(conn, item_id)
        if item is None:
            return {"accepted": False, "answer": "That item is gone.", "text": "That item is gone.", "edit": None}
        return _write_note(conn, item, note, user_id, now, "feedback")


def _store_reply(
    db_path: str | Path,
    waiting: dict[str, str],
    note: str,
    user_id: str,
    now: datetime,
) -> dict[str, Any]:
    with _connect(db_path) as conn:
        item = _item(conn, waiting["item_id"])
        if item is None:
            return {"accepted": False, "answer": "That item is gone.", "text": "That item is gone.", "edit": None}
        kind = "revise" if waiting["action"] == "prompt_revise" else "note"
        return _write_note(conn, item, note, user_id, now, kind)


def _write_note(conn: sqlite3.Connection, item: dict[str, Any], note: str, user_id: str, now: datetime, action: str) -> dict[str, Any]:
    status = "revision_requested" if item["kind"] == "content" else "open"
    _set_status(conn, item["id"], status, "", now)
    _log(conn, item["id"], action, note, user_id, now)
    text = f"Noted · {_stamp(now)}\n{item['title']}"
    updated = _item(conn, item["id"]) or item
    return {
        "accepted": True,
        "answer": "Noted",
        "text": text,
        "edit": {"text": text, "buttons": _buttons(updated, undo=True)},
        "changed": True,
    }


def _apply(
    conn: sqlite3.Connection,
    item: dict[str, Any],
    action: str,
    user_id: str,
    now: datetime,
    note: str,
) -> dict[str, Any]:
    status, snooze = _next_status(item, action, now)
    _set_status(conn, item["id"], status, snooze, now)
    source = str(item["source_id"])
    desk: list[tuple[str, bool]] = []
    if action == "skip" and source.startswith("group:"):
        for member in _expand_source(source):
            row = conn.execute("SELECT status FROM items WHERE source_id = ?", (member,)).fetchone()
            if row is not None and row[0] in _TERMINAL and row[0] != "skipped":
                continue
            conn.execute(
                "UPDATE items SET status = 'skipped', updated_at = ? WHERE source_id = ?",
                (_iso(now), member),
            )
            desk.append((member, False))
        _settle_group(conn, source, now)
    elif action in {"keep", "skip"} and item["kind"] == "approval" and not source.startswith("group:"):
        desk.append((source, action == "keep"))
        _settle_group(conn, source, now)
    _log(conn, item["id"], action, note, user_id, now)
    label = _outcome(action, now)
    text = f"{label}\n{item['title']}"
    return {
        "accepted": True,
        "answer": label.split(" · ", 1)[0],
        "text": text,
        "edit": {"text": text, "buttons": _buttons(item, undo=True)},
        "changed": True,
        "desk": desk,
    }


def _undo(conn: sqlite3.Connection, item: dict[str, Any], user_id: str, now: datetime) -> dict[str, Any]:
    if item["status"] == "open" and not item["snooze_until"]:
        return {"accepted": True, "answer": "Already done", "edit": None, "changed": False}
    last = _last_change(conn, item["id"])
    if last is None or not _within_undo(last, now):
        return {"accepted": True, "answer": "Undo expired", "edit": None, "changed": False}
    _set_status(conn, item["id"], "open", "", now)
    if str(item["source_id"]).startswith("group:"):
        for source in _expand_source(item["source_id"]):
            conn.execute(
                "UPDATE items SET status = 'open', snooze_until = '', updated_at = ? WHERE source_id = ?",
                (_iso(now), source),
            )
    _log(conn, item["id"], "undo", "", user_id, now)
    updated = _item(conn, item["id"]) or item
    text = f"Undone · {_stamp(now)}\n{item['title']}"
    return {
        "accepted": True,
        "answer": "Undone",
        "text": text,
        "edit": {"text": text, "buttons": _buttons(updated)},
        "changed": True,
    }


def _inspect(conn: sqlite3.Connection, item: dict[str, Any], action: str, user_id: str, now: datetime) -> dict[str, Any]:
    _log(conn, item["id"], action, "", user_id, now)
    if action == "preview":
        row = conn.execute(
            "SELECT body FROM content_drafts WHERE item_id = ? ORDER BY version DESC LIMIT 1",
            (item["id"],),
        ).fetchone()
        body = "" if row is None else str(row[0])
        return {"accepted": True, "answer": body or item["title"], "edit": None, "changed": False}
    body = _details_text(conn, item)
    short = "Roles listed." if str(item["source_id"]).startswith("group:") else body[:180]
    return {"accepted": True, "answer": short, "text": body, "edit": None, "changed": False}


def _details_text(conn: sqlite3.Connection, item: dict[str, Any]) -> str:
    source = str(item["source_id"])
    if source.startswith("group:"):
        lines = [item["title"], "", "Keep or skip one role:"]
        for member in _expand_source(source):
            row = conn.execute(
                "SELECT id, status, title FROM items WHERE source_id = ?",
                (member,),
            ).fetchone()
            if row is None:
                continue
            lines.append(f"{row[0]} {row[1]} {row[2]}")
        lines.extend(["", "Send /keep <id> or /skip <id>."])
        return "\n".join(lines)
    if item["kind"] == "approval":
        return f"{item['status']}: {item['title']}\n\nSend /keep {item['id']} or /skip {item['id']}."
    return f"{item['status']}: {item['title']}"


def _decide_role(db_path: str | Path, source_id: str, keep: bool) -> None:
    """Record the desk decision. A missing pending row still leaves the card updated."""
    try:
        from desk_work import choose_role

        choose_role(db_path, source_id, keep)
    except Exception:
        logger.warning("Role decision could not be saved on the desk")


def _settle_group(conn: sqlite3.Connection, source_id: str, now: datetime) -> None:
    rows = conn.execute("SELECT id, source_id FROM items WHERE source_id LIKE 'group:%'").fetchall()
    for group_id, group_source in rows:
        members = _expand_source(str(group_source))
        if source_id not in members and source_id != str(group_source):
            continue
        statuses = []
        for member in members:
            row = conn.execute("SELECT status FROM items WHERE source_id = ?", (member,)).fetchone()
            if row is not None:
                statuses.append(str(row[0]))
        if not statuses or any(status not in _TERMINAL for status in statuses):
            continue
        status = "skipped" if all(status == "skipped" for status in statuses) else "done"
        _set_status(conn, str(group_id), status, "", now)


def _prompt(conn: sqlite3.Connection, item: dict[str, Any], action: str, user_id: str, now: datetime) -> dict[str, Any]:
    prompt_action = "prompt_revise" if action == "revise" else "prompt_note"
    _log(conn, item["id"], prompt_action, "", user_id, now)
    text = f"Reply with a note for [{item['id']}]"
    return {
        "accepted": True,
        "answer": "Reply with a note",
        "text": text,
        "edit": None,
        "send": {"text": text, "reply_markup": {"force_reply": True}},
        "changed": False,
    }


def _next_status(item: dict[str, Any], action: str, now: datetime) -> tuple[str, str]:
    if action == "done" or action == "keep":
        return "done", ""
    if action == "skip":
        return "skipped", ""
    if action == "approve":
        return "approved", ""
    if action == "reject":
        return "rejected", ""
    if action == "snooze1d":
        return "snoozed", (now.date() + timedelta(days=1)).isoformat()
    if action == "snooze1w":
        return "snoozed", (now.date() + timedelta(days=7)).isoformat()
    return item["status"], item["snooze_until"]


def _outcome(action: str, now: datetime) -> str:
    names = {
        "done": "Done",
        "keep": "Kept",
        "skip": "Skipped",
        "approve": "Approved",
        "reject": "Rejected",
        "snooze1d": "Snoozed 1d",
        "snooze1w": "Snoozed 1w",
    }
    return f"{names.get(action, action)} · {_stamp(now)}"


def _buttons(item: dict[str, Any], undo: bool = False) -> list[list[dict[str, str]]]:
    item_id = item["id"]
    if undo:
        return [[{"text": "Undo", "callback_data": f"undo:{item_id}"}]]
    if item["kind"] == "content":
        return [[
            {"text": "Approve", "callback_data": f"approve:{item_id}"},
            {"text": "Revise", "callback_data": f"revise:{item_id}"},
            {"text": "Reject", "callback_data": f"reject:{item_id}"},
            {"text": "Preview", "callback_data": f"preview:{item_id}"},
        ]]
    skip = "Skip all" if str(item["source_id"]).startswith("group:") else "Skip"
    return [
        [
            {"text": "Done", "callback_data": f"done:{item_id}"},
            {"text": "Snooze 1d", "callback_data": f"snooze1d:{item_id}"},
            {"text": "Snooze 1w", "callback_data": f"snooze1w:{item_id}"},
        ],
        [
            {"text": skip, "callback_data": f"skip:{item_id}"},
            {"text": "Details", "callback_data": f"details:{item_id}"},
            {"text": "Add note", "callback_data": f"note:{item_id}"},
        ],
    ]


def _card_text(item: dict[str, Any]) -> str:
    return f"[{item['id']}] {item['kind']}\n{item['title']}"


def _card_id(reply_to: str) -> str:
    import re

    match = re.search(r"\[([0-9a-f]{4,16})\]", reply_to or "")
    return match.group(1) if match else ""


def _allowed(user_id: str, allow_user: str | None) -> bool:
    allowed = (allow_user if allow_user is not None else "").strip()
    if not allowed:
        allowed = os.getenv("TELEGRAM_USER_ID", "").strip() or os.getenv("TELEGRAM_CHAT_ID", "").strip()
    return bool(allowed) and str(user_id) == allowed


def _is_hidden(status: str, snooze_until: str, today: date) -> bool:
    if status in _TERMINAL or status == "revision_requested":
        return True
    if status == "snoozed" and snooze_until:
        try:
            return date.fromisoformat(snooze_until[:10]) > today
        except ValueError:
            return False
    return False


def _expand_source(source: str) -> set[str]:
    if source.startswith("group:"):
        return {part for part in source.split(":", 1)[1].split(",") if part}
    return {source} if source else set()


def _open_prompt(conn: sqlite3.Connection, user_id: str) -> dict[str, str] | None:
    row = conn.execute(
        """
        SELECT item_id, action FROM actions_log
        WHERE telegram_user_id = ?
        ORDER BY id DESC LIMIT 1
        """,
        (str(user_id),),
    ).fetchone()
    if row is None or row[1] not in {"prompt_note", "prompt_revise"}:
        return None
    return {"item_id": str(row[0]), "action": str(row[1])}


def _last_change(conn: sqlite3.Connection, item_id: str) -> str | None:
    row = conn.execute(
        """
        SELECT action, created_at FROM actions_log
        WHERE item_id = ? AND action NOT IN ('details', 'preview', 'prompt_note', 'prompt_revise')
        ORDER BY id DESC LIMIT 1
        """,
        (item_id,),
    ).fetchone()
    if row is None or row[0] == "undo":
        return None
    return str(row[1])


def _within_undo(created_at: str, now: datetime) -> bool:
    try:
        logged = datetime.fromisoformat(created_at)
    except ValueError:
        return False
    if logged.tzinfo is None and now.tzinfo is not None:
        logged = logged.replace(tzinfo=now.tzinfo)
    if logged.tzinfo is not None and now.tzinfo is None:
        now = now.replace(tzinfo=logged.tzinfo)
    return now - logged <= timedelta(hours=24)


def _set_status(conn: sqlite3.Connection, item_id: str, status: str, snooze_until: str, now: datetime) -> None:
    conn.execute(
        "UPDATE items SET status = ?, snooze_until = ?, updated_at = ? WHERE id = ?",
        (status, snooze_until, _iso(now), item_id),
    )


def _log(conn: sqlite3.Connection, item_id: str, action: str, note: str, user_id: str, now: datetime) -> None:
    conn.execute(
        """
        INSERT INTO actions_log (item_id, action, note, telegram_user_id, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (item_id, action, note, str(user_id), _iso(now)),
    )


def _item(conn: sqlite3.Connection, item_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT id, kind, source_id, title, status, snooze_until, created_at, updated_at
        FROM items WHERE id = ?
        """,
        (item_id,),
    ).fetchone()
    return None if row is None else _row_item(row)


def _row_item(row: sqlite3.Row | tuple) -> dict[str, Any]:
    return {
        "id": row[0],
        "kind": row[1],
        "source_id": row[2],
        "title": row[3],
        "status": row[4],
        "snooze_until": row[5] or "",
        "created_at": row[6],
        "updated_at": row[7],
    }


def _new_id(conn: sqlite3.Connection) -> str:
    for _ in range(8):
        item_id = secrets.token_hex(2)
        taken = conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone()
        if taken is None:
            return item_id
    return secrets.token_hex(4)


def _table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


@contextmanager
def _connect(db_path: str | Path):
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def _stamp(moment: datetime) -> str:
    return f"{moment.strftime('%b')} {moment.day}, {moment.year} {moment.strftime('%H:%M')}"


if __name__ == "__main__":
    main()
