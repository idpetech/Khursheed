"""Inbound Telegram for the live desk.

One daemon thread in the desk process. KHURSHEED_TELEGRAM_POLL decides
whether this process takes the bot:

- 0, false, no, or off never starts the poll.
- 1, true, yes, or on starts it when TELEGRAM_BOT_TOKEN and
  TELEGRAM_CHAT_ID are both set.
- Unset starts it only when RAILWAY_ENVIRONMENT is set.

The laptop default is off, so a local desk does not poll. Railway starts
the thread as the process comes up, before a browser opens the app. A
second call does not start another thread or another process. Missing
config leaves the desk running and the thread idle.

The first start confirms updates already waiting and does not answer them.
Later text from TELEGRAM_CHAT_ID is answered on the hey-eman session. Every
other chat is ignored. The bot token and chat id are never logged.
"""

from __future__ import annotations

import json
import logging
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import certifi

from desk_settings import get_setting
from desk_settings import set_setting
from runtime import resolve_db_path


logger = logging.getLogger(__name__)

OFFSET_KEY = "telegram_update_offset"
LONG_POLL_SECONDS = 25
REPLY_LIMIT = 3500

_started = False
_lock = threading.Lock()
_POLL_ON = {"1", "true", "yes", "on"}


class TelegramPollError(Exception):
    """A poll failure whose message does not include the bot token."""


def _poll_enabled() -> bool:
    """Read KHURSHEED_TELEGRAM_POLL. A blank value follows the Railway default."""
    raw = os.getenv("KHURSHEED_TELEGRAM_POLL")
    if raw is None or not raw.strip():
        return bool(os.getenv("RAILWAY_ENVIRONMENT", "").strip())
    return raw.strip().lower() in _POLL_ON


def _poll_running() -> bool:
    return any(thread.name == "telegram-inbox" and thread.is_alive() for thread in threading.enumerate())


def start_if_configured() -> bool:
    """Start one poll thread. A refused switch, a later call, or a missing token does nothing."""
    global _started
    if not _poll_enabled():
        return False
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False
    with _lock:
        if _started or _poll_running():
            _started = True
            return False
        _started = True
    threading.Thread(target=_loop, name="telegram-inbox", daemon=True).start()
    logger.info("Telegram poll started")
    return True


def reset_for_tests() -> None:
    global _started
    with _lock:
        _started = False


def truncate_reply(content: str) -> str:
    text = (content or "").strip() or "No reply."
    if len(text) <= REPLY_LIMIT:
        return text
    return text[: REPLY_LIMIT - 1].rstrip() + "…"


def read_offset(db_path: str | Path) -> int | None:
    raw = get_setting(db_path, OFFSET_KEY, "").strip()
    if not raw:
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        return None


def next_offset(updates: list) -> int | None:
    highest = None
    for update in updates or []:
        if not isinstance(update, dict):
            continue
        update_id = update.get("update_id")
        if not isinstance(update_id, int):
            continue
        candidate = update_id + 1
        if highest is None or candidate > highest:
            highest = candidate
    return highest


def prime_offset(db_path: str | Path, token: str) -> int:
    """Confirm updates already waiting. Do not answer them."""
    saved = read_offset(db_path)
    if saved is not None:
        return saved
    offset: int | None = None
    confirmed = 0
    for _ in range(20):
        updates = fetch_updates(token, offset, 0)
        nxt = next_offset(updates)
        if nxt is None:
            break
        if offset is not None and nxt <= offset:
            break
        offset = nxt
        confirmed = nxt
    set_setting(db_path, OFFSET_KEY, str(confirmed))
    return confirmed


def fetch_updates(token: str, offset: int | None, timeout: int) -> list:
    body: dict[str, object] = {
        "timeout": timeout,
        "allowed_updates": ["message", "callback_query"],
    }
    if offset is not None:
        body["offset"] = offset
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(request, timeout=timeout + 15, context=ssl_ctx) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise TelegramPollError(f"Telegram poll failed: HTTP {exc.code}") from None
    except urllib.error.URLError:
        raise TelegramPollError("Telegram poll could not connect.") from None
    except TimeoutError:
        raise TelegramPollError("Telegram poll did not answer in time.") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        raise TelegramPollError("Telegram poll returned an unreadable reply.") from None
    if not isinstance(data, dict) or not data.get("ok"):
        raise TelegramPollError("Telegram poll was rejected.")
    result = data.get("result")
    if not isinstance(result, list):
        return []
    return result


