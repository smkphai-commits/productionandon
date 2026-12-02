# Email delivery fix

## Round 1 — the attachment (fixed, but not the whole story)
The Gmail SMTP transport (STARTTLS on port 587) was never broken — same
known-good transport used since v37. What broke delivery to the Lotus
Notes/Domino mailbox was the SMK logo being attached as a real inline
MIME image (`multipart/related` > `multipart/alternative` + an attached
image with a `Content-ID`). Domino commonly quarantines/drops
attachment-carrying mail from an external relay with no bounce. Fixed by
embedding the logo as a base64 `data:` URI instead (matching the OEE
system's mail.py), so the message carries no attachment.

## Round 2 — extra headers + plain-text part
After round 1, mail still wasn't arriving even though the OEE system's
report (proven to reach the same mailbox) kept working. Comparing the two
`send_email()` functions line by line: OEE's message is a bare
`multipart/alternative` with **one HTML part only** — `Subject`, `From`,
`To`, `Cc`, nothing else. The production-dashboard version additionally
set `Date`, `Message-ID`, `Reply-To`, `X-Mailer` headers and attached a
plain-text part alongside the HTML. None of that is present in the
version that's actually reaching the inbox, so rather than guess which of
those was the culprit, `send_email()` now matches OEE's message exactly:
one HTML part, no plain-text sibling, no extra headers.

**If mail still doesn't arrive after this round**, the message itself is
now byte-for-byte the same shape as OEE's — so the difference is no
longer something this code controls. Worth checking with IT:
- Is the **sender Gmail address** used here on an allow list on the
  Domino/mail-gateway side, the same way OEE's sender address is?
- Domino/Notes quarantine or spam logs for messages from this specific
  sender address, around the time of a test send.

## Round 2 also — test email content
The Admin "Send test email now" button used to send a short generic
placeholder message ("SMK Production Monitoring — Email Test") that
looked nothing like the real daily summary. It now sends **today's
actual daily-summary report** — the exact same HTML the Preview button
renders — with subject `[TEST] SMK Production Daily Summary - <date>
(<time>)` so it's easy to find. This mirrors the OEE system's own "Send a
test report now" button, which has always sent its real report rather
than a placeholder.

## Note on `.env` / previous docs
An earlier revision of this file and `.env.example` documented an
"SSL on port 465 with STARTTLS/587 fallback" transport with
`SMTP_HOST`/`SMTP_PORT`/`SMTP_SSL` overrides. That was never actually
implemented in `mail.py` — the code has always hardcoded
`smtp.gmail.com:587` with STARTTLS, and still does. `.env.example` has
been corrected to stop describing a feature that doesn't exist.

## Important
A successful SMTP result means Gmail accepted the message. It cannot
prove the recipient mailbox delivered it to Inbox. If the test email is
accepted but still doesn't appear, check Spam/Junk and any Domino
mail-gateway quarantine for the sender address, and confirm the
recipient address is correct.

## Automated subject timestamp revision

Scheduled production-summary emails now include the actual report/send time in the subject:

`SMK-PH Daily Production Summary - <Area> - YYYY-MM-DD HH:MM`

Example: `SMK-PH Daily Production Summary - <Area> - 2026-09-22 11:00`

The scheduler passes the scheduled timestamp into the mail function so the subject written to the email log matches the subject used for the message. Manual test emails also use the current date/time.
