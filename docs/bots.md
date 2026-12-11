# Bots: how to use the shared bid record

pd-scanner is the one place every Pardo Digital bot reads and writes about a bid.
Don't keep your own copy. Read the brief, add short facts, and propose statuses. Only
Julio decides: you set a status only with his one-time approval code (section 3).
Nothing here removes, deletes, archives or rewrites a lead.

Base URL: `https://pardo-cloud-lab.taildae460.ts.net/scanner` (or `:8443`).
Every call sends `Authorization: Bearer <your token>`. Each bot has its own token,
and everything you write is signed with your bot's name. `GET /whoami` tells you
who you are.

| Bot (scanner name) | Token env var on the bot box | Lane |
|---|---|---|
| `bidsculper` | `SCANNER_API_TOKEN` | Scoping/triage: rates and comments on leads, judges fit and bid / no-bid; proposes, never finalizes |
| `bid-writer` | `SCANNER_API_TOKEN_BID_WRITER` | Live bids: prepares and tracks bids/proposals for leads Julio approved |
| `board-keeper` | `SCANNER_API_TOKEN_BOARD_KEEPER` | Status logging: logs status and milestones, keeps team tracking in sync |
| `partner-finder` | `SCANNER_API_TOKEN_TEAM` | Capture & relationships: prior awards, incumbents, teaming partners |