def send_reply(text: str, token: str, chat_id: str, reply_markup: dict | None = None) -> None:
    """One message back to the configured chat. The token is not logged."""
    payload = {
        "chat_id": chat_id,
        "text": truncate_reply(text),
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    _post(token, "sendMessage", payload)


def edit_message(token: str, chat_id: str, message_id: int, text: str, reply_markup: dict | None = None) -> None:
    """Replace the card in place. The token is not logged."""
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": truncate_reply(text),
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    _post(token, "editMessageText", payload)


def answer_callback(token: str, callback_id: str, text: str) -> None:
    _post(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": (text or "")[:200]})


def _post(token: str, method: str, payload: dict) -> None:
    url = f"https://api.telegram.org/bot{token}/{method}"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(request, timeout=20, context=ssl_ctx) as response:
            if response.status >= 400:
                raise TelegramPollError(f"Telegram reply failed: HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        raise TelegramPollError(f"Telegram reply failed: HTTP {exc.code}") from None
    except urllib.error.URLError:
        raise TelegramPollError("Telegram reply could not be sent.") from None


def apply_updates(
    updates: list,
    *,
    chat_id: str,
    reply: Callable[[str], str],
    send: Callable[..., None],
    db_path: str | Path | None = None,
    now: datetime | None = None,
    present: Callable[[dict, dict], None] | None = None,
) -> int | None:
    """Answer text from one chat. Advance past every update, including ignored ones."""
    allowed = str(chat_id).strip()
    if not isinstance(updates, list):
        return None
    for update in updates:
        if not isinstance(update, dict):
            continue
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            _deliver_callback(callback, allowed, db_path, now, send, present)
            continue
        message = update.get("message")
        if not isinstance(message, dict):
            continue
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        if str(chat.get("id", "")) != allowed:
            continue
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        sender = message.get("from") if isinstance(message.get("from"), dict) else {}
        user_id = str(sender.get("id") or chat.get("id") or "")
        reply_to = ""
        quoted = message.get("reply_to_message")
        if isinstance(quoted, dict):
            reply_to = str(quoted.get("text") or "")
        if db_path and _deliver_text(db_path, text.strip(), user_id, reply_to, now, send):
            continue
        try:
            answer = reply(text.strip())
        except Exception:
            logger.warning("Telegram message could not be answered")
            answer = "That could not be answered. Nothing was sent or posted."
        try:
            send(str(answer) if answer is not None else "")
        except TelegramPollError as exc:
            logger.warning("%s", exc)
        except Exception:
            logger.warning("Telegram reply could not be sent")
    return next_offset(updates)


def _deliver_text(db_path, text: str, user_id: str, reply_to: str, now, send) -> bool:
    from telegram_actions import handle_text

    result = handle_text(db_path, text, user_id=user_id, now=now, reply_to=reply_to)
    if result is None:
        return False
    _send_result(send, result)
    return True


def _deliver_callback(callback: dict, allowed_chat: str, db_path, now, send, present) -> None:
    if not db_path:
        return
    message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    if str(chat.get("id", "")) != allowed_chat:
        return
    sender = callback.get("from") if isinstance(callback.get("from"), dict) else {}
    from telegram_actions import handle_callback

    result = handle_callback(
        db_path,
        str(callback.get("data") or ""),
        user_id=str(sender.get("id") or ""),
        now=now,
    )
    if present is not None:
        present(result, callback)
        return
    _send_result(send, result)


def _send_result(send, result: dict) -> None:
    body = result.get("text") or ""
    markup = None
    outgoing = result.get("send") if isinstance(result.get("send"), dict) else None
    if outgoing:
        body = outgoing.get("text") or body
        markup = outgoing.get("reply_markup")
    if not body and not result.get("edit"):
        return
    try:
        if body:
            send(body, markup)
            return
        edit = result.get("edit") or {}
        send(str(edit.get("text") or ""), {"inline_keyboard": edit.get("buttons") or []})
    except TypeError:
        if body or (result.get("edit") or {}).get("text"):
            send(body or result["edit"]["text"])
    except TelegramPollError as exc:
        logger.warning("%s", exc)
    except Exception:
        logger.warning("Telegram reply could not be sent")


def route_text(text: str, manager=None, agent=None) -> str:
    """Ask Enaam's path. Skill gates and CEO routing stay in that function."""
    from hey_eman_app import _answer
    from llm_agent import HeyEmanAgent
    from manager import Manager
    from mcp_registry import MCPRegistry
    from skills_bootstrap import register_default_skills

    owns_manager = manager is None
    if manager is None:
        manager = Manager()
        register_default_skills(manager)
    else:
        try:
            registry = MCPRegistry.load(db_path=manager._db_path)
            manager._mcp_registry = registry
            manager._skill_context._mcp_registry = registry
        except Exception:
            logger.warning("MCP connections could not be reloaded for Telegram")
    if agent is None:
        agent = HeyEmanAgent(manager)
    try:
        return _answer(text, manager, agent)
    finally:
        if owns_manager:
            manager.close()


def _loop() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    db_path = resolve_db_path("khursheed.db")
    try:
        from llm_agent import HeyEmanAgent
        from manager import Manager
        from skills_bootstrap import register_default_skills

        manager = Manager()
        register_default_skills(manager)
        agent = HeyEmanAgent(manager)
    except Exception:
        logger.warning("Telegram poll could not open the desk")
        return

    def reply(text: str) -> str:
        return route_text(text, manager, agent)

    try:
        offset = prime_offset(db_path, token)
    except TelegramPollError as exc:
        logger.warning("%s", exc)
        offset = read_offset(db_path) or 0
    while True:
        try:
            updates = fetch_updates(token, offset, LONG_POLL_SECONDS)
            def present(result: dict, callback: dict) -> None:
                callback_id = str(callback.get("id") or "")
                if callback_id:
                    try:
                        answer_callback(token, callback_id, str(result.get("answer") or ""))
                    except TelegramPollError as exc:
                        logger.warning("%s", exc)
                edit = result.get("edit") if isinstance(result.get("edit"), dict) else None
                message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
                if edit and message.get("message_id"):
                    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
                    try:
                        edit_message(
                            token,
                            str(chat.get("id") or chat_id),
                            int(message["message_id"]),
                            str(edit.get("text") or ""),
                            {"inline_keyboard": edit.get("buttons") or []},
                        )
                    except TelegramPollError as exc:
                        logger.warning("%s", exc)
                    return
                _send_result(lambda text, markup=None: send_reply(text, token, chat_id, markup), result)

            nxt = apply_updates(
                updates,
                chat_id=chat_id,
                reply=reply,
                send=lambda text, markup=None: send_reply(text, token, chat_id, markup),
                db_path=db_path,
                present=present,
            )
            if nxt is not None:
                offset = nxt
                set_setting(db_path, OFFSET_KEY, str(offset))
        except TelegramPollError as exc:
            logger.warning("%s", exc)
            time.sleep(5)
        except Exception:
            logger.warning("Telegram poll failed")
            time.sleep(5)
