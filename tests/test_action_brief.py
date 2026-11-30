"""Nov 29, 2026 fixture. The owner brief names only what needs a decision."""

from datetime import date

import unittest

from action_brief import render_owner_brief

TODAY = date(2026, 11, 29)
SENT = "2026-11-24T12:00:00+00:00"


def _mail(title: str, subject: str, sender: str = "", kind: str = "mail_notice", **payload):
    body = {"subject": subject, "from": sender, "sent_at": SENT}
    body.update(payload)
    return {
        "action_type": kind,
        "title": title,
        "payload": body,
        "created_at": SENT,
        "status": "pending",
    }


def _role(company: str) -> dict:
    return {
        "action_type": "role_candidate",
        "title": f"Fractional CTO — {company}",
        "payload": {"title": f"Fractional CTO — {company}"},
        "created_at": SENT,
        "status": "pending",
    }


def _nov29_rows() -> list[dict]:
    noise = [
        _mail("Temu", "Flash sale — shop now", "Temu <deals@temu.example>"),
        _mail("Shop Your Way", "You earned rewards credits to spend", "Shop Your Way <rewards@example>"),
        _mail("Sonesta", "20% off your next stay", "Sonesta <offers@sonesta.example>"),
        _mail("Railway", "Your deployment finished", "Railway <notify@railway.example>"),
        _mail("Bank of America", "Your statement is available", "Bank of America <statements@bofa.example>"),
        _mail("Brokerage", "Your monthly statement is here", "Broker <statements@broker.example>"),
        _mail("Card", "Your statement is available", "Card <statements@card.example>"),
    ]
    roles = [_role(name) for name in ("North", "South", "East", "West", "Oak", "Pine", "Elm")]
    atlassian = _mail(
        "Jira",
        "Subscription deactivation warning",
        "Atlassian <billing@atlassian.example>",
        kind="renewal_notice",
        vendor="Atlassian",
    )
    return [atlassian, *roles, *noise]


class Nov29BriefTests(unittest.TestCase):
    def test_nov29_names_only_the_decision(self):
        text = render_owner_brief(_nov29_rows(), [], TODAY)
        lowered = text.lower()
        for banned in ("temu", "shop your way", "sonesta", "railway"):
            self.assertNotIn(banned, lowered)
        self.assertIn("Atlassian", text)
        self.assertTrue(text.split("DO TODAY", 1)[1].split("DECIDE", 1)[0].strip().startswith("(1)\n1. "))
        self.assertIn("1. Verify Atlassian Jira subscription", text)
        self.assertEqual(lowered.count("fractional cto"), 1)
        self.assertIn("Review 7 Fractional CTO roles waiting since Nov 24 (5 days)", text)
        self.assertNotIn("North", text)
        self.assertNotIn("No recommendation is justified", text)
        self.assertNotIn("No action is requested", text)
        self.assertNotIn("Current status unverified, requiring verification", text)
        self.assertLessEqual(len(text.split()), 120)
        self.assertIn("🟢 CLEAR", text)
        self.assertIn("No bills due. No commitments due.", text)
        self.assertIn("FYI: 7 statements / promos filed, no action needed.", text)

    def test_nothing_actionable_is_one_sentence(self):
        rows = [_mail("Temu", "Flash sale — shop now")]
        text = render_owner_brief(rows, [], TODAY)
        self.assertEqual(
            text.strip(),
            "Brief — Nov 29, 2026: Nothing needs you today. No bills, approvals, or commitments due.",
        )
        self.assertNotIn("Temu", text)
