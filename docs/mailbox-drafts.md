# Ready drafts into julio@pardodigital.com

Bots write emails and questions as drafts in the scanner and mark one `ready` only
when it has everything it needs. Every day after 4 AM Eastern the scanner (plain
code, no AI usage) puts each ready draft into the **drafts folder** of
julio@pardodigital.com. Nothing is sent. Julio reads, edits and sends them himself.

Safety built in:
- The scanner only ever creates drafts. It has no send call.
- It refuses a personal Gmail (gmail.com) as the mailbox.
- Before it puts anything in, it asks Google which account it's signed in to, and
  stops if that isn't SCANNER_DRAFTS_MAILBOX.
- A draft with a `[bracketed gap]`, no To address, subject or body can't be marked ready.
- At most 300 a night; anything past that goes the next night.

## One-time setup (Julio, in Google Workspace)

1. In Google Cloud console, signed in as julio@pardodigital.com, make a project
   (for example "PD Scanner mail") and turn on the **Gmail API**.
2. OAuth consent screen: user type **Internal** (only pardodigital.com accounts).
3. Credentials > Create OAuth client ID > **Web application**. Add
   `https://developers.google.com/oauthplayground` as an authorized redirect URI.
4. Open the OAuth Playground, click the gear, tick "Use your own OAuth credentials"
   and paste the client ID and secret. Authorize the scope
   `https://www.googleapis.com/auth/gmail.compose` as julio@pardodigital.com, then
   exchange the code for tokens and copy the **refresh token**.
5. On the laptop, add to `.env` (never to git):
   ```
   SCANNER_DRAFTS_MAILBOX=julio@pardodigital.com
   SCANNER_GMAIL_CLIENT_ID=...
   SCANNER_GMAIL_CLIENT_SECRET=...
   SCANNER_GMAIL_REFRESH_TOKEN=...
   ```
6. Check it without touching the mailbox: `python -m scanner mailbox-drafts --dry-run`.

Google's `gmail.compose` scope is the narrowest one that can create drafts, and it
also allows sending. The scanner's code never sends, but treat the refresh token
like a password.

## Before any cleanup: the stray-rows list

`python -m scanner orphans` lists rows that point at a lead that no longer exists.
It changes nothing. Julio reviews that list before any cleanup or new database
check is added to older tables.
