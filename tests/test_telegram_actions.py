"""Nov 29 cards. Buttons record a decision and the next brief drops what is finished."""

import logging
import sqlite3
import tempfile
import unittest
from datetime import date
from datetime import datetime
from pathlib import Path

from action_brief import render_owner_brief
from database_migrations import DatabaseMigrations
from telegram_actions import card_payload
from telegram_actions import create_content
from telegram_actions import get_by_source
from telegram_actions import get_item
from telegram_actions import handle_callback
from telegram_actions import handle_text
from telegram_actions import hidden_source_ids
from telegram_actions import log_count
from telegram_actions import latest_note
from telegram_actions import sync_cards
from tests.test_action_brief import _nov29_rows

TODAY = date(2026, 11, 29)
NOW = datetime(2026, 11, 29, 8, 0)
OWNER = "42"


def _rows() -> list[dict]:
    rows = _nov29_rows()
    for index, row in enumerate(rows):
        row["action_id"] = f"src-{index}"
    return rows


class TelegramActionTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db = str(Path(self._tmpdir.name) / "t.db")
        self.rows = _rows()
        self.cards = sync_cards(self.db, self.rows, [], TODAY, NOW)

    def tearDown(self):
        self._tmpdir.cleanup()

    def _atlassian(self) -> dict:
        return next(card for card in self.cards if "Atlassian" in card["title"])

    def _roles(self) -> dict:
        return next(card for card in self.cards if card["kind"] == "approval")

    def _next_brief(self) -> str:
        return render_owner_brief(self.rows, [], TODAY, hidden_source_ids(self.db, TODAY))

    def test_done_edits_the_card_and_drops_atlassian_from_the_next_brief(self):
        card = self._atlassian()
        result = handle_callback(self.db, f"done:{card['id']}", user_id=OWNER, allow_user=OWNER, now=NOW)
        self.assertEqual(get_item(self.db, card["id"])["status"], "done")
        self.assertIn("Done", result["edit"]["text"])
        self.assertIn("08:00", result["edit"]["text"])
        self.assertEqual(result["edit"]["buttons"], [[{"text": "Undo", "callback_data": f"undo:{card['id']}"}]])
        self.assertNotIn("Atlassian", self._next_brief())
        summary = render_owner_brief(self.rows, [], TODAY)
        self.assertNotIn("inline_keyboard", summary)
        self.assertIn("Done", card_payload(card)["reply_markup"]["inline_keyboard"][0][0]["text"])

    def test_skip_all_skips_the_seven_roles_together(self):
        card = self._roles()
        handle_callback(self.db, f"skip:{card['id']}", user_id=OWNER, allow_user=OWNER, now=NOW)
        role_ids = [row["action_id"] for row in self.rows if row["action_type"] == "role_candidate"]
        self.assertEqual(len(role_ids), 7)
        for source in role_ids:
            self.assertEqual(get_by_source(self.db, source)["status"], "skipped")
        self.assertNotIn("Fractional CTO", self._next_brief())
        self.assertEqual(result_buttons(card), "Skip all")

    def test_revise_stores_the_reply_verbatim(self):
        item = create_content(self.db, "Launch note", "Big news #tags", NOW)
        prompted = handle_callback(
            self.db, f"revise:{item['id']}", user_id=OWNER, allow_user=OWNER, now=NOW
        )
        self.assertTrue(prompted["send"]["reply_markup"]["force_reply"])
        handle_text(
            self.db,
            "shorter, no hashtags",
            user_id=OWNER,
            allow_user=OWNER,
            now=NOW,
        )
        self.assertEqual(get_item(self.db, item["id"])["status"], "revision_requested")
        self.assertEqual(latest_note(self.db, item["id"]), "shorter, no hashtags")

    def test_a_stranger_is_ignored(self):
        card = self._atlassian()
        with self.assertLogs("telegram_actions", level=logging.WARNING) as logs:
            result = handle_callback(self.db, f"done:{card['id']}", user_id="99", allow_user=OWNER, now=NOW)
        self.assertFalse(result["accepted"])
        self.assertEqual(get_item(self.db, card["id"])["status"], "open")
        self.assertEqual(log_count(self.db, card["id"], "done"), 0)
        self.assertTrue(any("allowlist" in line for line in logs.output))

    def test_a_second_done_does_not_log_again(self):
        card = self._atlassian()
        first = handle_callback(self.db, f"done:{card['id']}", user_id=OWNER, allow_user=OWNER, now=NOW)
        second = handle_callback(self.db, f"done:{card['id']}", user_id=OWNER, allow_user=OWNER, now=NOW)
        self.assertTrue(first["changed"])
        self.assertEqual(second["answer"], "Already done")
        self.assertFalse(second["changed"])
        self.assertEqual(log_count(self.db, card["id"], "done"), 1)
        self.assertEqual(get_item(self.db, card["id"])["status"], "done")

    def test_list_filters_waiting_done_skipped_and_all(self):
        atlassian = self._atlassian()
        roles = self._roles()
        handle_callback(self.db, f"done:{atlassian['id']}", user_id=OWNER, allow_user=OWNER, now=NOW)
        handle_callback(self.db, f"skip:{roles['id']}", user_id=OWNER, allow_user=OWNER, now=NOW)

        waiting = handle_text(self.db, "/list", user_id=OWNER, allow_user=OWNER, now=NOW)["text"]
        self.assertNotIn(atlassian["id"], waiting)
        self.assertNotIn(roles["id"], waiting)

        done = handle_text(self.db, "/list done", user_id=OWNER, allow_user=OWNER, now=NOW)["text"]
        self.assertIn(f"{atlassian['id']} done ", done)
        self.assertNotIn(roles["id"], done)

        skipped = handle_text(self.db, "/list skipped", user_id=OWNER, allow_user=OWNER, now=NOW)["text"]
        self.assertIn(f"{roles['id']} skipped ", skipped)
        self.assertNotIn(atlassian["id"], skipped)

        everything = handle_text(self.db, "/list all", user_id=OWNER, allow_user=OWNER, now=NOW)["text"]
        self.assertIn(atlassian["id"], everything)
        self.assertIn(roles["id"], everything)

    def test_list_creates_a_card_for_a_waiting_email(self):
        from priority_inbox import emit_priority_action

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "mail.db")
            DatabaseMigrations(db_path).run_all_migrations(verbose=False)
            emit_priority_action(
                kind="renewal_notice",
                title="Your Jira subscription will be deactivated",
                description="Your Jira subscription will be deactivated",
                payload={
                    "from": "Atlassian <noreply@po.atlassian.net>",
                    "subject": "Your Jira subscription will be deactivated due to inactivity soon",
                    "vendor": "Atlassian",
                },
                priority=2,
                source_key="jira-warning",
                db_path=db_path,
            )
            emit_priority_action(
                kind="mail_notice",
                title="Temu",
                description="Flash sale",
                payload={"from": "Temu <deals@temu.example>", "subject": "Flash sale — shop now"},
                priority=1,
                source_key="temu-sale",
                db_path=db_path,
            )
            text = handle_text(db_path, "/list", user_id=OWNER, allow_user=OWNER, now=NOW)["text"]
        self.assertIn("Atlassian", text)
        self.assertNotIn("Temu", text)
        self.assertNotIn("Nothing is waiting", text)

    def test_details_names_each_role_and_keep_saves_one(self):
        from desk_work import list_pursuits
        from priority_inbox import emit_priority_action

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "roles.db")
            DatabaseMigrations(db_path).run_all_migrations(verbose=False)
            for company, key in (("Northwind", "role-north"), ("Oak", "role-oak")):
                emit_priority_action(
                    kind="role_candidate",
                    title=f"Fractional CTO — {company}",
                    description="One employer is hiring.",
                    payload={"title": f"Fractional CTO — {company}", "url": f"https://{company.lower()}.example/job"},
                    priority=1,
                    source_key=key,
                    db_path=db_path,
                )
            listed = handle_text(db_path, "/list", user_id=OWNER, allow_user=OWNER, now=NOW)["text"]
            group_id = listed.split()[0]
            details = handle_text(db_path, f"/details {group_id}", user_id=OWNER, allow_user=OWNER, now=NOW)["text"]
            self.assertIn("Northwind", details)
            self.assertIn("Oak", details)
            self.assertIn("/keep", details)
            role_line = next(line for line in details.splitlines() if "Northwind" in line)
            role_id = role_line.split()[0]
            kept = handle_text(db_path, f"/keep {role_id}", user_id=OWNER, allow_user=OWNER, now=NOW)
            self.assertIn("Kept", kept["text"])
            self.assertEqual(list_pursuits(db_path)[0]["title"], "Fractional CTO — Northwind")
            waiting = handle_text(db_path, "/list", user_id=OWNER, allow_user=OWNER, now=NOW)["text"]
            self.assertIn(group_id, waiting)
            oak_line = next(line for line in details.splitlines() if "Oak" in line)
            handle_text(db_path, f"/skip {oak_line.split()[0]}", user_id=OWNER, allow_user=OWNER, now=NOW)
            self.assertEqual(len(list_pursuits(db_path)), 1)


def result_buttons(card: dict) -> str:
    return card_payload(card)["reply_markup"]["inline_keyboard"][1][0]["text"]


class MigrationTests(unittest.TestCase):
    def test_migration_creates_the_three_tables(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "migrated.db")
            DatabaseMigrations(db_path).run_all_migrations(verbose=False)
            with sqlite3.connect(db_path) as conn:
                names = {
                    row[0]
                    for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
                }
                version = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 14 AND name = 'create_telegram_actions'"
                ).fetchone()
            self.assertIn("items", names)
            self.assertIn("actions_log", names)
            self.assertIn("content_drafts", names)
            self.assertIsNotNone(version)
