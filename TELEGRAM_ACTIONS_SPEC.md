# Telegram actions

Two-way actions on the owner brief. The morning summary stays a plain message. Cards under it carry the buttons.

If the current Telegram code only sends messages (one-way sendMessage), add a long-polling listener in a separate process. Do not require a public webhook. This runs locally.

Run it with `python -m telegram_actions`. The desk poll stays off on a laptop (`KHURSHEED_TELEGRAM_POLL` unset) so only one process calls getUpdates. The listener uses the existing urllib client. It asks for `message` and `callback_query`.

## Data model

SQLite. Migration 14 on an existing database.

```
items: id (short, e.g. a3f9), kind (email|task|approval|content),
  source_id, title, status, snooze_until, created_at, updated_at
actions_log: id, item_id, action, note, telegram_user_id, created_at
content_drafts: id, item_id, version, body, status
```

## Callbacks

`callback_data` format: `<action>:<short_id>` only. Max 64 bytes.

Allowlist: only the Telegram user id in `TELEGRAM_USER_ID` (or `TELEGRAM_CHAT_ID` when the user id is unset) can act. Log and ignore everyone else.

Every handler is idempotent. A second tap on a completed item changes nothing and answers `Already done`.

## Buttons

email/task card: Done, Snooze 1d, Snooze 1w, Skip, Details, Add note

A grouped approval card uses Skip all in place of Skip. `/details <id>` names each role with its own id. `/keep <id>` keeps that role. `/skip <id>` drops that role. `/skip` on the group id drops every role still waiting.

content card: Approve, Revise, Reject, Preview

After an action, edit the original message to show the outcome and a timestamp, and replace the buttons with a single Undo button. Undo is valid for 24 hours. Undo restores `status = open` and logs it.

Approval records the decision only. v1 does not publish approved content, send email, or sync Done back to Gmail.

## Feedback

Revise and Add note send a ForceReply prompt tied to that item. The next reply is stored in `actions_log.note`. Content becomes `revision_requested`. A task or email stays open with the note attached.

Commands, as a fallback:

- `/done <id>`
- `/snooze <id> 1d`
- `/approve <id>`
- `/feedback <id> <text>`
- `/list` shows what is still waiting. `/list all` shows every item. `/list done` and `/list skipped` show only that status.
- `/undo <id>`

A plain reply to a card message also works: `done`, `snooze`, or `skip`.

## Briefing

The morning summary has no buttons. After it, send one card per actionable item, at most 3. Grouped approvals are one card.

The next briefing excludes done and skipped items, and snoozes whose date has not arrived.
