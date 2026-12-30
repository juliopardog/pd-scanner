# One-approval sending (Dec 30, 2026)

Bots write contract drafts and mark them ready. You (or Geoffrey) approve one or a batch
under **Approvals → Emails ready to send**, and the scanner sends it from
julio@pardodigital.com. Nothing else sends email, and nothing goes to a personal Gmail.

## Who can do what

| Step | Who |
|---|---|
| Write a draft, mark it ready | any bot (the ready check must pass) |
| Approve, Undo | you from your own dashboard login, or Geoffrey's bot account |
| Approve a draft Geoffrey wrote or last changed | only you (`SCANNER_SEND_SECOND_EYES=0` turns that off) |
| Turn sending on or off | only you, from your own login (Settings → Sending email) |
| Add to the stop list | you or Geoffrey; only you take someone off |

Owner tokens and team profiles never approve, because bots can hold scanner tokens.

## What happens after you approve

1. The approval is locked to the exact recipients, subject, body, files and thread you saw.
   Any edit clears it and the draft goes back to ready.
2. It waits 10 minutes for Undo, and only goes out on business days, 8 AM to 5 PM Eastern.
3. Right before sending, the scanner checks again: the notice wasn't amended or cancelled
   after the draft was marked ready, the deadline hasn't passed, the bid isn't no-bid or
   submitted, nobody replied in the thread, it's been under 72 hours since ready, nobody
   is on the stop list, each person gets at most one email per contract per day (people at
   pardodigital.com don't count), and today's limit (25) isn't reached. If anything changed,
   the draft goes back to "drafting" with the reason, and nothing is sent.
4. It sends with your branded footer (typed signatures are removed), any Cc and files, and
   for a reply, in the same Gmail thread, so it shows in your Sent folder where it belongs.
5. Gmail is asked once more only if it clearly didn't take the email (busy or down). If the
   answer is unclear, the email is marked failed with "check your Sent folder", never sent twice.

Every step is logged (`GET /drafts/{id}/send-events`), and `GET /drafts/sends?day=` lists the day's sends.

## Turning it on

1. **Dry run first.** On the laptop, in `~/sam-scanner/.env`, set `SCANNER_SEND_MODE=dry_run`
   and restart: `docker compose -p sam-scanner up -d api worker`. Approvals and every check
   run, the scanner logs what it would have sent, and the 4 AM drop keeps working as today.
   Once a day before the drop it also checks every ready draft as if approved.
2. **Footer.** Save your branded email footer as HTML in `~/sam-scanner/config/email_footer.html`
   (or point `SCANNER_SEND_FOOTER_FILE` at it). Without it, nothing is sent live.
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

Not covered yet: outreach that isn't tied to a contract, contacts that only take a web
form, and anyone's mail but yours. Those stay manual.
