# Owner brief

The morning note is filtered in Python before it is written or sent. A model is not asked to summarise the inbox.

An item is in the main note only when at least one is true:

- `action_required` is true
- it has a due date, an amount due, an expiry, or a cancellation or deactivation risk
- it is a pending approval waiting on the owner

Everything else is FYI.

These are never named, even if a classifier marks them urgent:

- class `promotional`
- class `account_notification` with no action requested
- a statement-available email with no amount due and no due date

They share one line: `FYI: N statements / promos filed, no action needed.`

Pending approvals of one type are one line. The line has the count, the oldest date, and the age in days. Titles are not listed.

Each count appears once. There is no separate Recommended Actions section. The red and yellow lines are the recommendations. The note must not say that no recommendation is justified when a red or yellow item exists.

One line per item: verb, thing, risk or deadline, date. No raw sender address. No repeated Reason, Why, or Consequence fields.

```
Brief — [Date]

🔴 DO TODAY (n)
🟡 DECIDE (n)
🟢 CLEAR
FYI: [one line]
```

Red and yellow together hold at most 3 items. The note is at most 120 words. Omit CLEAR when nothing is clear.

When nothing is actionable:

`Brief — [Date]: Nothing needs you today. No bills, approvals, or commitments due.`
