# One-approval sending (Dec 30, 2026)

Bots write contract drafts and mark them ready. You approve one or a batch under
**Approvals → Emails ready to send** (or tell Geoffrey in chat, and Geoffrey approves it for you), and
the scanner sends it from julio@pardodigital.com. The only emails the scanner sends without
your approval are small replies that pass every check below. Nothing goes to a personal
Gmail. Sending is off until you turn it on.

This follows your email rules of Dec 30, 2026. Bots that have their own Gmail access keep it
for now; nothing here changes that, and the scanner can't check what they send with it.

## Who can do what

| Step | Who |
|---|---|
| Write a draft, mark it ready | any bot (the ready check must pass) |
| Approve | you, from your own dashboard login |
| Approve for you | only the bot account `geoffrey`, with your words from chat and when you said them. Logged as "Geoffrey for Julio" |
| Undo | you or Geoffrey |
| Send a small reply without approval | the bot that owns the contract or contact, only when every rule below allows it |
| Turn sending on or off | only you, from your own login (Settings → Sending email) |
| Add to the stop list | you or Geoffrey; only you take someone off |

Owner tokens and team profiles never approve, because bots can hold scanner tokens.

Geoffrey's approval without your instruction, or with one dated in the future, is refused,
and so is an approval from any other bot. In a batch, every email needs its own instruction.

## What to look at

Each ready draft lists what your rules send to you first: a price, a quantity, a delivery
date, a "we will" promise, teaming or supplier names, certifications or past performance, an
RFI answer, an attachment, a new contact, a date we ask someone to meet, or words about AI.
These never block your approval. If someone asked whether we're AI, a bot or a real person,
the draft is marked urgent and listed first. No bot can answer that one on its own.

The check is a fixed list of word patterns in English and Spanish, so it leans toward asking
you and it can still miss an unusual phrasing. The full list is in `docs/bots.md`.

## What happens after you approve

1. The approval is locked to the exact recipients, subject, body, files and thread you saw.
   Any edit clears it and the draft goes back to ready.
2. It waits 10 minutes for Undo, and only goes out on business days, 8 AM to 5 PM Eastern.
   **Send now** on one email skips both: it goes out within a minute, at any hour, with no
   Undo. Geoffrey can do the same when you say so in chat. A batch always waits.
3. Right before sending, the scanner checks again: the notice wasn't amended or cancelled
   after the draft was marked ready, the deadline hasn't passed, the bid isn't no-bid or
   submitted, nobody replied in the thread, it's been under 72 hours since ready, nobody
   is on the stop list, and today's limit (25) isn't reached. If anything changed,
   the draft goes back to "drafting" with the reason, and nothing is sent. These apply to
   Send now too. The one-email-a-day rule never holds back an email you approved.
4. It sends with your branded footer (typed signatures are removed), any Cc and files, and
   for a reply, in the same Gmail thread, so it shows in your Sent folder where it belongs.
5. Gmail is asked once more only if it clearly didn't take the email (busy or down). If the
   answer is unclear, the email is marked failed with "check your Sent folder", never sent twice.

Every step is logged (`GET /drafts/{id}/send-events`), and `GET /drafts/sends?day=` lists the day's sends.

## Small replies without your OK

The owning bot asks with `POST /drafts/{id}/small-reply`. The reply goes out only when **all**
of this is true. Anything that fails or isn't known puts it in your queue under "Needs your
OK because", with every reason.

| Rule | Where it's checked |
|---|---|
| A thank-you, a receipt, a fact on file, or a question to the contracting officer | `send_lane.decide` |
| They wrote first, and we answer their newest email in that same Gmail thread, only to them | `send_lane.decide` from the emails bots logged, then `send_worker.lane_thread_reasons` from Gmail itself |
| A contract we were already working when they wrote | `send_lane.decide` |
| None of the flags above, and they didn't ask whether we're AI | `send_rules.flags` |
| A question goes to the contact named on the notice, before the cutoff, and only if the solicitation takes questions by email | `send_lane.decide` |
| The bot owns the contract or contact, and nobody else at Pardo wrote in the thread today | `send_lane.decide`, `send_worker.lane_thread_reasons` |
| Your writing rules: no dashes, nothing banned, a new opening line, "Thanks," and "Julio" | `send_rules.lane_style` |
| Your branded footer is set up | `send_lane.request`, `send_worker.process` |
| One email per contact per Eastern day, across every contract | `send_approve.contact_today_problem` |
| Stop list, daily limit, mode, your switch, and the notice checks above | `send_approve.problems`, `send_worker.tick` |