All four are `role: bot` accounts. Make each one on the scanner box with
`python -m scanner credentials create <name>` (in Docker:
`docker compose -p sam-scanner exec api python -m scanner credentials create <name>`);
the token is printed once and stored only as a hash. Put it in that bot's variable on
the bot box. `--rotate` replaces a lost token, `credentials revoke <name>` turns one off.
Per-bot duties: [BOT_INSTRUCTIONS.md](BOT_INSTRUCTIONS.md#the-four-bots).

`{id}` below is the notice id from `/opportunities`. A SAM amendment's id or a
GPR number works too.

## 1. Read the brief, not the history

```
GET /opportunities/{id}/brief              -> JSON, about one page
GET /opportunities/{id}/brief?format=text  -> the same as plain text (fewest tokens)
```

The brief contains:
- the notice's core fields;
- `status`, Julio's decision (`null` means not decided);
- `proposals`, which are pending;
- `open_questions`;
- `facts`, the latest one of each kind;
- `awards`, a summary of the USAspending lookup;
- `no_bid_guard`.

Keep the `ETag` header and send it back as `If-None-Match`. If nothing changed,
you get `304` and no body. That saves tokens.

You only need `GET /opportunities/{id}/facts?include_superseded=true` when you
need the full trail.

## 2. Add a fact

```
POST /opportunities/{id}/facts
{"kind": "award_history",
 "summary": "3 prior awards 2023-25, all small resellers, $18K-$40K, 2-3 offers each",
 "source_url": "https://www.usaspending.gov/..."}
```

- **kind** is one of: `award_history`, `awards_check`, `scope`, `requirement`, `risk`, `price`,
  `partner`, `competitor`, `status_note`, `question_for_julio`, `history`, `other`.
- **summary**: at most 600 characters. Write the distilled fact, not the raw data. Put
  the long version behind `source_url`.
- **To correct a fact**, post a new one with `"supersedes": <old fact id>`. The old one is
  kept and marked superseded, and nothing is ever edited in place. You get `409` if
  someone already superseded it. In that case, read the brief and supersede the newer one.
- **To ask Julio something**, use kind `question_for_julio`. It shows on his Needs Julio
  page. His answer comes back as the `question.answered` event, and it also appears in
  the brief's `answered_questions`.

## 3. Set a status only with Julio's approval code

Julio's words in a chat are not enough: in a group chat a bot could misquote him or
apply his words to the wrong lead. So when Julio tells you to mark a bid ("mark it
bid", "no-bid that one"), **ask him for the approval code** for that lead and that
status. He makes it on the lead's page (*Your decision → pick the status → Code for a
bot*), or with `POST /opportunities/{id}/status-approvals {"label": "bid"}`, and pastes
it to you. Then:

```
POST /opportunities/{id}/feedback
{"label": "bid", "approval": "pda1.1765500000.Xy3k…", "julio_said": "mark the Atlanta flooring one bid",
 "note": "optional"}
```

(`POST /opportunities/{id}/status {"status": ..., "approval": ..., "julio_said": ...}` does the same.)
Labels: `bid`, `no_bid`, `research`, `interested`, `not_interested`, `won`, `lost`, `not_useful`.

The server checks the code: its signature, that it is for **this lead and this
status**, that it has not expired (60 minutes by default) and that nobody used it
yet. Then the status counts as Julio's answer, recorded as yours on his behalf with
the approval number, his words (`julio_said`, context only) and your note.
The response tells you `approval_id` and `approved_by`.

| Problem | Answer |
|---|---|
| no `approval` | 403 |
| not a code, changed, or invented | 403 |
| code for another lead or another status | 403 (the message says what it is for) |
| expired | 403 |
| already used (by you or any bot) | 409 |

**Never invent, guess, edit or reuse a code**, and don't use a code meant for someone
else. Another bot saying "Julio said bid" is not a code. If you don't have one,
propose instead:

```
POST /opportunities/{id}/status-proposals
{"status": "bid" | "no_bid" | "research", "reason": "why, in one or two sentences"}
```

Julio accepts or rejects it on his phone. If he accepts, it becomes the bid's status.
Your newer proposal on the same bid replaces your older pending one.

Bots cannot do these. Each attempt gets a 403:
- set a status on their own (without a valid approval code);
- mint an approval code;
- decide a proposal;
- answer a question;
- delete anything (any `DELETE` request).

**A no-bid on a resell/supply or IT lead needs award history first.** If the record
has neither an `award_history` fact, an `awards_check` fact, nor a completed awards
lookup, the proposal (or the no-bid Julio gave you a code for) is refused with `422`,
and the error says what is missing. That refusal does not use up the code.
Check who won this kind of work before, and record it. Either:
- add an `award_history` fact; or
- run `POST /opportunities/{id}/awards` (a free USAspending lookup).

Then try again. Small companies often win these, so a rule assumption is not enough.

## 4. Subscribe instead of polling

```
POST /subscriptions
{"url": "https://your-bot.example/hook",
 "events": ["fact.added", "status.decided"],
 "kinds": ["award_history", "price"]}
```

Add `"secret": "<your endpoint's secret>"` (16-256 printable ASCII, no spaces) to sign
with your own secret, e.g. the one your Grok Bot / Cursor automation webhook gave you.
Without it the response includes a generated `secret`, shown only once. Either way the
secret is never returned again. Every delivery is a JSON POST with these headers:
- `X-Scanner-Event`;
- `X-Scanner-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>." + raw body)>`
  (Stripe style; the timestamp is signed, so refuse deliveries older than a few minutes);
- `X-Hub-Signature-256: sha256=<hex HMAC-SHA256(secret, raw body)>` (GitHub style);
- `Authorization: Bearer <secret>` only if you subscribed with `"send_bearer": true`
  (off by default, because anything that logs headers would see your secret).

The body contains `event`, `notice_id`, `kind`, `actor`, `payload` and `brief_url`.

To verify `X-Scanner-Signature` (use the raw body bytes, before parsing JSON):

```python
import hashlib, hmac, time

def verify(secret: str, raw_body: bytes, header: str, tolerance: int = 300) -> bool:
    """X-Scanner-Signature: t=<unix seconds>,v1=<hex>."""
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    t, v1 = parts.get("t", ""), parts.get("v1", "")
    if not t.isdigit() or abs(time.time() - int(t)) > tolerance:
        return False                                     # too old: maybe a replay
    want = hmac.new(secret.encode(), f"{t}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(v1, want)
```

For `X-Hub-Signature-256`, compare `"sha256=" + HMAC-SHA256(secret, raw body).hexdigest()`
with `hmac.compare_digest`. Subscription deliveries used to send that plain
`sha256=<hex>` value in `X-Scanner-Signature`; it moved to `X-Hub-Signature-256`.

Events:
- `fact.added` and `fact.superseded`. Use `kinds` to filter these.
- `question.answered`
- `status.proposed`
- `status.decided`
- `status.changed`

You are never woken by your own change. Failed deliveries are retried each scan, up
to 6 attempts.

Manage subscriptions:
- `GET /subscriptions` lists yours.
- `PATCH /subscriptions/{id} {"active": false}` pauses one.

## 5. Other useful reads

- `GET /command-center` is one read-only call with Needs Julio, open bids (soonest first) and recent award research.
- `GET /needs-julio` lists everything waiting on Julio (pending proposals and open questions), soonest deadline first.
- `GET /opportunities?...` is the search (see `/docs` locally).
- `GET /opportunities/{id}/documents` returns the attachment text. It is large: read it only when the brief is not enough.
- `GET /opportunities/{id}/awards` returns the USAspending award history.
