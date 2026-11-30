"""Owner brief: keep only what needs a decision, then render one short note.

Filtering happens here, before any template. A row that fails the actionable
test is counted in the FYI line and is never named.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from briefing import (
    _APPROVAL_KINDS,
    _DRAFT_KINDS,
    _account_harm,
    _alert_name,
    _due_date,
    _message_text,
    _parse_day,
    classify_email,
)

_MAX_ACTION_ITEMS = 3
_MAX_WORDS = 120


def render_owner_brief(
    rows: list[dict[str, Any]],
    commitments: list[dict[str, Any]],
    today: date,
    hidden: set[str] | None = None,
) -> str:
    """The note that is saved and sent. At most three do/decide lines."""
    do_today, decide, clear_bits, fyi_count = select_owner_items(
        rows, commitments, today, hidden
    )
    chosen = (do_today + decide)[:_MAX_ACTION_ITEMS]
    if not chosen:
        return (
            f"Brief — {_brief_date(today)}: Nothing needs you today. "
            "No bills, approvals, or commitments due."
        )
    text = _render_chosen(chosen, today, clear_bits, fyi_count)
    while len(chosen) > 1 and len(text.split()) > _MAX_WORDS:
        chosen = chosen[:-1]
        text = _render_chosen(chosen, today, clear_bits, fyi_count)
    if len(text.split()) <= _MAX_WORDS:
        return text
    return " ".join(text.split()[:_MAX_WORDS]).rstrip(".") + ".\n"


def render_owner_brief_from_db(db_path: str, today: date) -> str:
    from briefing import _pending_rows

    try:
        from desk_work import list_commitments

        commitments = list_commitments(db_path, ("open", "blocked"))
    except Exception:
        commitments = []
    hidden: set[str] = set()
    try:
        from telegram_actions import hidden_source_ids

        hidden = hidden_source_ids(db_path, today)
    except Exception:
        hidden = set()
    return render_owner_brief(_pending_rows(db_path), commitments, today, hidden)


def row_source(row: dict[str, Any]) -> str:
    """Stable id shared by a brief line, a card, and the items table."""
    return str(row.get("action_id") or row.get("source_key") or "").strip()


def select_owner_items(
    rows: list[dict[str, Any]],
    commitments: list[dict[str, Any]],
    today: date,
    hidden: set[str] | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[str], int]:
    closed = hidden or set()
    do_today: list[dict[str, str]] = []
    decide: list[dict[str, str]] = []
    approvals: list[dict[str, Any]] = []
    fyi = 0
    actionable_bills = 0

    for row in rows:
        if row_source(row) in closed:
            continue
        kind = str(row.get("action_type") or "")
        if kind in _DRAFT_KINDS:
            continue
        if kind in _APPROVAL_KINDS:
            approvals.append(row)
            continue
        if hard_suppressed(row) or not actionable(row):
            fyi += 1
            continue
        if _is_bill(row):
            actionable_bills += 1
        bucket = "today" if _needs_today(row, today) else "decide"
        item = {
            "bucket": bucket,
            "line": _mail_line(row, today),
            "kind": "email",
            "source_ids": [row_source(row)] if row_source(row) else [],
            "title": _mail_line(row, today),
        }
        if bucket == "today":
            do_today.append(item)
        else:
            decide.append(item)

    for commitment in commitments:
        if str(commitment.get("status") or "open") not in {"open", "blocked"}:
            continue
        source = str(commitment.get("commitment_id") or "").strip()
        if source in closed:
            continue
        due = _parse_day(str(commitment.get("due_on") or commitment.get("due_at") or "")[:10])
        if due is None:
            continue
        title = str(commitment.get("title") or "Commitment").strip() or "Commitment"
        if due <= today:
            when = "past due" if due < today else "due"
            line = f"{title} — {when} {_short_date(due)}."
            do_today.append(
                {
                    "bucket": "today",
                    "line": line,
                    "kind": "task",
                    "source_ids": [source] if source else [],
                    "title": line,
                }
            )
        else:
            line = f"{title} — due {_short_date(due)}."
            decide.append(
                {
                    "bucket": "decide",
                    "line": line,
                    "kind": "task",
                    "source_ids": [source] if source else [],
                    "title": line,
                }
            )

    decide = [_approval_item(approvals, today), *decide] if approvals else decide
    decide = [item for item in decide if item]

    open_due = [
        row
        for row in commitments
        if str(row.get("status") or "open") in {"open", "blocked"}
        and str(row.get("commitment_id") or "").strip() not in closed
        and _parse_day(str(row.get("due_on") or row.get("due_at") or "")[:10]) is not None
    ]
    clear: list[str] = []
    if actionable_bills == 0:
        clear.append("No bills due.")
    if not open_due:
        clear.append("No commitments due.")
    return do_today, decide, clear, fyi


def actionable(row: dict[str, Any]) -> bool:
    """True only when the owner must do something or decide something."""
    if hard_suppressed(row):
        return False
    if row.get("action_required") is True:
        return True
    if str(row.get("action_type") or "") in _APPROVAL_KINDS:
        return True
    text = _message_text(row)
    if _account_harm(text) or "deactivat" in text or "cancel" in text:
        return True
    if _due_date(row) is not None or _stated_day(text) is not None:
        return True
    if any(marker in text for marker in ("amount due", "payment due", "past due", "balance due")):
        return True
    if "expir" in text:
        return True
    return False


def hard_suppressed(row: dict[str, Any]) -> bool:
    """Never name these, even when a classifier marks them urgent."""
    kind = classify_email(row)
    text = _message_text(row)
    if kind == "promotional":
        return True
    if _statement_without_obligation(text, row):
        return True
    if kind == "account_notification" and not _account_harm(text) and "action required" not in text:
        return True
    return False


def _statement_without_obligation(text: str, row: dict[str, Any]) -> bool:
    statement = any(
        phrase in text
        for phrase in (
            "statement is available",
            "statement is here",
            "your statement",
            "monthly statement",
            "e-statement",
            "estatement",
            "bank statement",
        )
    )
    if not statement and classify_email(row) != "financial_information":
        return False
    if _due_date(row) is not None:
        return False
    if any(marker in text for marker in ("amount due", "payment due", "past due", "balance due")):
        return False
    return statement or classify_email(row) == "financial_information"


def _needs_today(row: dict[str, Any], today: date) -> bool:
    text = _message_text(row)
    if _account_harm(text) or "deactivat" in text or "cancel" in text:
        return True
    due = _due_date(row) or _stated_day(text)
    return due is not None and due <= today


def _mail_line(row: dict[str, Any], today: date) -> str:
    text = _message_text(row)
    name = _display_name(row)
    when = _row_day(row)
    stamp = _short_date(when) if when else ""
    if "deactivat" in text or ("subscription" in text and _account_harm(text)):
        dated = f" from {stamp}" if stamp else ""
        return (
            f"Verify {name} subscription — deactivation warning{dated}, "
            "status still unverified."
        )
    if any(phrase in text for phrase in ("payment failed", "payment failure", "failed payment")):
        dated = f", {stamp}" if stamp else ""
        return f"Pay {name} — failed payment{dated}, status still unverified."
    if _is_bill(row):
        due = _due_date(row)
        if due is not None:
            word = "past due" if due < today else "due"
            return f"Review {name} bill — {word} {_short_date(due)}."
        return f"Review {name} bill — amount due, status still unverified."
    due = _stated_day(text)
    if due is not None:
        word = "past due" if due < today else "due"
        return f"Review {name} — {word} {_short_date(due)}, status still unverified."
    if stamp:
        return f"Review {name} — noted {stamp}, status still unverified."
    return f"Review {name} — status still unverified."


def _display_name(row: dict[str, Any]) -> str:
    name = _alert_name(row)
    text = _message_text(row)
    if "jira" in text and "jira" not in name.lower():
        return f"{name} Jira".strip()
    return name


def _approval_item(rows: list[dict[str, Any]], today: date) -> dict[str, str] | None:
    if not rows:
        return None
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(str(row.get("action_type") or "approval"), []).append(row)
    # One decide line per type would blow the three-item cap. The owner brief
    # keeps the oldest, largest group and mentions the rest as a count.
    kind, group = max(groups.items(), key=lambda item: (len(item[1]), item[0]))
    oldest = _oldest(group)
    age = (today - oldest).days if oldest else 0
    since = _short_date(oldest) if oldest else "an unknown date"
    label = _approval_label(kind, group)
    extra = len(rows) - len(group)
    more = f" {extra} other approvals are waiting too." if extra else ""
    line = (
        f"Review {len(group)} {label} waiting since {since} ({age} days) — "
        f"keep or skip in one batch.{more}"
    )
    sources = [row_source(row) for row in group if row_source(row)]
    return {
        "bucket": "decide",
        "line": line,
        "kind": "approval",
        "source_ids": sources,
        "source_titles": {row_source(row): _role_title(row) for row in group if row_source(row)},
        "title": line,
    }


def _role_title(row: dict[str, Any]) -> str:
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    if not payload:
        from briefing import _stored_payload

        payload = _stored_payload(row)
    title = str(payload.get("title") or row.get("title") or "Role").strip()
    return title or "Role"


def _approval_label(kind: str, rows: list[dict[str, Any]]) -> str:
    blob = " ".join(_message_text(row) + " " + str(row.get("title") or "") for row in rows).lower()
    if kind == "role_candidate" and ("fractional" in blob or "cto" in blob):
        return "Fractional CTO roles"
    if kind == "role_candidate":
        return "roles"
    if kind == "icp_candidate":
        return "companies"
    return kind.replace("_", " ")


def _oldest(rows: list[dict[str, Any]]) -> date | None:
    found: date | None = None
    for row in rows:
        day = _row_day(row)
        if day is not None and (found is None or day < found):
            found = day
    return found


def _row_day(row: dict[str, Any]) -> date | None:
    for key in ("created_at", "sent_at"):
        day = _parse_day(str(row.get(key) or "")[:10])
        if day is not None:
            return day
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    if not payload:
        from briefing import _stored_payload

        payload = _stored_payload(row)
    for key in ("sent_at", "date", "created_at"):
        day = _parse_day(str(payload.get(key) or "")[:10])
        if day is not None:
            return day
    return None


def _stated_day(text: str) -> date | None:
    import re

    match = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text)
    if match:
        return _parse_day(match.group(1))
    return None


def _is_bill(row: dict[str, Any]) -> bool:
    from priority_inbox import BILL_KINDS

    return str(row.get("action_type") or "") in BILL_KINDS


def _brief_date(day: date) -> str:
    return f"{day.strftime('%b')} {day.day}, {day.year}"


def _short_date(day: date) -> str:
    return f"{day.strftime('%b')} {day.day}"


def _render_chosen(
    chosen: list[dict[str, str]],
    today: date,
    clear_bits: list[str],
    fyi_count: int,
) -> str:
    do_count = sum(1 for item in chosen if item["bucket"] == "today")
    decide_count = len(chosen) - do_count
    lines = [f"Brief — {_brief_date(today)}", ""]
    number = 1
    if do_count:
        lines.append(f"🔴 DO TODAY ({do_count})")
        for item in chosen:
            if item["bucket"] != "today":
                continue
            lines.append(f"{number}. {item['line']}")
            number += 1
        lines.append("")
    if decide_count:
        lines.append(f"🟡 DECIDE ({decide_count})")
        for item in chosen:
            if item["bucket"] != "decide":
                continue
            lines.append(f"{number}. {item['line']}")
            number += 1
        lines.append("")
    if clear_bits:
        lines.append("🟢 CLEAR")
        lines.append(" ".join(clear_bits))
        lines.append("")
    if fyi_count == 1:
        lines.append("FYI: 1 item filed, no action needed.")
    elif fyi_count:
        lines.append(f"FYI: {fyi_count} statements / promos filed, no action needed.")
    return "\n".join(lines).rstrip() + "\n"