Everything is checked when the bot asks and again right before it goes. A small reply waits
the same 10 minutes and business hours as an approved email, so you can Undo it. After an
Undo or a failed send, the rest of that thread comes to you.

One email a day counts every email the scanner sent or has waiting for that person, and every one a
bot logged. An email a bot sent straight from Gmail and never logged is only seen when it's
in the same thread.

Each one sent gets its own row in the audit log: which bot, when, to whom, which contract and
draft, and a hash of the exact text.

**Extra check (optional, off).** `SCANNER_SEND_CLASSIFIER=module:function` adds a second
opinion on "sensitive" or "unsure". The function gets the draft and their email, and returns
reasons or nothing. It can only send a reply to you, never clear one. If it fails or takes
over `SCANNER_SEND_CLASSIFIER_TIMEOUT` seconds (10), the reply goes to you.

## The daily digest

The Brief shows small replies from today and yesterday under "Sent without your OK", with
the exact text. Once a day at 6 PM Eastern (`SCANNER_SEND_DIGEST_TIME`) the same list is
emailed to julio@pardodigital.com. That address is fixed in the code.

- A day with none is skipped; no email.
- One sent after the digest, or while the scanner was down, is in the next one.
- It never goes twice in a day. A clear failure is tried again up to 3 times, 10 minutes apart.
- It follows the same mode and switch: off sends nothing, and dry run builds it and keeps it
  in the database without sending. While your switch is off it waits, and the Brief still
  shows the list.

## Turning it on

1. **Dry run first.** On the laptop, in `~/sam-scanner/.env`, set `SCANNER_SEND_MODE=dry_run`
   and restart: `docker compose -p sam-scanner up -d api worker`. Approvals and every check
   run, the scanner logs what it would have sent, and the 4 AM drop keeps working as today.
   Once a day before the drop it also checks every ready draft as if approved.
2. **Footer.** Save your branded email footer as HTML in `~/sam-scanner/config/email_footer.html`
   (or point `SCANNER_SEND_FOOTER_FILE` at it, as a path the worker container can read).
   Without it, nothing is sent live.
3. **Google sign-in.** Your Dec 27 sign-in (gmail.compose) already lets the scanner send,
   but checking for replies and threading needs one more permission, gmail.metadata
   (read headers only, never the text of an email). Get a new refresh token:
   - In Google Cloud, project "PD Scanner mail": Google Auth Platform → Data access →
     Add or remove scopes → add `https://www.googleapis.com/auth/gmail.metadata` → Save.
   - Open the OAuth 2.0 Playground, gear icon → "Use your own OAuth credentials", paste the
     same client ID and secret that are in your `.env`.
   - In "Input your own scopes" enter both, separated by a space:
     `https://www.googleapis.com/auth/gmail.compose https://www.googleapis.com/auth/gmail.metadata`
   - Authorize APIs, sign in as julio@pardodigital.com, then "Exchange authorization code for tokens".
   - Copy the refresh token into `SCANNER_GMAIL_REFRESH_TOKEN` in the laptop's `.env` and
     restart the worker. The token stays on the scanner server; no bot gets it.
4. **Live.** After the dry-run week, set `SCANNER_SEND_MODE=live`, restart, then turn the
   switch on in Settings → Sending email. Turning the switch off holds every approved email
   until you turn it back on.

## Phase 2: Paola's mailbox (not built)

For now the scanner sends only from julio@pardodigital.com, and the code refuses any other
mailbox. Paola's mail comes later, with Paola's own Google sign-in, Paola's own approval for
what goes out from that mailbox, and a separate decision on whether small replies apply there.
You won't approve Paola's emails, and Paola won't approve yours. Until then a draft for Paola
stays out of the send queue.

Not covered yet: outreach that isn't tied to a contract, and contacts that only take a web
form. Those stay manual.
